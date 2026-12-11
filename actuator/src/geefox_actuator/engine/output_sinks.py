"""Standard output sink registry, connectivity checks, and multi-target dispatcher for `output.emit`."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import inspect
import json
import ssl
import time
from typing import Any, Callable

import httpx

from geefox_actuator.models.events import utc_now_iso

OUTPUT_TARGET_ORDER: tuple[str, ...] = (
    "local_db",
    "kafka",
    "rabbitmq",
    "redis_stream",
    "webhook",
    "local_file",
)

EXTERNAL_TARGET_KINDS: tuple[str, ...] = (
    "kafka",
    "rabbitmq",
    "redis_stream",
    "webhook",
)

TARGET_LABELS: dict[str, str] = {
    "local_db": "数据中心入库",
    "kafka": "Kafka",
    "rabbitmq": "RabbitMQ",
    "redis_stream": "Redis Stream",
    "webhook": "HTTP Webhook",
    "local_file": "本地文件导出",
}


@dataclass(slots=True)
class OutputEmitContext:
    """Execution-time hooks injected by Desktop / host runtime for `output.emit`."""

    run_id: str | None = None
    rule_id: str = ""
    rule_name: str = ""
    schedule_id: str | None = None
    trigger_source: str = "manual"
    persist_records: Callable[..., Any] | None = None
    attach_cache_refs: Callable[[dict[str, list[dict[str, Any]]]], int] | None = None
    resolve_target: Callable[[str | None, str], dict[str, Any] | None] | None = None
    storage_summary: Callable[[], str] | None = None


def normalize_output_targets(
    cfg: dict[str, Any],
    *,
    export_format: str = "none",
    webhook_url: str = "",
) -> list[str]:
    raw_targets = cfg.get("outputTargets")
    selected: list[str] = []
    if isinstance(raw_targets, list):
        for item in raw_targets:
            kind = str(item or "").strip()
            if kind in OUTPUT_TARGET_ORDER and kind not in selected:
                selected.append(kind)
    if not selected:
        selected.append("local_db")
    if not isinstance(raw_targets, list):
        if export_format in ("jsonl", "json", "csv", "xlsx") and "local_file" not in selected:
            selected.append("local_file")
        if webhook_url and "webhook" not in selected:
            selected.append("webhook")
    return selected


def build_envelope(
    item: Any,
    *,
    context: OutputEmitContext | None,
    run_id: str,
    dataset_name: str,
    node_id: str,
    record_index: int,
    emitted_at: str,
) -> dict[str, Any]:
    return {
        "event": "geefox.record.emitted",
        "emittedAt": emitted_at,
        "runId": run_id,
        "ruleId": context.rule_id if context else "",
        "ruleName": context.rule_name if context else "",
        "scheduleId": context.schedule_id if context else None,
        "triggerSource": context.trigger_source if context else "manual",
        "nodeId": node_id,
        "datasetName": dataset_name,
        "recordIndex": record_index,
        "data": item,
    }


def _build_batch_envelope(
    items: list[Any],
    *,
    context: OutputEmitContext | None,
    run_id: str,
    dataset_name: str,
    node_id: str,
    emitted_at: str,
) -> dict[str, Any]:
    return {
        "event": "geefox.dataset.emitted",
        "emittedAt": emitted_at,
        "runId": run_id,
        "ruleId": context.rule_id if context else "",
        "ruleName": context.rule_name if context else "",
        "scheduleId": context.schedule_id if context else None,
        "triggerSource": context.trigger_source if context else "manual",
        "nodeId": node_id,
        "datasetName": dataset_name,
        "count": len(items),
        "items": items,
    }


def _kafka_client_kwargs(cfg: dict[str, Any], *, timeout_ms: int = 10000) -> dict[str, Any]:
    raw_servers = cfg.get("bootstrapServers") or ""
    if isinstance(raw_servers, str):
        servers = [s.strip() for s in raw_servers.split(",") if s.strip()]
    elif isinstance(raw_servers, list):
        servers = [str(s).strip() for s in raw_servers if str(s).strip()]
    else:
        servers = []
    if not servers:
        raise ValueError("Kafka Bootstrap Servers 不能为空。")
    protocol = str(cfg.get("securityProtocol") or "PLAINTEXT").strip().upper()
    kwargs: dict[str, Any] = {
        "bootstrap_servers": servers,
        "security_protocol": protocol,
        "request_timeout_ms": max(3000, timeout_ms),
        "api_version_auto_timeout_ms": max(3000, min(timeout_ms, 8000)),
    }
    if "SASL" in protocol:
        kwargs["sasl_mechanism"] = str(cfg.get("saslMechanism") or "PLAIN").strip() or "PLAIN"
        kwargs["sasl_plain_username"] = str(cfg.get("saslUsername") or "")
        kwargs["sasl_plain_password"] = str(cfg.get("saslPassword") or "")
    return kwargs


def _deliver_kafka_sync(
    cfg: dict[str, Any],
    items: list[Any],
    *,
    context: OutputEmitContext | None,
    run_id: str,
    dataset_name: str,
    node_id: str,
    delivery_mode: str,
    wrap_envelope: bool,
    emitted_at: str,
) -> str:
    from kafka import KafkaProducer

    topic = str(cfg.get("topic") or "").strip()
    if not topic:
        raise ValueError("Kafka Topic 不能为空，请在连接器或节点中指定 Topic。")

    acks_raw: Any = str(cfg.get("acks") or "all").strip()
    if acks_raw in ("0", "1"):
        acks_val: Any = int(acks_raw)
    elif acks_raw == "-1":
        acks_val = -1
    else:
        acks_val = "all"

    comp = str(cfg.get("compressionType") or "none").strip().lower()
    compression = None if comp in ("", "none") else comp
    key_field = str(cfg.get("keyField") or "").strip()

    kwargs = _kafka_client_kwargs(cfg, timeout_ms=12000)
    kwargs["acks"] = acks_val
    if compression:
        kwargs["compression_type"] = compression
    kwargs["value_serializer"] = lambda v: json.dumps(v, ensure_ascii=False, default=str).encode("utf-8")

    producer = KafkaProducer(**kwargs)
    try:
        if delivery_mode == "batch":
            payload = (
                _build_batch_envelope(
                    items, context=context, run_id=run_id, dataset_name=dataset_name, node_id=node_id, emitted_at=emitted_at
                )
                if wrap_envelope
                else items
            )
            producer.send(topic, value=payload).get(timeout=15)
        else:
            for idx, item in enumerate(items):
                msg_key: bytes | None = None
                if key_field and isinstance(item, dict) and item.get(key_field) is not None:
                    msg_key = str(item.get(key_field)).encode("utf-8")
                payload = (
                    build_envelope(
                        item,
                        context=context,
                        run_id=run_id,
                        dataset_name=dataset_name,
                        node_id=node_id,
                        record_index=idx,
                        emitted_at=emitted_at,
                    )
                    if wrap_envelope
                    else item
                )
                producer.send(topic, key=msg_key, value=payload).get(timeout=15)
        producer.flush(timeout=10)
    finally:
        try:
            producer.close(timeout=5)
        except Exception:
            pass
    return topic


def _open_rabbitmq_connection(cfg: dict[str, Any], *, timeout_sec: float = 10.0):
    import pika

    url = str(cfg.get("url") or "").strip()
    if url:
        params = pika.URLParameters(url)
        params.socket_timeout = timeout_sec
        return pika.BlockingConnection(params)

    host = str(cfg.get("host") or "").strip()
    if not host:
        raise ValueError("RabbitMQ 主机地址或 AMQP URL 不能为空。")
    port = int(cfg.get("port") or 5672)
    vhost = str(cfg.get("virtualHost") or "/").strip() or "/"
    username = str(cfg.get("username") or "guest").strip()
    password = str(cfg.get("password") or "")
    creds = pika.PlainCredentials(username, password)
    ssl_options = pika.SSLOptions(ssl.create_default_context(), host) if cfg.get("ssl") else None
    params = pika.ConnectionParameters(
        host=host,
        port=port,
        virtual_host=vhost,
        credentials=creds,
        ssl_options=ssl_options,
        socket_timeout=timeout_sec,
        blocked_connection_timeout=timeout_sec,
    )
    return pika.BlockingConnection(params)


def _deliver_rabbitmq_sync(
    cfg: dict[str, Any],
    items: list[Any],
    *,
    context: OutputEmitContext | None,
    run_id: str,
    dataset_name: str,
    node_id: str,
    delivery_mode: str,
    wrap_envelope: bool,
    emitted_at: str,
) -> str:
    import pika

    exchange = str(cfg.get("exchange") or "").strip()
    routing_key = str(cfg.get("routingKey") or "").strip()
    queue = str(cfg.get("queue") or "").strip()
    if not exchange and not routing_key and not queue:
        queue = dataset_name or "geefox_records"
    target_routing = routing_key or queue

    persistent = bool(cfg.get("persistent", True))
    props = pika.BasicProperties(
        content_type="application/json",
        delivery_mode=pika.DeliveryMode.Persistent if persistent else pika.DeliveryMode.Transient,
    )

    conn = _open_rabbitmq_connection(cfg, timeout_sec=12.0)
    try:
        ch = conn.channel()
        if queue:
            ch.queue_declare(queue=queue, durable=True)
        if delivery_mode == "batch":
            payload = (
                _build_batch_envelope(
                    items, context=context, run_id=run_id, dataset_name=dataset_name, node_id=node_id, emitted_at=emitted_at
                )
                if wrap_envelope
                else items
            )
            ch.basic_publish(
                exchange=exchange,
                routing_key=target_routing,
                body=json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"),
                properties=props,
            )
        else:
            for idx, item in enumerate(items):
                payload = (
                    build_envelope(
                        item,
                        context=context,
                        run_id=run_id,
                        dataset_name=dataset_name,
                        node_id=node_id,
                        record_index=idx,
                        emitted_at=emitted_at,
                    )
                    if wrap_envelope
                    else item
                )
                ch.basic_publish(
                    exchange=exchange,
                    routing_key=target_routing,
                    body=json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"),
                    properties=props,
                )
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return f"{exchange}/{target_routing}" if exchange else target_routing


def _open_redis_client(cfg: dict[str, Any], *, timeout_sec: float = 8.0):
    import redis

    host = str(cfg.get("host") or "").strip()
    if not host:
        raise ValueError("Redis 主机地址不能为空。")
    return redis.Redis(
        host=host,
        port=int(cfg.get("port") or 6379),
        db=int(cfg.get("db") or 0),
        username=str(cfg.get("username") or "").strip() or None,
        password=str(cfg.get("password") or "") or None,
        ssl=bool(cfg.get("ssl", False)),
        socket_connect_timeout=timeout_sec,
        socket_timeout=max(timeout_sec, 10.0),
        decode_responses=True,
    )


def _deliver_redis_stream_sync(
    cfg: dict[str, Any],
    items: list[Any],
    *,
    context: OutputEmitContext | None,
    run_id: str,
    dataset_name: str,
    node_id: str,
    delivery_mode: str,
    wrap_envelope: bool,
    emitted_at: str,
) -> str:
    stream_key = str(cfg.get("streamKey") or "").strip() or dataset_name or "geefox:records"
    raw_max_len = cfg.get("maxLen")
    max_len = int(raw_max_len) if raw_max_len not in (None, "", 0, "0") else None

    client = _open_redis_client(cfg)
    try:
        if delivery_mode == "batch":
            payload = (
                _build_batch_envelope(
                    items, context=context, run_id=run_id, dataset_name=dataset_name, node_id=node_id, emitted_at=emitted_at
                )
                if wrap_envelope
                else items
            )
            fields = {
                "event": "geefox.dataset.emitted",
                "dataset": dataset_name,
                "runId": run_id,
                "emittedAt": emitted_at,
                "payload": json.dumps(payload, ensure_ascii=False, default=str),
            }
            client.xadd(stream_key, fields, maxlen=max_len, approximate=bool(max_len))
        else:
            for idx, item in enumerate(items):
                payload = (
                    build_envelope(
                        item,
                        context=context,
                        run_id=run_id,
                        dataset_name=dataset_name,
                        node_id=node_id,
                        record_index=idx,
                        emitted_at=emitted_at,
                    )
                    if wrap_envelope
                    else item
                )
                fields = {
                    "event": "geefox.record.emitted",
                    "dataset": dataset_name,
                    "runId": run_id,
                    "recordIndex": str(idx),
                    "emittedAt": emitted_at,
                    "payload": json.dumps(payload, ensure_ascii=False, default=str),
                }
                client.xadd(stream_key, fields, maxlen=max_len, approximate=bool(max_len))
    finally:
        try:
            client.close()
        except Exception:
            pass
    return stream_key


async def deliver_webhook(
    cfg: dict[str, Any],
    items: list[Any],
    *,
    context: OutputEmitContext | None,
    run_id: str,
    dataset_name: str,
    node_id: str,
    delivery_mode: str,
    wrap_envelope: bool,
    emitted_at: str,
) -> str:
    url = str(cfg.get("url") or "").strip()
    if not url or not url.startswith(("http://", "https://")):
        raise ValueError("Webhook URL 必须以 http:// 或 https:// 开头。")
    method = "PUT" if str(cfg.get("method") or "POST").upper() == "PUT" else "POST"
    timeout_sec = max(1.0, min(120.0, float(cfg.get("timeoutSec") or 15.0)))
    headers = {str(k): str(v) for k, v in (cfg.get("headers") or {}).items() if str(k).strip()}
    auth_type = str(cfg.get("authType") or "none").strip().lower()
    auth_token = str(cfg.get("authToken") or "")
    if auth_type == "bearer" and auth_token:
        headers.setdefault("Authorization", f"Bearer {auth_token}")
    elif auth_type == "header" and auth_token:
        hname = str(cfg.get("authHeaderName") or "X-API-Key").strip() or "X-API-Key"
        headers.setdefault(hname, auth_token)

    async with httpx.AsyncClient(timeout=timeout_sec) as client:
        if delivery_mode == "per_record" and not wrap_envelope:
            for item in items:
                resp = await client.request(method, url, json=item, headers=headers)
                if resp.status_code >= 400:
                    raise RuntimeError(f"Webhook 返回 HTTP {resp.status_code}")
        elif delivery_mode == "per_record":
            for idx, item in enumerate(items):
                payload = build_envelope(
                    item,
                    context=context,
                    run_id=run_id,
                    dataset_name=dataset_name,
                    node_id=node_id,
                    record_index=idx,
                    emitted_at=emitted_at,
                )
                resp = await client.request(method, url, json=payload, headers=headers)
                if resp.status_code >= 400:
                    raise RuntimeError(f"Webhook 返回 HTTP {resp.status_code}")
        else:
            payload = (
                {
                    "event": "geefox.dataset.emitted",
                    "emittedAt": emitted_at,
                    "runId": run_id,
                    "ruleId": context.rule_id if context else "",
                    "ruleName": context.rule_name if context else "",
                    "dataset": dataset_name,
                    "datasetName": dataset_name,
                    "count": len(items),
                    "items": items,
                }
                if wrap_envelope
                else items
            )
            resp = await client.request(method, url, json=payload, headers=headers)
            if resp.status_code >= 400:
                raise RuntimeError(f"Webhook 返回 HTTP {resp.status_code}")
    return url


async def deliver_kafka(cfg: dict[str, Any], items: list[Any], **kwargs: Any) -> str:
    return await asyncio.to_thread(_deliver_kafka_sync, cfg, items, **kwargs)


async def deliver_rabbitmq(cfg: dict[str, Any], items: list[Any], **kwargs: Any) -> str:
    return await asyncio.to_thread(_deliver_rabbitmq_sync, cfg, items, **kwargs)


async def deliver_redis_stream(cfg: dict[str, Any], items: list[Any], **kwargs: Any) -> str:
    return await asyncio.to_thread(_deliver_redis_stream_sync, cfg, items, **kwargs)


def _test_kafka_sync(cfg: dict[str, Any]) -> str:
    from kafka import KafkaProducer

    kwargs = _kafka_client_kwargs(cfg, timeout_ms=6000)
    producer = KafkaProducer(**kwargs)
    try:
        connected = producer.bootstrap_connected()
        if not connected:
            raise RuntimeError("未能连接到 Kafka Bootstrap Servers。")
        return f"Kafka 已连接 ({cfg.get('bootstrapServers')})"
    finally:
        try:
            producer.close(timeout=3)
        except Exception:
            pass


def _test_rabbitmq_sync(cfg: dict[str, Any]) -> str:
    conn = _open_rabbitmq_connection(cfg, timeout_sec=6.0)
    try:
        ch = conn.channel()
        ch.close()
        return "RabbitMQ 通道握手成功"
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _test_redis_sync(cfg: dict[str, Any]) -> str:
    client = _open_redis_client(cfg, timeout_sec=5.0)
    try:
        if not client.ping():
            raise RuntimeError("Redis PING 未返回 True。")
        info = client.info("server")
        ver = info.get("redis_version") if isinstance(info, dict) else None
        return f"Redis PING 成功{f' (v{ver})' if ver else ''}"
    finally:
        try:
            client.close()
        except Exception:
            pass


async def test_output_target(kind: str, config: dict[str, Any]) -> dict[str, Any]:
    t0 = time.perf_counter()
    if kind == "kafka":
        detail = await asyncio.to_thread(_test_kafka_sync, config)
    elif kind == "rabbitmq":
        detail = await asyncio.to_thread(_test_rabbitmq_sync, config)
    elif kind == "redis_stream":
        detail = await asyncio.to_thread(_test_redis_sync, config)
    elif kind == "webhook":
        url = str(config.get("url") or "").strip()
        if not url or not url.startswith(("http://", "https://")):
            raise ValueError("Webhook URL 必须以 http:// 或 https:// 开头。")
        timeout_sec = max(1.0, min(30.0, float(config.get("timeoutSec") or 8.0)))
        headers = {str(k): str(v) for k, v in (config.get("headers") or {}).items() if str(k).strip()}
        auth_type = str(config.get("authType") or "none").strip().lower()
        auth_token = str(config.get("authToken") or "")
        if auth_type == "bearer" and auth_token:
            headers.setdefault("Authorization", f"Bearer {auth_token}")
        elif auth_type == "header" and auth_token:
            hname = str(config.get("authHeaderName") or "X-API-Key").strip() or "X-API-Key"
            headers.setdefault(hname, auth_token)
        async with httpx.AsyncClient(timeout=timeout_sec) as client:
            resp = await client.head(url, headers=headers)
            if resp.status_code == 405:
                resp = await client.options(url, headers=headers)
            if resp.status_code >= 500:
                raise RuntimeError(f"目标服务返回 HTTP {resp.status_code}")
            detail = f"HTTP {resp.status_code} 可达 ({url})"
    else:
        raise ValueError(f"不支持测试连接器类型：{kind}")

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    return {"ok": True, "kind": kind, "latencyMs": latency_ms, "detail": detail}


def _resolve_target_runtime_config(
    kind: str,
    node_cfg: dict[str, Any],
    context: OutputEmitContext | None,
    resolve_val: Callable[[Any], Any],
    inline_webhook_url: str = "",
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    profile: dict[str, Any] | None = None
    if kind == "kafka":
        tid = str(resolve_val(node_cfg.get("kafkaTargetId", "")) or "").strip()
        if context and context.resolve_target:
            profile = context.resolve_target(tid or None, "kafka")
        if profile is None:
            raise ValueError("未配置 Kafka 连接器，请先在数据存储/连接器管理中配置后再启用。")
        merged = dict(profile.get("config") or {})
        topic_override = str(resolve_val(node_cfg.get("kafkaTopic", "")) or "").strip()
        if topic_override:
            merged["topic"] = topic_override
        key_override = str(resolve_val(node_cfg.get("kafkaKeyField", "")) or "").strip()
        if key_override:
            merged["keyField"] = key_override
        return profile, merged

    if kind == "rabbitmq":
        tid = str(resolve_val(node_cfg.get("rabbitmqTargetId", "")) or "").strip()
        if context and context.resolve_target:
            profile = context.resolve_target(tid or None, "rabbitmq")
        if profile is None:
            raise ValueError("未配置 RabbitMQ 连接器，请先在数据存储/连接器管理中配置后再启用。")
        merged = dict(profile.get("config") or {})
        ex_override = str(resolve_val(node_cfg.get("rabbitmqExchange", "")) or "").strip()
        rk_override = str(resolve_val(node_cfg.get("rabbitmqRoutingKey", "")) or "").strip()
        q_override = str(resolve_val(node_cfg.get("rabbitmqQueue", "")) or "").strip()
        if ex_override:
            merged["exchange"] = ex_override
        if rk_override:
            merged["routingKey"] = rk_override
        if q_override:
            merged["queue"] = q_override
        return profile, merged

    if kind == "redis_stream":
        tid = str(resolve_val(node_cfg.get("redisTargetId", "")) or "").strip()
        if context and context.resolve_target:
            profile = context.resolve_target(tid or None, "redis_stream")
        if profile is None:
            raise ValueError("未配置 Redis Stream 连接器，请先在数据存储/连接器管理中配置后再启用。")
        merged = dict(profile.get("config") or {})
        stream_override = str(resolve_val(node_cfg.get("redisStreamKey", "")) or "").strip()
        if stream_override:
            merged["streamKey"] = stream_override
        max_len_override = resolve_val(node_cfg.get("redisMaxLen"))
        if max_len_override not in (None, "", 0, "0"):
            merged["maxLen"] = int(max_len_override)
        return profile, merged

    # webhook
    tid = str(resolve_val(node_cfg.get("webhookTargetId", "")) or "").strip()
    if context and context.resolve_target:
        profile = context.resolve_target(tid or None, "webhook")
    if profile is None and not inline_webhook_url:
        raise ValueError("未配置 Webhook 连接器，请先配置连接器或填写 Webhook URL。")
    merged = dict((profile or {}).get("config") or {})
    if inline_webhook_url:
        merged["url"] = inline_webhook_url
    return profile, merged


async def dispatch_output_targets(
    *,
    node_id: str,
    node_cfg: dict[str, Any],
    resolve_val: Callable[[Any], Any],
    session: Any,
    context: OutputEmitContext | None,
    run_id: str,
    dataset_name: str,
    records: list[Any],
    bucket: list[Any],
    export_fmt: str,
    export_path: str,
    webhook_url: str,
    cache_refs_per_item: list[list[dict[str, Any]]] | None = None,
    dedupe_key: str = "",
) -> dict[str, Any]:
    targets = normalize_output_targets(node_cfg, export_format=export_fmt, webhook_url=webhook_url)
    emitted_at = utc_now_iso()
    effective_run_id = (context.run_id if context and context.run_id else None) or run_id or f"run_{int(time.time())}"
    delivery_mode = "batch" if str(node_cfg.get("deliveryMode") or "per_record") == "batch" else "per_record"
    wrap_envelope = bool(node_cfg.get("wrapEnvelope", True))
    on_error = "continue_and_log" if str(node_cfg.get("onTargetError") or "fail_task") == "continue_and_log" else "fail_task"

    deliveries: list[dict[str, Any]] = []
    export_file = ""
    errors: list[str] = []

    for kind in targets:
        if kind == "local_db":
            continue
        if kind == "local_file":
            fmt = export_fmt if export_fmt in ("jsonl", "json", "csv", "xlsx") else "jsonl"
            if bucket:
                try:
                    art = session.artifacts.export_dataset(
                        bucket, dataset_name=dataset_name, fmt=fmt, custom_path=export_path
                    )
                    export_file = art["path"]
                    deliveries.append(
                        {
                            "kind": "local_file",
                            "label": TARGET_LABELS["local_file"],
                            "targetId": None,
                            "destination": art["filename"],
                            "status": "ok",
                            "count": len(bucket),
                            "deliveredAt": utc_now_iso(),
                            "error": None,
                        }
                    )
                except Exception as exc:
                    err_msg = f"本地文件导出失败：{exc}"
                    errors.append(err_msg)
                    deliveries.append(
                        {
                            "kind": "local_file",
                            "label": TARGET_LABELS["local_file"],
                            "targetId": None,
                            "destination": export_path or f"{dataset_name}.{fmt}",
                            "status": "error",
                            "count": 0,
                            "deliveredAt": utc_now_iso(),
                            "error": str(exc),
                        }
                    )
            continue

        if not records:
            continue

        profile: dict[str, Any] | None = None
        destination = ""
        try:
            profile, merged_cfg = _resolve_target_runtime_config(
                kind, node_cfg, context, resolve_val, inline_webhook_url=webhook_url
            )
            common_kwargs = {
                "context": context,
                "run_id": effective_run_id,
                "dataset_name": dataset_name,
                "node_id": node_id,
                "delivery_mode": delivery_mode,
                "wrap_envelope": wrap_envelope,
                "emitted_at": emitted_at,
            }
            if kind == "kafka":
                destination = await deliver_kafka(merged_cfg, records, **common_kwargs)
            elif kind == "rabbitmq":
                destination = await deliver_rabbitmq(merged_cfg, records, **common_kwargs)
            elif kind == "redis_stream":
                destination = await deliver_redis_stream(merged_cfg, records, **common_kwargs)
            elif kind == "webhook":
                destination = await deliver_webhook(
                    merged_cfg,
                    records,
                    delivery_mode="batch" if not profile and webhook_url and "deliveryMode" not in node_cfg else delivery_mode,
                    wrap_envelope=wrap_envelope,
                    context=context,
                    run_id=effective_run_id,
                    dataset_name=dataset_name,
                    node_id=node_id,
                    emitted_at=emitted_at,
                )
            deliveries.append(
                {
                    "kind": kind,
                    "label": TARGET_LABELS.get(kind, kind),
                    "targetId": profile["id"] if profile else None,
                    "targetName": profile["name"] if profile else None,
                    "destination": destination,
                    "status": "ok",
                    "count": len(records),
                    "deliveredAt": utc_now_iso(),
                    "error": None,
                }
            )
        except Exception as exc:
            err_msg = f"{TARGET_LABELS.get(kind, kind)} 推送失败：{exc}"
            errors.append(err_msg)
            deliveries.append(
                {
                    "kind": kind,
                    "label": TARGET_LABELS.get(kind, kind),
                    "targetId": profile["id"] if profile else None,
                    "targetName": profile["name"] if profile else None,
                    "destination": destination,
                    "status": "error",
                    "count": 0,
                    "deliveredAt": utc_now_iso(),
                    "error": str(exc),
                }
            )

    persisted_count = 0
    inserted_count = 0
    deduped_count = 0
    persisted_ids: list[str] = []
    if "local_db" in targets and records and context and context.persist_records:
        summary_label = context.storage_summary() if context.storage_summary else "数据中心"
        local_receipt = {
            "kind": "local_db",
            "label": f"数据中心 ({summary_label})",
            "targetId": None,
            "destination": summary_label,
            "status": "ok",
            "count": len(records),
            "deliveredAt": emitted_at,
            "error": None,
        }
        all_deliveries = [local_receipt, *deliveries]
        try:
            persist_kwargs: dict[str, Any] = {
                "run_id": effective_run_id,
                "rule_id": context.rule_id,
                "rule_name": context.rule_name,
                "schedule_id": context.schedule_id,
                "trigger_source": context.trigger_source,
                "node_id": node_id,
                "dataset_name": dataset_name,
                "items": records,
                "deliveries": all_deliveries,
                "emitted_at": emitted_at,
            }
            try:
                sig = inspect.signature(context.persist_records)
                has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                if cache_refs_per_item is not None and ("cache_refs_per_item" in sig.parameters or has_varkw):
                    persist_kwargs["cache_refs_per_item"] = cache_refs_per_item
                if dedupe_key and ("dedupe_key" in sig.parameters or has_varkw):
                    persist_kwargs["dedupe_key"] = dedupe_key
            except (TypeError, ValueError):
                if cache_refs_per_item is not None:
                    persist_kwargs["cache_refs_per_item"] = cache_refs_per_item
                if dedupe_key:
                    persist_kwargs["dedupe_key"] = dedupe_key

            persist_res = context.persist_records(**persist_kwargs)
            if isinstance(persist_res, dict):
                persisted_ids = list(persist_res.get("recordIds") or [])
                inserted_count = int(persist_res.get("insertedCount", len(persisted_ids)))
                deduped_count = int(persist_res.get("dedupedCount", 0))
                persisted_count = int(persist_res.get("persistedCount", len(persisted_ids)))
            else:
                persisted_ids = list(persist_res or [])
                inserted_count = len(persisted_ids)
                deduped_count = 0
                persisted_count = len(persisted_ids)
            local_receipt["insertedCount"] = inserted_count
            local_receipt["dedupedCount"] = deduped_count
            deliveries = all_deliveries
        except Exception as exc:
            # Never swallow Data Center persistence failures silently: fail the output.emit step
            # so downstream cache/watermark commits are skipped and retries cannot lose data.
            raise RuntimeError(f"数据中心入库失败：{exc}") from exc
    elif "local_db" in targets:
        deliveries = [
            {
                "kind": "local_db",
                "label": TARGET_LABELS["local_db"],
                "targetId": None,
                "destination": "memory",
                "status": "skipped",
                "count": 0,
                "deliveredAt": emitted_at,
                "error": "当前上下文未绑定持久存储",
            },
            *deliveries,
        ]

    if errors and on_error == "fail_task":
        raise RuntimeError("；".join(errors))

    return {
        "exportFile": export_file,
        "deliveries": deliveries,
        "persistedCount": persisted_count,
        "insertedCount": inserted_count,
        "dedupedCount": deduped_count,
        "persistedIds": persisted_ids,
        "errors": errors,
    }


async def deliver_to_profile(
    profile: dict[str, Any],
    items: list[Any],
    *,
    context: OutputEmitContext | None,
    run_id: str,
    dataset_name: str,
    node_id: str,
    overrides: dict[str, Any] | None = None,
    delivery_mode: str = "per_record",
    wrap_envelope: bool = True,
) -> dict[str, Any]:
    kind = str(profile["kind"])
    merged_cfg = dict(profile.get("config") or {})
    if overrides:
        for k, v in overrides.items():
            if v not in (None, ""):
                merged_cfg[k] = v
    emitted_at = utc_now_iso()
    common_kwargs = {
        "context": context,
        "run_id": run_id,
        "dataset_name": dataset_name,
        "node_id": node_id,
        "delivery_mode": delivery_mode,
        "wrap_envelope": wrap_envelope,
        "emitted_at": emitted_at,
    }
    destination = ""
    try:
        if kind == "kafka":
            destination = await deliver_kafka(merged_cfg, items, **common_kwargs)
        elif kind == "rabbitmq":
            destination = await deliver_rabbitmq(merged_cfg, items, **common_kwargs)
        elif kind == "redis_stream":
            destination = await deliver_redis_stream(merged_cfg, items, **common_kwargs)
        elif kind == "webhook":
            destination = await deliver_webhook(merged_cfg, items, **common_kwargs)
        else:
            raise ValueError(f"不支持补推的连接器类型：{kind}")
        return {
            "kind": kind,
            "label": TARGET_LABELS.get(kind, kind),
            "targetId": profile["id"],
            "targetName": profile["name"],
            "destination": destination,
            "status": "ok",
            "count": len(items),
            "deliveredAt": utc_now_iso(),
            "error": None,
        }
    except Exception as exc:
        return {
            "kind": kind,
            "label": TARGET_LABELS.get(kind, kind),
            "targetId": profile["id"],
            "targetName": profile["name"],
            "destination": destination,
            "status": "error",
            "count": 0,
            "deliveredAt": utc_now_iso(),
            "error": str(exc),
        }
