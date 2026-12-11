"""Executors for Category 6: Data Transform, Text/Batch Tools, High-Freedom Script, and Standard Output."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac as hmac_lib
import inspect
import json
import mimetypes
from pathlib import Path
import re
from typing import Any
from urllib.parse import quote, unquote
import uuid

import httpx
import jmespath

from geefox_actuator.browser.session import ArtifactStore, BrowserSession
from geefox_actuator.engine.nodes.control_nodes import _to_float_or_none
from geefox_actuator.engine.output_sinks import OutputEmitContext, dispatch_output_targets
from geefox_actuator.engine.resolver import lookup_path, resolve_kv_pairs, resolve_value
from geefox_actuator.engine.scope import ExecutionScope
from geefox_actuator.models.ir import GFlowNode


def _unwrap_items_if_envelope(val: Any) -> Any:
    """Unwrap `{items: [...], count: N}` produced by `extract.structured` when passed directly to list sinks."""
    if isinstance(val, dict) and isinstance(val.get("items"), list) and set(val.keys()) <= {"items", "count"}:
        return val["items"]
    return val


def _load_artifact_or_file(ref: str, artifacts: ArtifactStore) -> tuple[str, bytes, str]:
    raw_ref = str(ref or "").strip()
    if not raw_ref:
        raise ValueError("缺少产物 ID 或文件路径。")
    for rec in artifacts.records:
        if rec.get("artifactId") == raw_ref:
            p = Path(rec["path"])
            if p.exists():
                return rec.get("filename") or p.name, p.read_bytes(), rec.get("mimeType") or "application/octet-stream"
    candidate = artifacts.root_dir / Path(raw_ref).name
    if candidate.is_file():
        mime = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        return candidate.name, candidate.read_bytes(), mime
    direct = Path(raw_ref)
    if direct.is_file():
        mime = mimetypes.guess_type(direct.name)[0] or "application/octet-stream"
        return direct.name, direct.read_bytes(), mime
    raise ValueError(f"找不到指定的产物或文件：{raw_ref}")


def _parse_regex_flags(flag_str: str) -> int:
    flags = 0
    for ch in flag_str.lower():
        if ch == "i":
            flags |= re.IGNORECASE
        elif ch == "m":
            flags |= re.MULTILINE
        elif ch == "s":
            flags |= re.DOTALL
    return flags


def _parse_datetime(raw: Any) -> datetime:
    if raw is None or str(raw).strip() in ("", "now"):
        return datetime.now(timezone.utc).astimezone()
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        ts = float(raw) / 1000.0 if abs(float(raw)) > 1e11 else float(raw)
        return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone()
    s = str(raw).strip()
    try:
        num = float(s)
        ts = num / 1000.0 if abs(num) > 1e11 else num
        return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone()
    except ValueError:
        pass
    iso_s = s[:-1] + "+00:00" if s.endswith("Z") else s
    try:
        dt = datetime.fromisoformat(iso_s)
        return dt if dt.tzinfo else dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    raise ValueError(f"无法识别时间格式：{s}")


async def exec_data_text_parse(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
) -> dict[str, Any]:
    cfg = node.config
    op = str(resolve_value(cfg.get("operation", "regexExtract"), scope) or "regexExtract")
    raw_input = resolve_value(cfg.get("input"), scope)
    text_in = "" if raw_input is None else (
        json.dumps(raw_input, ensure_ascii=False)
        if isinstance(raw_input, (dict, list)) and op not in ("join", "jsonStringify")
        else str(raw_input)
    )

    if op == "uuid":
        val = str(uuid.uuid4())
        return {"value": val, "matches": [val], "groups": {}}

    if op == "artifactToBase64":
        aid = str(resolve_value(cfg.get("artifactId", ""), scope) or "").strip()
        filename, data, mime = _load_artifact_or_file(aid, session.artifacts)
        b64 = base64.b64encode(data).decode("ascii")
        return {
            "value": b64,
            "matches": [b64],
            "groups": {"filename": filename, "mimeType": mime, "sizeBytes": len(data)},
        }

    if op in ("regexExtract", "regexExtractAll", "regexReplace"):
        pattern = str(resolve_value(cfg.get("pattern", ""), scope) or "")
        if not pattern:
            raise ValueError("正则表达式不能为空。")
        flags = _parse_regex_flags(str(resolve_value(cfg.get("flags", ""), scope) or ""))
        compiled = re.compile(pattern, flags)
        if op == "regexReplace":
            repl = str(resolve_value(cfg.get("replacement", ""), scope) or "")
            replaced = compiled.sub(repl, text_in)
            return {"value": replaced, "matches": [replaced], "groups": {}}
        group_idx = int(resolve_value(cfg.get("groupIndex", 0), scope) or 0)
        if op == "regexExtract":
            m = compiled.search(text_in)
            if not m:
                return {"value": None, "matches": [], "groups": {}}
            val = m.group(group_idx) if group_idx <= compiled.groups else m.group(0)
            return {"value": val, "matches": [val] if val is not None else [], "groups": dict(m.groupdict())}
        all_matches: list[str] = []
        last_groups: dict[str, Any] = {}
        for m in compiled.finditer(text_in):
            val = m.group(group_idx) if group_idx <= compiled.groups else m.group(0)
            if val is not None:
                all_matches.append(val)
            if m.groupdict():
                last_groups = dict(m.groupdict())
        return {"value": all_matches, "matches": all_matches, "groups": last_groups}

    if op == "split":
        sep = str(resolve_value(cfg.get("separator", ","), scope) or "")
        parts = text_in.split(sep) if sep else list(text_in)
        return {"value": parts, "matches": parts, "groups": {}}

    if op == "join":
        sep = str(resolve_value(cfg.get("separator", ","), scope) or "")
        seq = raw_input if isinstance(raw_input, (list, tuple)) else ([raw_input] if raw_input is not None else [])
        joined = sep.join(str(x) for x in seq)
        return {"value": joined, "matches": [joined], "groups": {}}

    if op == "base64Encode":
        b64 = base64.b64encode(text_in.encode("utf-8")).decode("ascii")
        return {"value": b64, "matches": [b64], "groups": {}}

    if op == "base64Decode":
        raw_bytes = base64.b64decode(text_in.strip())
        decoded = raw_bytes.decode("utf-8", errors="replace")
        return {"value": decoded, "matches": [decoded], "groups": {}}

    if op == "urlEncode":
        encoded = quote(text_in, safe="")
        return {"value": encoded, "matches": [encoded], "groups": {}}

    if op == "urlDecode":
        decoded = unquote(text_in)
        return {"value": decoded, "matches": [decoded], "groups": {}}

    if op == "jsonParse":
        parsed = json.loads(text_in) if not isinstance(raw_input, (dict, list)) else raw_input
        return {"value": parsed, "matches": [], "groups": parsed if isinstance(parsed, dict) else {}}

    if op == "jsonStringify":
        dumped = json.dumps(raw_input, ensure_ascii=False)
        return {"value": dumped, "matches": [dumped], "groups": {}}

    if op in ("hash", "hmac"):
        alg = str(resolve_value(cfg.get("algorithm", "sha256"), scope) or "sha256").lower()
        if alg not in ("md5", "sha1", "sha256", "sha512"):
            raise ValueError(f"不支持的哈希算法：{alg}")
        if op == "hash":
            digest = hashlib.new(alg, text_in.encode("utf-8")).hexdigest()
        else:
            secret_key = str(resolve_value(cfg.get("secretKey", ""), scope) or "")
            digest = hmac_lib.new(secret_key.encode("utf-8"), text_in.encode("utf-8"), alg).hexdigest()
        return {"value": digest, "matches": [digest], "groups": {"algorithm": alg}}

    if op == "formatDate":
        fmt = str(resolve_value(cfg.get("dateFormat", "%Y-%m-%d %H:%M:%S"), scope) or "%Y-%m-%d %H:%M:%S")
        formatted = _parse_datetime(raw_input).strftime(fmt)
        return {"value": formatted, "matches": [formatted], "groups": {}}

    raise ValueError(f"不支持的文本处理操作：{op}")


def _extract_item_field(item: Any, field_path: str) -> Any:
    if not field_path:
        return item
    if isinstance(item, dict):
        if field_path in item:
            return item[field_path]
        return lookup_path(item, field_path)
    return getattr(item, field_path, None) if not field_path.startswith("_") else None


async def exec_data_batch(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
) -> dict[str, Any]:
    cfg = node.config
    op = str(resolve_value(cfg.get("operation", "dedupe"), scope) or "dedupe")
    raw_items = _unwrap_items_if_envelope(resolve_value(cfg.get("items"), scope))
    items_list = list(raw_items) if isinstance(raw_items, (list, tuple)) else ([] if raw_items is None else [raw_items])

    if op == "dedupe":
        field = str(resolve_value(cfg.get("field", ""), scope) or "").strip()
        seen: set[str] = set()
        out: list[Any] = []
        for item in items_list:
            key_val = _extract_item_field(item, field) if field else item
            token = key_val if isinstance(key_val, str) else json.dumps(key_val, sort_keys=True, ensure_ascii=False, default=str)
            if token not in seen:
                seen.add(token)
                out.append(item)
        return {"items": out, "count": len(out), "chunks": [], "groups": {}}

    if op == "filter":
        field = str(resolve_value(cfg.get("field", ""), scope) or "").strip()
        operator_name = str(resolve_value(cfg.get("operator", "notEmpty"), scope) or "notEmpty")
        right = resolve_value(cfg.get("compareValue"), scope)
        out = []
        for item in items_list:
            left = _extract_item_field(item, field) if field else item
            matched = False
            if operator_name == "notEmpty":
                matched = left not in (None, "", [], {})
            elif operator_name == "isEmpty":
                matched = left in (None, "", [], {})
            elif operator_name == "eq":
                lf, rf = _to_float_or_none(left), _to_float_or_none(right)
                matched = (lf == rf) if (lf is not None and rf is not None) else (str(left) == str(right) if left is not None and right is not None else left == right)
            elif operator_name == "neq":
                lf, rf = _to_float_or_none(left), _to_float_or_none(right)
                matched = (lf != rf) if (lf is not None and rf is not None) else (left != right)
            elif operator_name == "contains":
                if isinstance(left, (list, tuple, set, dict)):
                    matched = right in left
                else:
                    matched = str(right or "") in str(left or "")
            elif operator_name == "matches":
                matched = bool(re.search(str(right or ""), str(left or "")))
            elif operator_name in ("gt", "gte", "lt", "lte"):
                lf, rf = _to_float_or_none(left), _to_float_or_none(right)
                if lf is not None and rf is not None:
                    matched = {"gt": lf > rf, "gte": lf >= rf, "lt": lf < rf, "lte": lf <= rf}[operator_name]
            if matched:
                out.append(item)
        return {"items": out, "count": len(out), "chunks": [], "groups": {}}

    if op == "sort":
        field = str(resolve_value(cfg.get("field", ""), scope) or "").strip()
        desc = str(resolve_value(cfg.get("order", "asc"), scope) or "asc").lower() == "desc"

        def _sort_key(item: Any) -> tuple[int, float, str]:
            val = _extract_item_field(item, field) if field else item
            if val is None:
                return (1, 0.0, "")
            num = _to_float_or_none(val)
            if num is not None:
                return (0, num, "")
            return (0, 0.0, str(val))

        sorted_items = sorted(items_list, key=_sort_key, reverse=desc)
        return {"items": sorted_items, "count": len(sorted_items), "chunks": [], "groups": {}}

    if op == "groupBy":
        field = str(resolve_value(cfg.get("field", ""), scope) or "").strip()
        groups: dict[str, list[Any]] = {}
        for item in items_list:
            key = str(_extract_item_field(item, field) or "")
            groups.setdefault(key, []).append(item)
        summary = [{"key": k, "count": len(v), "items": v} for k, v in groups.items()]
        return {"items": summary, "count": len(summary), "chunks": [], "groups": groups}

    if op == "chunk":
        size = max(1, int(resolve_value(cfg.get("chunkSize", 10), scope) or 10))
        chunks = [items_list[i:i + size] for i in range(0, len(items_list), size)]
        return {"items": chunks, "count": len(chunks), "chunks": chunks, "groups": {}}

    if op == "renameFields":
        mapping = resolve_kv_pairs(cfg.get("fieldMap", []), scope)
        out = []
        for item in items_list:
            if not isinstance(item, dict):
                out.append(item)
                continue
            projected = {new_k: _extract_item_field(item, str(old_k)) for new_k, old_k in mapping.items()} if mapping else dict(item)
            out.append(projected)
        return {"items": out, "count": len(out), "chunks": [], "groups": {}}

    if op == "join":
        right_raw = _unwrap_items_if_envelope(resolve_value(cfg.get("rightItems"), scope))
        right_list = list(right_raw) if isinstance(right_raw, (list, tuple)) else ([] if right_raw is None else [right_raw])
        left_key = str(resolve_value(cfg.get("leftKey", "id"), scope) or "id").strip()
        right_key = str(resolve_value(cfg.get("rightKey", "id"), scope) or "id").strip()
        join_type = str(resolve_value(cfg.get("joinType", "left"), scope) or "left")

        right_index: dict[str, dict[str, Any]] = {}
        for row in right_list:
            if isinstance(row, dict):
                k = str(_extract_item_field(row, right_key) or "")
                if k and k not in right_index:
                    right_index[k] = row

        joined: list[Any] = []
        for row in items_list:
            if not isinstance(row, dict):
                if join_type == "left":
                    joined.append(row)
                continue
            k = str(_extract_item_field(row, left_key) or "")
            match = right_index.get(k)
            if match is None:
                if join_type == "left":
                    joined.append(dict(row))
                continue
            merged = dict(match)
            merged.update(row)
            joined.append(merged)
        return {"items": joined, "count": len(joined), "chunks": [], "groups": {}}

    raise ValueError(f"不支持的集合操作：{op}")


async def exec_data_transform(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
) -> dict[str, Any]:
    cfg = node.config
    op = str(resolve_value(cfg.get("operation", "upsertState"), scope) or "upsertState")
    state_key = str(resolve_value(cfg.get("stateKey", "items"), scope) or "items").strip()
    dedupe_key = str(resolve_value(cfg.get("dedupeKey", ""), scope) or "").strip()

    if op == "composeObject":
        composed = resolve_kv_pairs(cfg.get("fields", []), scope)
        return {"value": composed, "totalInState": len(scope.state_store.raw.get(state_key, [])) if isinstance(scope.state_store.raw.get(state_key), list) else 0}

    raw_in = resolve_value(cfg.get("inputValue"), scope)
    unwrapped = _unwrap_items_if_envelope(raw_in)

    if op == "jmespath":
        expr = str(resolve_value(cfg.get("expression", ""), scope) or "").strip()
        projected = jmespath.search(expr, unwrapped) if expr and unwrapped is not None else unwrapped
        return {"value": projected, "totalInState": 0}

    if op == "setState":
        saved = await scope.state_store.set_value(state_key, unwrapped)
        total = len(saved) if isinstance(saved, list) else 1
        return {"value": saved, "totalInState": total}

    if op == "appendState":
        total = await scope.state_store.append_value(state_key, unwrapped)
        return {"value": unwrapped, "totalInState": total}

    # Default: upsertState
    total = await scope.state_store.upsert_value(state_key, unwrapped, dedupe_key=dedupe_key)
    return {"value": unwrapped, "totalInState": total}


@dataclass
class StepScriptContext:
    """Rich context injected into `code.script` (`playwrightPython` & `purePython` modes)."""

    page: Any
    context: Any
    args: dict[str, Any]
    vars: dict[str, Any]
    state: Any
    session: BrowserSession
    artifacts: Any = None
    http: Any = httpx
    dry_run: bool = False


async def _invoke_python_entrypoint(script_globals: dict[str, Any], ctx: StepScriptContext, page: Any = None) -> Any:
    if "run" in script_globals and callable(script_globals["run"]):
        res = script_globals["run"](ctx)
        return await res if inspect.isawaitable(res) else res
    if page is not None and "execute" in script_globals and callable(script_globals["execute"]):
        res = script_globals["execute"](page)
        return await res if inspect.isawaitable(res) else res
    raise ValueError("Python 脚本节点必须定义 `async def run(ctx):` 或 `def run(ctx):`。")


async def exec_code_script(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
) -> Any:
    cfg = node.config
    runtime = str(resolve_value(cfg.get("runtime", "browserJs"), scope) or "browserJs")
    code = str(cfg.get("code") or "").strip()
    bound_args = resolve_kv_pairs(cfg.get("args", []), scope)

    if not code:
        return None

    if runtime == "purePython":
        from geefox_actuator.engine.python_subprocess import exec_pure_python_subprocess  # noqa: PLC0415

        code_modules_dir: Path | None = None
        if getattr(session, "artifacts", None) is not None and getattr(session.artifacts, "root_dir", None):
            candidate = Path(session.artifacts.root_dir).resolve().parent / "code_modules"
            if candidate.is_dir():
                latest_rev_file = candidate / "latest_rev"
                resolved_rev: Path | None = None
                if latest_rev_file.is_file():
                    rev_name = latest_rev_file.read_text(encoding="utf-8").strip()
                    if rev_name and (candidate / rev_name).is_dir():
                        resolved_rev = candidate / rev_name
                code_modules_dir = resolved_rev or candidate
        result, state_after, _logs = await exec_pure_python_subprocess(
            code=code,
            args=bound_args,
            vars_dict=scope.to_eval_dict(),
            state_raw=dict(scope.state_store.raw),
            dry_run=scope.is_dry_run,
            code_modules_dir=code_modules_dir,
        )
        if isinstance(state_after, dict) and state_after != scope.state_store.raw:
            scope.state_store.raw.update(state_after)
        return result

    page = await session.ensure_started()
    if runtime == "browserJs":
        # Support arrow/function expressions `async ({ args }) => ...` as well as plain body `return ...;`
        stripped = code.lstrip()
        if stripped.startswith(("async ", "(", "function")):
            wrapper = f"""async (__payload) => {{
                const fn = ({code});
                return await fn(__payload);
            }}"""
            return await page.evaluate(wrapper, {"args": bound_args, **bound_args})

        wrapper = f"""async (__payload) => {{
            const args = __payload.args;
            {code}
        }}"""
        return await page.evaluate(wrapper, {"args": bound_args})

    # playwrightPython mode
    script_globals = {"__builtins__": __builtins__}
    exec(code, script_globals)  # noqa: S102 - intentional user/author script node in local actuator
    ctx = StepScriptContext(
        page=page,
        context=page.context,
        args=bound_args,
        vars=scope.to_eval_dict(),
        state=scope.state_store,
        session=session,
        artifacts=session.artifacts,
        http=httpx,
        dry_run=scope.is_dry_run,
    )
    return await _invoke_python_entrypoint(script_globals, ctx, page=page)


async def exec_output_emit(
    node: GFlowNode,
    session: BrowserSession,
    scope: ExecutionScope,
    datasets: dict[str, list[Any]],
    preview_limit: int | None = None,
    allow_output_delivery: bool = True,
    emit_context: OutputEmitContext | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    cfg = node.config
    raw_src = resolve_value(cfg.get("source"), scope)
    unwrapped = _unwrap_items_if_envelope(raw_src)
    dataset_name = str(resolve_value(cfg.get("datasetName", "default"), scope) or "default").strip() or "default"
    export_fmt = str(resolve_value(cfg.get("exportFormat", "none"), scope) or "none").strip()
    export_path = str(resolve_value(cfg.get("exportPath", ""), scope) or "").strip()
    webhook_url = str(resolve_value(cfg.get("webhookUrl", ""), scope) or "").strip()
    bucket = datasets.setdefault(dataset_name, [])
    start = len(bucket)
    if isinstance(unwrapped, list):
        records = list(unwrapped)
    elif unwrapped is not None:
        records = [unwrapped]
    else:
        records = []

    dedup_key = str(resolve_value(cfg.get("dedupeKey") or cfg.get("dedupKey") or "", scope) or "").strip()
    if dedup_key and records:
        seen_keys: set[str] = set()
        for existing_row in bucket:
            existing_val = _extract_item_field(existing_row, dedup_key)
            if existing_val is not None and str(existing_val).strip():
                seen_keys.add(str(existing_val).strip())
        deduped_records: list[Any] = []
        for rec in records:
            kval = _extract_item_field(rec, dedup_key)
            if kval is not None and str(kval).strip():
                ks = str(kval).strip()
                if ks in seen_keys:
                    continue
                seen_keys.add(ks)
            deduped_records.append(rec)
        records = deduped_records

    if preview_limit is not None:
        records = records[:max(0, preview_limit - start)]
    bucket.extend(records)

    if preview_limit is not None or not allow_output_delivery:
        return {
            "datasetName": dataset_name,
            "emittedCount": len(records),
            "datasetStart": start,
            "exportFile": "",
            "deliveries": [],
            "persistedCount": 0,
            "insertedCount": 0,
            "dedupedCount": 0,
            "deliverySkipped": True,
            "deliverySkipReason": "sample_or_step_preview",
        }

    cache_refs_per_item = [scope.state_store.match_cache_refs_for_item(rec) for rec in records]
    dispatched = await dispatch_output_targets(
        node_id=node.id,
        node_cfg=cfg,
        resolve_val=lambda v: resolve_value(v, scope),
        session=session,
        context=emit_context,
        run_id=(emit_context.run_id if emit_context and emit_context.run_id else None) or run_id or "",
        dataset_name=dataset_name,
        records=records,
        bucket=bucket,
        export_fmt=export_fmt,
        export_path=export_path,
        webhook_url=webhook_url,
        cache_refs_per_item=cache_refs_per_item,
        dedupe_key=dedup_key,
    )
    persisted_ids = dispatched.get("persistedIds") or []
    if persisted_ids:
        scope.state_store.record_emitted_records(persisted_ids, records, cache_refs_per_item)

    return {
        "datasetName": dataset_name,
        "emittedCount": len(records),
        "datasetStart": start,
        "exportFile": dispatched["exportFile"],
        "deliveries": dispatched["deliveries"],
        "persistedCount": dispatched["persistedCount"],
        "insertedCount": dispatched.get("insertedCount", 0),
        "dedupedCount": dispatched.get("dedupedCount", 0),
        "deliverySkipped": False,
    }
