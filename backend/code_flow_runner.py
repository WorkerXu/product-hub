"""Isolated subprocess Code Flow runner with ephemeral loopback JSON-RPC bridge."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import signal
import sys
import time
from typing import Any, Awaitable, Callable
import uuid

import httpx

from backend.code_flow_schema import normalize_code_flow_workflow, validate_code_flow_inputs
from backend.code_flow_security import (
    SecretRedactor,
    collect_secret_values_from_inputs,
)
from backend.store import DesktopStore
from geefox_actuator.browser.provider import NoBrowserProvider
from geefox_actuator.browser.proxy import ProxyResolverContext, ProxySpec
from geefox_actuator.browser.session import BrowserSession
from geefox_actuator.engine.nodes.ai_doc_nodes import _strip_json_fences, exec_doc_ocr
from geefox_actuator.engine.nodes.cache_nodes import _build_cache_key, _open_cache_backend
from geefox_actuator.engine.nodes.storage_system_nodes import exec_io_database, exec_io_file
from geefox_actuator.engine.scope import ExecutionScope, StateStore
from geefox_actuator.models.events import utc_now_iso
from geefox_actuator.models.ir import GFlowNode

log = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_WORKER_SCRIPT = Path(__file__).resolve().parent / "code_flow_worker.py"
_MAX_STAGE_LOGS = 500
_MAX_RUN_LOGS = 2000
_MAX_DATASET_SNAPSHOT_ROWS = 5000


async def terminate_process_group(proc: asyncio.subprocess.Process | None, *, grace_sec: float = 1.0) -> None:
    """Terminate a child subprocess and its entire process group (SIGTERM -> grace -> SIGKILL)."""
    if proc is None or proc.returncode is not None:
        return
    pid = proc.pid
    try:
        if sys.platform != "win32" and pid:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        else:
            proc.terminate()
    except ProcessLookupError:
        return
    except Exception:
        with suppress(Exception):
            proc.terminate()

    try:
        await asyncio.wait_for(proc.wait(), timeout=max(0.1, grace_sec))
        return
    except asyncio.TimeoutError:
        pass

    try:
        if sys.platform != "win32" and pid:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        else:
            proc.kill()
    except ProcessLookupError:
        return
    except Exception:
        with suppress(Exception):
            proc.kill()
    with suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=3.0)


@dataclass
class CodeFlowRunResult:
    runId: str
    ruleId: str
    status: str  # "completed" | "failed" | "stopped"
    durationMs: float
    error: str | None = None
    traceback: str | None = None
    result: Any = None
    stages: list[dict[str, Any]] = field(default_factory=list)
    datasets: dict[str, list[Any]] = field(default_factory=dict)
    logs: list[dict[str, Any]] = field(default_factory=list)
    dryRun: bool = False
    httpStats: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.status == "completed",
            "runId": self.runId,
            "ruleId": self.ruleId,
            "flowKind": "code",
            "status": self.status,
            "durationMs": round(self.durationMs, 1),
            "error": self.error,
            "result": self.result,
            "stages": self.stages,
            "traces": self.stages,
            "datasets": self.datasets,
            "logs": self.logs,
            "dryRun": self.dryRun,
            "httpStats": self.httpStats,
        }


class _NoOpReadonlyCache:
    """Dry-run fallback when local SQLite cache DB does not yet exist on disk."""

    async def get(self, key: str, *, sliding_ttl: int | None = None) -> tuple[bool, Any, float]:
        return False, None, -2.0

    async def exists_many(self, keys: list[str]) -> list[bool]:
        return [False for _ in keys]

    async def close(self) -> None:
        return None


class _DryRunSentinel:
    pass


_DELETED_SENTINEL = _DryRunSentinel()


class CodeFlowRunner:
    """Executes a Code Flow inside an isolated Python subprocess with loopback JSON-RPC."""

    def __init__(
        self,
        *,
        store: DesktopStore,
        node_manager: Any = None,
        pi_service: Any = None,
        broadcaster: Any = None,
        proxy_context: ProxyResolverContext | None = None,
        on_progress: Callable[[list[dict[str, Any]], dict[str, list[Any]], str], Awaitable[None] | None] | None = None,
        emit_hook_after_persist: Callable[[str, list[Any], dict[str, Any]], Awaitable[None] | None] | None = None,
    ) -> None:
        self.store = store
        self.node_manager = node_manager
        self.pi_service = pi_service
        self.broadcaster = broadcaster
        self.proxy_context = proxy_context
        self.on_progress = on_progress
        self.emit_hook_after_persist = emit_hook_after_persist

        self.live_stages: list[dict[str, Any]] = []
        self.live_datasets: dict[str, list[Any]] = {}
        self._proc: asyncio.subprocess.Process | None = None
        self._stop_requested = False

    def request_stop(self) -> None:
        self._stop_requested = True
        proc = self._proc
        if proc is not None and proc.returncode is None:
            try:
                if sys.platform != "win32" and proc.pid:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                else:
                    proc.terminate()
            except Exception:
                with suppress(Exception):
                    proc.terminate()

    def _open_cache_for_run(self, *, dry_run: bool) -> tuple[dict[str, Any], Any]:
        if self.node_manager is None:
            raise RuntimeError("节点管理器不可用，无法访问持久化缓存。")
        prof = self.node_manager.resolve_profile("builtin.cache", "")
        pvals = prof["values"]
        driver = str(pvals.get("driver") or "sqlite_local")
        if dry_run:
            if driver == "sqlite_local":
                db_name = str(pvals.get("dbName") or "cache.db").strip()
                db_path = self.node_manager.root.parent / "cache" / Path(db_name).name
                if not db_path.exists():
                    return prof, _NoOpReadonlyCache()
                _, backend = _open_cache_backend(self.node_manager, "")
                return prof, backend
            # External backends are never written during dry-run; read-only overlay only.
            return prof, _NoOpReadonlyCache()
        return _open_cache_backend(self.node_manager, "")

    async def run(
        self,
        workflow_raw: dict[str, Any],
        *,
        inputs: dict[str, Any] | None = None,
        run_id: str | None = None,
        rule_id: str | None = None,
        rule_name: str | None = None,
        dry_run: bool = False,
        mode: str | None = None,
        trigger_source: str = "manual",
        schedule_id: str | None = None,
        timeout_seconds: float | None = None,
    ) -> CodeFlowRunResult:
        workflow = normalize_code_flow_workflow(workflow_raw, validate_syntax=True)
        resolved_inputs = validate_code_flow_inputs(workflow, inputs)

        effective_run_id = run_id or f"{'dry' if dry_run else 'run'}_{uuid.uuid4().hex[:16]}"
        effective_rule_id = str(rule_id or workflow.get("id") or effective_run_id)
        effective_rule_name = str(rule_name or workflow.get("name") or effective_rule_id)
        effective_mode = str(mode or ("dry_run" if dry_run else trigger_source or "production"))
        effective_timeout = float(
            timeout_seconds
            if timeout_seconds is not None
            else (workflow.get("timeoutSeconds") or 1800)
        )

        # Ensure shared modules are materialized on disk before spawning worker.
        code_modules_dir = await asyncio.to_thread(self.store.materialize_shared_modules)

        # Prepare secret redactor with any sensitive runtime input values.
        redactor = SecretRedactor(
            collect_secret_values_from_inputs(resolved_inputs, workflow.get("inputs"))
        )
        required_secrets = {
            str(s).strip()
            for s in (workflow.get("requiredSecrets") or [])
            if str(s).strip()
        }

        stages: list[dict[str, Any]] = []
        stages_by_id: dict[str, dict[str, Any]] = {}
        stage_start_mono: dict[str, float] = {}
        datasets: dict[str, list[Any]] = {}
        run_logs: list[dict[str, Any]] = []
        active_stage_id: str | None = None

        self.live_stages = stages
        self.live_datasets = datasets

        # Ephemeral overlays for dry_run=True (zero mutations to real DB/KV/dedupe)
        dry_kv: dict[tuple[str, str], Any] = {}
        dry_dedupe: dict[str, set[str]] = {}

        # Host-side ExecutionScope for managed node proxies (io.database / io.file / doc.ocr)
        proxy_scope = ExecutionScope(
            inputs={"$runId": effective_run_id},
            state_store=StateStore([]),
            local_bindings={"$runId": effective_run_id},
            dry_run=dry_run,
        )
        proxy_session = BrowserSession(
            session_id=f"codeflow_{effective_run_id}",
            provider=NoBrowserProvider(),
            headless=True,
            artifact_dir=str(self.store.data_dir / "artifacts"),
        )

        completion_state: dict[str, Any] = {
            "completed": False,
            "failed": False,
            "result": None,
            "error": None,
            "traceback": None,
            "httpStats": {},
        }

        async def _notify_stage_progress(label: str) -> None:
            if self.broadcaster is not None:
                try:
                    self.broadcaster.publish(
                        "tasks",
                        "stage_updated",
                        entity_id=effective_run_id,
                        meta={
                            "ruleId": effective_rule_id,
                            "label": label,
                            "stages": [
                                {
                                    "id": s["id"],
                                    "name": s["name"],
                                    "label": s["label"],
                                    "status": s["status"],
                                    "durationMs": s["durationMs"],
                                    "datasets": s["datasets"],
                                }
                                for s in stages
                            ],
                        },
                    )
                except Exception:
                    pass
            if self.on_progress is not None:
                try:
                    res = self.on_progress(stages, datasets, label)
                    if asyncio.iscoroutine(res):
                        await res
                except Exception:
                    pass

        def _append_log(entry: dict[str, Any], stage_id: str | None) -> None:
            if len(run_logs) < _MAX_RUN_LOGS:
                run_logs.append(entry)
            target_sid = stage_id or active_stage_id
            if target_sid and target_sid in stages_by_id:
                s_logs = stages_by_id[target_sid]["logs"]
                if len(s_logs) < _MAX_STAGE_LOGS:
                    s_logs.append(entry)

        async def _kv_get(namespace: str, key: str) -> dict[str, Any]:
            pair = (namespace, key)
            if dry_run and pair in dry_kv:
                val = dry_kv[pair]
                if val is _DELETED_SENTINEL:
                    return {"found": False, "value": None}
                return {"found": True, "value": val}
            prof, backend = self._open_cache_for_run(dry_run=dry_run)
            try:
                prefix = str((prof.get("values") or {}).get("keyPrefix") or "geefox")
                phys_key = _build_cache_key(prefix, namespace, key, hash_key=False)
                found, val, _ = await backend.get(phys_key)
                return {"found": bool(found), "value": val if found else None}
            finally:
                await backend.close()

        async def _kv_set(namespace: str, key: str, value: Any, ttl_seconds: int | None) -> dict[str, Any]:
            if dry_run:
                dry_kv[(namespace, key)] = value
                return {"written": True, "dryRun": True}
            prof, backend = self._open_cache_for_run(dry_run=False)
            try:
                prefix = str((prof.get("values") or {}).get("keyPrefix") or "geefox")
                phys_key = _build_cache_key(prefix, namespace, key, hash_key=False)
                ttl = 0 if ttl_seconds is None else max(0, int(ttl_seconds))
                written = await backend.set(phys_key, value, ttl, condition="always")
                return {"written": bool(written), "dryRun": False}
            finally:
                await backend.close()

        async def _kv_delete(namespace: str, key: str) -> dict[str, Any]:
            if dry_run:
                dry_kv[(namespace, key)] = _DELETED_SENTINEL
                return {"deleted": 1, "dryRun": True}
            prof, backend = self._open_cache_for_run(dry_run=False)
            try:
                prefix = str((prof.get("values") or {}).get("keyPrefix") or "geefox")
                phys_key = _build_cache_key(prefix, namespace, key, hash_key=False)
                deleted = await backend.delete(phys_key, by_prefix=False)
                return {"deleted": int(deleted), "dryRun": False}
            finally:
                await backend.close()

        async def _dedupe_check_new(namespace: str, keys: list[str]) -> list[str]:
            unique_keys = list(dict.fromkeys(str(k).strip() for k in keys if str(k).strip()))
            if not unique_keys:
                return []
            overlay = dry_dedupe.get(namespace, set()) if dry_run else set()
            candidates = [k for k in unique_keys if k not in overlay]
            if not candidates:
                return []
            prof, backend = self._open_cache_for_run(dry_run=dry_run)
            try:
                prefix = str((prof.get("values") or {}).get("keyPrefix") or "geefox")
                phys_keys = [_build_cache_key(prefix, namespace, k, hash_key=True) for k in candidates]
                hits = await backend.exists_many(phys_keys)
                return [k for k, hit in zip(candidates, hits) if not hit]
            finally:
                await backend.close()

        async def _dedupe_commit(namespace: str, keys: list[str], ttl_seconds: int = 0) -> int:
            unique_keys = list(dict.fromkeys(str(k).strip() for k in keys if str(k).strip()))
            if not unique_keys:
                return 0
            if dry_run:
                bucket = dry_dedupe.setdefault(namespace, set())
                before = len(bucket)
                bucket.update(unique_keys)
                return len(bucket) - before
            prof, backend = self._open_cache_for_run(dry_run=False)
            try:
                prefix = str((prof.get("values") or {}).get("keyPrefix") or "geefox")
                ttl = max(0, int(ttl_seconds or 0))
                entries = [(_build_cache_key(prefix, namespace, k, hash_key=True), True, ttl) for k in unique_keys]
                flags = await backend.set_many(entries, if_absent=False)
                return sum(1 for f in flags if f)
            finally:
                await backend.close()

        async def _handle_llm_complete(params: dict[str, Any]) -> dict[str, Any]:
            if self.node_manager is None:
                raise RuntimeError("节点管理器不可用，无法调用大模型服务。")
            profile_id = str(params.get("profile") or "").strip()
            prof = self.node_manager.resolve_profile("ai.llm", profile_id)
            pvals = prof["values"]
            if str(pvals.get("mode") or "reuse_agent") == "reuse_agent":
                agent_cfg = self.node_manager.read_agent_llm_settings()
                base_url = agent_cfg["baseUrl"].rstrip("/")
                api_key = agent_cfg["apiKey"].strip()
                default_model = agent_cfg["model"]
                default_temp = agent_cfg["temperature"]
            else:
                base_url = str(pvals.get("baseUrl") or "https://api.openai.com/v1").rstrip("/")
                api_key = str(pvals.get("apiKey") or "").strip()
                default_model = str(pvals.get("model") or "gpt-4o-mini").strip()
                default_temp = float(pvals.get("defaultTemperature") if pvals.get("defaultTemperature") is not None else 0.2)

            if api_key:
                redactor.register(api_key)

            model = str(params.get("model") or "").strip() or default_model
            temp_raw = params.get("temperature")
            temperature = float(temp_raw) if temp_raw is not None else default_temp
            max_tokens = max(64, int(params.get("maxTokens") or 2048))
            json_mode = bool(params.get("jsonMode"))
            system_prompt = str(params.get("system") or "").strip()
            prompt = str(params.get("prompt") or "").strip()
            if not prompt:
                raise ValueError("ctx.llm.complete 需要提供 prompt。")

            messages: list[dict[str, Any]] = []
            sys_parts = [system_prompt] if system_prompt else []
            if json_mode:
                sys_parts.append("你必须严格输出合法的 JSON 对象或数组，不要包含额外解释性文字。")
            if sys_parts:
                messages.append({"role": "system", "content": "\n\n".join(sys_parts)})
            messages.append({"role": "user", "content": prompt})

            req_payload: dict[str, Any] = {
                "model": model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            if json_mode:
                req_payload["response_format"] = {"type": "json_object"}
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
            async with httpx.AsyncClient(timeout=90.0, trust_env=False) as client:
                resp = await client.post(f"{base_url}/chat/completions", headers=headers, json=req_payload)
                if resp.status_code == 400 and "response_format" in req_payload:
                    req_payload.pop("response_format", None)
                    resp = await client.post(f"{base_url}/chat/completions", headers=headers, json=req_payload)
                resp.raise_for_status()
                body = resp.json()
            choices = body.get("choices") or []
            content_out = str(choices[0].get("message", {}).get("content") or "") if choices else ""
            parsed_data: Any = None
            if json_mode and content_out.strip():
                parsed_data = json.loads(_strip_json_fences(content_out))
            return {
                "text": content_out,
                "data": parsed_data,
                "model": body.get("model", model),
                "usage": body.get("usage") or {},
            }

        async def _dispatch_rpc(method: str, params: dict[str, Any]) -> Any:
            nonlocal active_stage_id

            if method == "run.bootstrap":
                return {
                    "entryCode": workflow["entryCode"],
                    "inputs": resolved_inputs,
                    "runId": effective_run_id,
                    "flowId": effective_rule_id,
                    "dryRun": dry_run,
                    "mode": effective_mode,
                    "codeModulesDir": str(code_modules_dir),
                    "secretValuesToRedact": collect_secret_values_from_inputs(
                        resolved_inputs,
                        workflow.get("inputs"),
                    ),
                }

            if method == "secrets.get":
                profile_name = str(params.get("profileName") or "").strip()
                if not profile_name:
                    raise ValueError("secret profile 名称不能为空。")
                if required_secrets and profile_name not in required_secrets:
                    raise PermissionError(
                        f"Code Flow 未在 requiredSecrets 中声明凭据 '{profile_name}'，已拒绝访问。"
                    )
                resolved = await asyncio.to_thread(self.store.resolve_secret_profile, profile_name)
                redactor.register_mapping(resolved)
                return resolved

            if method == "stage.start":
                sid = str(params.get("id") or params.get("name") or f"stage_{len(stages) + 1}")
                sname = str(params.get("name") or sid)
                slabel = str(params.get("label") or sname)
                started_at = str(params.get("startedAt") or utc_now_iso())
                stage_obj: dict[str, Any] = {
                    "id": sid,
                    "name": sname,
                    "label": slabel,
                    "status": "running",
                    "startedAt": started_at,
                    "finishedAt": None,
                    "durationMs": 0.0,
                    "metrics": {},
                    "datasets": {},
                    "logs": [],
                    "error": None,
                }
                stages.append(stage_obj)
                stages_by_id[sid] = stage_obj
                stage_start_mono[sid] = time.perf_counter()
                active_stage_id = sid
                await _notify_stage_progress(f"正在执行 {slabel}")
                return {"ok": True, "id": sid}

            if method == "stage.finish":
                sid = str(params.get("id") or "")
                stage_obj = stages_by_id.get(sid)
                if stage_obj is not None:
                    status = str(params.get("status") or "completed")
                    stage_obj["status"] = status
                    stage_obj["finishedAt"] = str(params.get("finishedAt") or utc_now_iso())
                    t0 = stage_start_mono.get(sid)
                    if t0 is not None:
                        stage_obj["durationMs"] = round((time.perf_counter() - t0) * 1000.0, 1)
                    if isinstance(params.get("metrics"), dict):
                        stage_obj["metrics"].update(redactor.redact_obj(params["metrics"]))
                    if params.get("error"):
                        stage_obj["error"] = redactor.redact_text(str(params["error"]))
                    if active_stage_id == sid:
                        active_stage_id = None
                    status_label = "已完成" if status == "completed" else ("已跳过" if status == "skipped" else "执行失败")
                    await _notify_stage_progress(f"{status_label} {stage_obj['label']}")
                return {"ok": True}

            if method == "log.append":
                entry = {
                    "timestamp": str(params.get("timestamp") or utc_now_iso()),
                    "level": str(params.get("level") or "info").lower(),
                    "message": redactor.redact_text(str(params.get("message") or "")),
                    "fields": redactor.redact_obj(params.get("fields") or {}),
                }
                _append_log(entry, params.get("stageId"))
                return {"ok": True}

            if method == "kv.get":
                return await _kv_get(str(params.get("namespace") or "default"), str(params.get("key") or ""))

            if method == "kv.set":
                return await _kv_set(
                    str(params.get("namespace") or "default"),
                    str(params.get("key") or ""),
                    params.get("value"),
                    params.get("ttlSeconds"),
                )

            if method == "kv.delete":
                return await _kv_delete(str(params.get("namespace") or "default"), str(params.get("key") or ""))

            if method == "checkpoint.get":
                ns = str(params.get("namespace") or "").strip() or f"checkpoint:{effective_rule_id}"
                return await _kv_get(ns, str(params.get("name") or ""))

            if method == "checkpoint.set":
                ns = str(params.get("namespace") or "").strip() or f"checkpoint:{effective_rule_id}"
                return await _kv_set(ns, str(params.get("name") or ""), params.get("value"), 0)

            if method == "dedupe.check_new":
                ns = str(params.get("namespace") or "default").strip() or "default"
                keys = [str(k) for k in (params.get("keys") or [])]
                fresh = await _dedupe_check_new(ns, keys)
                return {"freshKeys": fresh}

            if method == "dedupe.commit":
                ns = str(params.get("namespace") or "default").strip() or "default"
                keys = [str(k) for k in (params.get("keys") or [])]
                ttl = int(params.get("ttlSeconds") or 0)
                committed = await _dedupe_commit(ns, keys, ttl_seconds=ttl)
                return {"committed": committed}

            if method == "data.emit":
                dataset = str(params.get("dataset") or "").strip()
                if not dataset:
                    raise ValueError("dataset 名称不能为空。")
                emit_mode = str(params.get("mode") or "full").strip().lower()
                if emit_mode not in ("full", "incremental"):
                    raise ValueError("emit mode 必须为 'full' 或 'incremental'。")
                items_in = params.get("items") or []
                if not isinstance(items_in, list):
                    items_in = [items_in]
                bkey_field = params.get("businessKeyField")
                explicit_bkeys = params.get("businessKeys")
                dedupe_ns = str(params.get("dedupeNamespace") or "").strip() or f"dataset:{dataset}"
                stage_id = params.get("stageId") or active_stage_id
                received_count = len(items_in)

                # Normalize business keys per item
                normalized_items: list[tuple[Any, str | None]] = []
                for idx, item in enumerate(items_in):
                    exp_k = explicit_bkeys[idx] if isinstance(explicit_bkeys, list) and idx < len(explicit_bkeys) else None
                    bk = self.store._normalize_business_key(item, dedupe_key=bkey_field, explicit_key=exp_k)  # noqa: SLF001
                    normalized_items.append((item, bk))

                skipped_count = 0
                if emit_mode == "incremental":
                    keyed_list = [bk for _, bk in normalized_items if bk is not None]
                    fresh_key_set = set(await _dedupe_check_new(dedupe_ns, keyed_list)) if keyed_list else set()
                    seen_in_batch: set[str] = set()
                    fresh_pairs: list[tuple[Any, str | None]] = []
                    for item, bk in normalized_items:
                        if bk is not None:
                            if bk not in fresh_key_set or bk in seen_in_batch:
                                skipped_count += 1
                                continue
                            seen_in_batch.add(bk)
                        fresh_pairs.append((item, bk))
                else:
                    fresh_pairs = normalized_items

                fresh_items = [item for item, _ in fresh_pairs]
                fresh_bkeys = [bk for _, bk in fresh_pairs]
                non_null_keys = [bk for bk in fresh_bkeys if bk is not None]

                if dry_run:
                    if non_null_keys:
                        await _dedupe_commit(dedupe_ns, non_null_keys, ttl_seconds=0)
                    ds_bucket = datasets.setdefault(dataset, [])
                    if len(ds_bucket) < _MAX_DATASET_SNAPSHOT_ROWS:
                        ds_bucket.extend(fresh_items[: _MAX_DATASET_SNAPSHOT_ROWS - len(ds_bucket)])
                    emit_summary = {
                        "dataset": dataset,
                        "mode": emit_mode,
                        "received": received_count,
                        "inserted": len(fresh_items),
                        "deduped": 0,
                        "skipped": skipped_count,
                        "dryRun": True,
                        "sample": fresh_items[:3],
                    }
                else:
                    # Prepare cache refs so Data Center record deletion can purge dedupe keys
                    cache_refs_per_item: list[list[dict[str, Any]]] = []
                    cache_prof_id = ""
                    cache_prof_name = ""
                    cache_driver = "sqlite_local"
                    cache_prefix = "geefox"
                    if self.node_manager is not None:
                        try:
                            cprof = self.node_manager.resolve_profile("builtin.cache", "")
                            cvals = cprof.get("values") or {}
                            cache_prof_id = str(cprof.get("id") or "")
                            cache_prof_name = str(cprof.get("name") or "")
                            cache_driver = str(cvals.get("driver") or "sqlite_local")
                            cache_prefix = str(cvals.get("keyPrefix") or "geefox")
                        except Exception:
                            pass
                    for bk in fresh_bkeys:
                        if bk is not None:
                            phys_k = _build_cache_key(cache_prefix, dedupe_ns, bk, hash_key=True)
                            cache_refs_per_item.append([
                                {
                                    "profileId": cache_prof_id,
                                    "profileName": cache_prof_name,
                                    "driver": cache_driver,
                                    "namespace": dedupe_ns,
                                    "key": phys_k,
                                    "rawKey": bk,
                                    "nodeId": str(stage_id or "code_flow"),
                                }
                            ])
                        else:
                            cache_refs_per_item.append([])

                    # 1. Persist idempotently to Data Center with dataset-scoped dedup FIRST!
                    persist_res = await asyncio.to_thread(
                        self.store.record_emitted_items,
                        run_id=effective_run_id,
                        rule_id=effective_rule_id,
                        rule_name=effective_rule_name,
                        schedule_id=schedule_id,
                        trigger_source=trigger_source,
                        node_id=str(stage_id or "code_flow"),
                        dataset_name=dataset,
                        items=fresh_items,
                        deliveries=[
                            {
                                "kind": "local_db",
                                "label": "数据中心入库",
                                "status": "ok",
                                "count": len(fresh_items),
                                "destination": self.store.storage_status().get("activeSummary", "本地 SQLite"),
                            }
                        ]
                        if fresh_items
                        else [],
                        cache_refs_per_item=cache_refs_per_item,
                        dedupe_key=bkey_field,
                        business_keys=fresh_bkeys,
                        dedup_scope="dataset",
                    )

                    # Optional test/fault-injection hook right after DB persistence, BEFORE dedupe commit
                    if self.emit_hook_after_persist is not None:
                        hook_res = self.emit_hook_after_persist(dataset, fresh_items, persist_res)
                        if asyncio.iscoroutine(hook_res):
                            await hook_res

                    # 2. ONLY AFTER DB persistence succeeds: commit dedupe keys!
                    if non_null_keys:
                        await _dedupe_commit(dedupe_ns, non_null_keys, ttl_seconds=0)

                    # 3. Trigger Product Intel ingestion callback on real runs (same as output.emit)
                    record_ids = list(persist_res.get("recordIds") or [])
                    if self.pi_service is not None and record_ids:
                        try:
                            self.pi_service.on_records_persisted(
                                dataset_name=dataset,
                                rule_id=effective_rule_id,
                                record_ids=record_ids,
                                items=fresh_items,
                            )
                        except Exception:
                            pass

                    ds_bucket = datasets.setdefault(dataset, [])
                    if len(ds_bucket) < _MAX_DATASET_SNAPSHOT_ROWS:
                        ds_bucket.extend(fresh_items[: _MAX_DATASET_SNAPSHOT_ROWS - len(ds_bucket)])

                    emit_summary = {
                        "dataset": dataset,
                        "mode": emit_mode,
                        "received": received_count,
                        "inserted": int(persist_res.get("insertedCount") or 0),
                        "deduped": int(persist_res.get("dedupedCount") or 0),
                        "skipped": skipped_count,
                        "dryRun": False,
                    }

                # Attach / accumulate dataset summary on active stage
                if stage_id and stage_id in stages_by_id:
                    stage_ds = stages_by_id[stage_id]["datasets"].setdefault(
                        dataset,
                        {"received": 0, "inserted": 0, "deduped": 0, "skipped": 0, "mode": emit_mode, "dryRun": dry_run},
                    )
                    stage_ds["received"] += int(emit_summary["received"])
                    stage_ds["inserted"] += int(emit_summary["inserted"])
                    stage_ds["deduped"] += int(emit_summary["deduped"])
                    stage_ds["skipped"] += int(emit_summary["skipped"])
                    stage_ds["mode"] = emit_mode
                return emit_summary

            if method == "proxy.resolve":
                prof_name = str(params.get("profile") or "").strip()
                proxy_dict: dict[str, Any] | None = None
                if prof_name:
                    proxy_dict = await asyncio.to_thread(self.store.resolve_proxy, prof_name)
                elif self.proxy_context is not None and isinstance(self.proxy_context.default_override, dict):
                    ov = self.proxy_context.default_override
                    if ov.get("direct") is True:
                        return {"proxyUrl": None}
                    proxy_dict = ov
                if not proxy_dict:
                    return {"proxyUrl": None}
                spec = ProxySpec.from_dict(proxy_dict)
                if spec.password:
                    redactor.register(spec.password)
                return {"proxyUrl": spec.httpx_url()}

            if method == "db.query":
                node = GFlowNode(
                    id="rpc_db_query",
                    slug="rpc_db_query",
                    type="io.database",
                    label="ctx.db.query",
                    config={
                        "profileId": str(params.get("profile") or ""),
                        "operation": "query",
                        "sql": str(params.get("sql") or ""),
                        "params": params.get("params") if params.get("params") is not None else [],
                    },
                )
                return await exec_io_database(node, proxy_session, proxy_scope, node_manager=self.node_manager)

            if method == "db.upsert_batch":
                node = GFlowNode(
                    id="rpc_db_upsert",
                    slug="rpc_db_upsert",
                    type="io.database",
                    label="ctx.db.upsert_batch",
                    config={
                        "profileId": str(params.get("profile") or ""),
                        "operation": "upsertBatch",
                        "table": str(params.get("table") or ""),
                        "items": params.get("rows") or [],
                        "conflictKeys": params.get("conflictKeys") or [],
                    },
                )
                res = await exec_io_database(node, proxy_session, proxy_scope, node_manager=self.node_manager)
                if dry_run and isinstance(res, dict):
                    res.setdefault("dryRun", True)
                return res

            if method == "llm.complete":
                return await _handle_llm_complete(params)

            if method == "ocr.recognize":
                static_body: dict[str, Any] = {}
                if params.get("language"):
                    static_body["language"] = str(params["language"])
                node = GFlowNode(
                    id="rpc_ocr",
                    slug="rpc_ocr",
                    type="doc.ocr",
                    label="ctx.ocr.recognize",
                    config={
                        "profileId": str(params.get("profile") or ""),
                        "sourceType": "base64",
                        "base64Data": str(params.get("imageBase64") or ""),
                        "staticBodyJson": json.dumps(static_body, ensure_ascii=False) if static_body else "{}",
                    },
                )
                return await exec_doc_ocr(node, proxy_session, proxy_scope, node_manager=self.node_manager)

            if method == "file.read_text":
                node = GFlowNode(
                    id="rpc_file_read",
                    slug="rpc_file_read",
                    type="io.file",
                    label="ctx.file.read_text",
                    config={
                        "profileId": str(params.get("profile") or ""),
                        "operation": "readText",
                        "path": str(params.get("relPath") or ""),
                        "encoding": str(params.get("encoding") or "utf-8"),
                    },
                )
                return await exec_io_file(node, proxy_session, proxy_scope, node_manager=self.node_manager)

            if method == "file.write_text":
                node = GFlowNode(
                    id="rpc_file_write",
                    slug="rpc_file_write",
                    type="io.file",
                    label="ctx.file.write_text",
                    config={
                        "profileId": str(params.get("profile") or ""),
                        "operation": "writeText",
                        "path": str(params.get("relPath") or ""),
                        "content": str(params.get("content") or ""),
                        "encoding": str(params.get("encoding") or "utf-8"),
                    },
                )
                res = await exec_io_file(node, proxy_session, proxy_scope, node_manager=self.node_manager)
                if dry_run and isinstance(res, dict):
                    res.setdefault("dryRun", True)
                return res

            if method == "run.complete":
                completion_state["completed"] = True
                completion_state["result"] = redactor.redact_obj(params.get("result"))
                if isinstance(params.get("httpStats"), dict):
                    completion_state["httpStats"] = params["httpStats"]
                return {"ok": True}

            if method == "run.fail":
                completion_state["failed"] = True
                completion_state["error"] = redactor.redact_text(str(params.get("error") or "Code Flow failed"))
                completion_state["traceback"] = redactor.redact_text(str(params.get("traceback") or ""))
                if isinstance(params.get("httpStats"), dict):
                    completion_state["httpStats"] = params["httpStats"]
                return {"ok": True}

            raise ValueError(f"Unknown RPC method: {method}")

        rpc_token = secrets.token_hex(32)
        expected_auth = f"Bearer {rpc_token}"

        async def _send_http_response(
            writer: asyncio.StreamWriter,
            status_code: int,
            reason: str,
            body_obj: dict[str, Any],
            *,
            keep_alive: bool = False,
        ) -> None:
            raw_body = json.dumps(body_obj, ensure_ascii=False, default=str).encode("utf-8")
            conn_hdr = "keep-alive" if keep_alive else "close"
            head = (
                f"HTTP/1.1 {status_code} {reason}\r\n"
                f"Content-Type: application/json; charset=utf-8\r\n"
                f"Content-Length: {len(raw_body)}\r\n"
                f"Connection: {conn_hdr}\r\n"
                f"\r\n"
            ).encode("ascii")
            writer.write(head + raw_body)
            await writer.drain()

        async def _handle_rpc_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                while True:
                    try:
                        header_bytes = await reader.readuntil(b"\r\n\r\n")
                    except (asyncio.IncompleteReadError, ConnectionResetError):
                        break
                    header_text = header_bytes.decode("latin-1", errors="replace")
                    lines = header_text.split("\r\n")
                    if not lines:
                        break
                    req_parts = lines[0].split(" ")
                    if len(req_parts) < 2:
                        await _send_http_response(writer, 400, "Bad Request", {"ok": False, "error": "Malformed request"})
                        break
                    http_method, req_path = req_parts[0].upper(), req_parts[1]
                    headers: dict[str, str] = {}
                    for line in lines[1:]:
                        if ":" in line:
                            k, v = line.split(":", 1)
                            headers[k.strip().lower()] = v.strip()

                    content_len = int(headers.get("content-length") or "0")
                    body_bytes = await reader.readexactly(content_len) if content_len > 0 else b""
                    keep_alive = headers.get("connection", "").lower() != "close"

                    auth_hdr = headers.get("authorization", "")
                    if not hmac.compare_digest(auth_hdr, expected_auth):
                        await _send_http_response(writer, 401, "Unauthorized", {"ok": False, "error": "Unauthorized"})
                        break

                    if http_method != "POST" or req_path != "/rpc":
                        await _send_http_response(writer, 404, "Not Found", {"ok": False, "error": "Not Found"})
                        break

                    try:
                        req_json = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
                        method_name = str(req_json.get("method") or "")
                        rpc_params = req_json.get("params") if isinstance(req_json.get("params"), dict) else {}
                        result_val = await _dispatch_rpc(method_name, rpc_params)
                        await _send_http_response(
                            writer,
                            200,
                            "OK",
                            {"ok": True, "result": result_val},
                            keep_alive=keep_alive,
                        )
                    except Exception as exc:
                        err_msg = redactor.redact_text(str(exc))
                        await _send_http_response(
                            writer,
                            200,
                            "OK",
                            {"ok": False, "error": err_msg, "errorType": type(exc).__name__},
                            keep_alive=keep_alive,
                        )
                    if not keep_alive:
                        break
            except Exception:
                log.debug("Loopback RPC client handler closed with exception", exc_info=True)
            finally:
                with suppress(Exception):
                    writer.close()
                    await writer.wait_closed()

        rpc_server = await asyncio.start_server(_handle_rpc_client, "127.0.0.1", 0, limit=1024 * 1024)
        sock = rpc_server.sockets[0]
        rpc_port = sock.getsockname()[1]
        rpc_url = f"http://127.0.0.1:{rpc_port}/rpc"

        worker_env: dict[str, str] = {}
        for k in (
            "PATH",
            "HOME",
            "USER",
            "LANG",
            "LC_ALL",
            "TZ",
            "VIRTUAL_ENV",
            "SSL_CERT_FILE",
            "REQUESTS_CA_BUNDLE",
            "TMPDIR",
            "TEMP",
            "TMP",
            "SYSTEMROOT",
        ):
            if k in os.environ:
                worker_env[k] = os.environ[k]
        existing_py = os.environ.get("PYTHONPATH", "")
        py_parts = [str(code_modules_dir), str(_REPO_ROOT)]
        if existing_py:
            py_parts.append(existing_py)
        worker_env["PYTHONPATH"] = os.pathsep.join(py_parts)
        worker_env["PYTHONUNBUFFERED"] = "1"
        worker_env["PH_RPC_URL"] = rpc_url
        worker_env["PH_RPC_TOKEN"] = rpc_token

        t0 = time.perf_counter()
        stdout_task: asyncio.Task[None] | None = None
        stderr_task: asyncio.Task[None] | None = None
        proc: asyncio.subprocess.Process | None = None

        async def _pump_stream(stream: asyncio.StreamReader | None, level: str) -> None:
            if stream is None:
                return
            while True:
                line = await stream.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip("\r\n")
                if not text:
                    continue
                redacted = redactor.redact_text(text[:4000])
                _append_log(
                    {
                        "timestamp": utc_now_iso(),
                        "level": level,
                        "message": redacted,
                        "fields": {"stream": "stderr" if level == "error" else "stdout"},
                    },
                    None,
                )

        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-u",
                str(_WORKER_SCRIPT),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=worker_env,
                start_new_session=(sys.platform != "win32"),
            )
            self._proc = proc
            stdout_task = asyncio.create_task(_pump_stream(proc.stdout, "info"))
            stderr_task = asyncio.create_task(_pump_stream(proc.stderr, "error"))

            if self._stop_requested:
                await terminate_process_group(proc)
            else:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=effective_timeout if effective_timeout > 0 else None)
                except asyncio.TimeoutError:
                    await terminate_process_group(proc)
                    completion_state["failed"] = True
                    completion_state["error"] = f"Code Flow 执行超时（超过 {effective_timeout:g} 秒），已强制终止工作进程。"

            await asyncio.gather(
                *(t for t in (stdout_task, stderr_task) if t is not None),
                return_exceptions=True,
            )

            duration_ms = (time.perf_counter() - t0) * 1000.0
            if self._stop_requested:
                status = "stopped"
                err_msg = None
            elif completion_state["completed"] and proc.returncode == 0:
                status = "completed"
                err_msg = None
            else:
                status = "failed"
                err_msg = completion_state.get("error") or f"工作进程异常退出（exit code={proc.returncode}）。"
                # Mark any still-running stage as failed
                for s in stages:
                    if s.get("status") == "running":
                        s["status"] = "failed"
                        s["finishedAt"] = utc_now_iso()
                        s["error"] = err_msg

            return CodeFlowRunResult(
                runId=effective_run_id,
                ruleId=effective_rule_id,
                status=status,
                durationMs=round(duration_ms, 1),
                error=redactor.redact_text(err_msg) if err_msg else None,
                traceback=completion_state.get("traceback"),
                result=redactor.redact_obj(completion_state.get("result")),
                stages=redactor.redact_obj(stages),
                datasets=redactor.redact_obj(datasets),
                logs=redactor.redact_obj(run_logs),
                dryRun=dry_run,
                httpStats=dict(completion_state.get("httpStats") or {}),
            )
        except asyncio.CancelledError:
            await terminate_process_group(proc)
            raise
        finally:
            self._proc = None
            if proc is not None and proc.returncode is None:
                await terminate_process_group(proc)
            for t in (stdout_task, stderr_task):
                if t is not None and not t.done():
                    t.cancel()
            rpc_server.close()
            with suppress(Exception):
                await rpc_server.wait_closed()
            # Clean up any dry-run temporary file sandboxes created by ctx.file.write_text
            sandbox_dirs = getattr(proxy_scope.state_store, "_dryrun_sandbox_dirs", None)
            if sandbox_dirs:
                for d in list(sandbox_dirs):
                    shutil.rmtree(d, ignore_errors=True)
            with suppress(Exception):
                await proxy_session.close()
