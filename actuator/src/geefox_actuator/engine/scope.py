"""Hierarchical lexical scope and coroutine-safe workflow $state store."""

from __future__ import annotations

import asyncio
import copy
import re
from typing import Any
from playwright.async_api import Locator

from geefox_actuator.models.ir import FieldSchema, StateSlotDef

_SIMPLE_TEMPLATE_RE = re.compile(r"\{\{\s*([^}]+?)\s*\}\}|\$\{\s*([^}]+?)\s*\}")
_IGNORED_SCALAR_STRINGS = frozenset({"true", "false", "null", "none"})


def _extract_dot_path(item: Any, path: str) -> Any:
    if not path:
        return item
    if isinstance(item, dict) and path in item:
        return item[path]
    cur = item
    for part in path.split("."):
        if cur is None:
            return None
        if isinstance(cur, dict):
            if part in cur:
                cur = cur[part]
            else:
                return None
        elif isinstance(cur, (list, tuple)) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if 0 <= idx < len(cur) else None
        else:
            return None
    return cur


def _eval_simple_item_key_expr(item: Any, expr: str) -> str:
    clean = str(expr or "").strip()
    if not clean:
        return ""
    if "{{" in clean or "${" in clean:
        unresolved = False

        def _replace(match: re.Match[str]) -> str:
            nonlocal unresolved
            token = (match.group(1) or match.group(2) or "").strip()
            if token in ("item", "$item"):
                val = item
            elif token.startswith("item."):
                val = _extract_dot_path(item, token[5:])
            elif token.startswith("$item."):
                val = _extract_dot_path(item, token[6:])
            else:
                unresolved = True
                return ""
            if val is None or isinstance(val, (dict, list)):
                unresolved = True
                return ""
            return str(val)

        rendered = _SIMPLE_TEMPLATE_RE.sub(_replace, clean).strip()
        if unresolved or "{{" in rendered or "${" in rendered:
            return ""
        return rendered
    if clean.startswith("$item."):
        clean = clean[6:]
    elif clean.startswith("item."):
        clean = clean[5:]
    val = _extract_dot_path(item, clean)
    if val is None or isinstance(val, (dict, list, bool)):
        return ""
    return str(val).strip()


def _collect_item_scalar_values(item: Any, *, max_depth: int = 3) -> set[str]:
    found: set[str] = set()

    def _walk(node: Any, depth: int) -> None:
        if node is None or depth > max_depth or isinstance(node, bool):
            return
        if isinstance(node, (str, int, float)):
            s = str(node).strip()
            if 2 <= len(s) <= 4096 and s.lower() not in _IGNORED_SCALAR_STRINGS:
                found.add(s)
            return
        if isinstance(node, dict):
            for val in node.values():
                _walk(val, depth + 1)
            return
        if isinstance(node, (list, tuple)):
            for elem in node[:50]:
                _walk(elem, depth + 1)

    _walk(item, 0)
    return found


def _to_public_cache_ref(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "profileId": entry["profileId"],
        "profileName": entry["profileName"],
        "driver": entry["driver"],
        "namespace": entry["namespace"],
        "key": entry["key"],
        "rawKey": entry["rawKey"],
        "nodeId": entry["nodeId"],
    }


class StateStore:
    """Coroutine-safe workflow state ($state) supporting set, append, and deduplicated upsert."""

    def __init__(self, schema: list[StateSlotDef] | None = None) -> None:
        self._lock = asyncio.Lock()
        self._data: dict[str, Any] = {"items": []}
        self._cache_writes: list[dict[str, Any]] = []
        self._emitted_ledger: list[tuple[str, Any, set[tuple[str, str]], int]] = []
        for slot in schema or []:
            if slot.initialValue is not None:
                self._data[slot.name] = copy.deepcopy(slot.initialValue)
            elif slot.type == "array":
                self._data[slot.name] = []
            elif slot.type == "object":
                self._data[slot.name] = {}
            elif slot.type == "number":
                self._data[slot.name] = 0
            elif slot.type == "boolean":
                self._data[slot.name] = False
            else:
                self._data[slot.name] = ""

    def record_cache_write(
        self,
        *,
        profile_id: str,
        profile_name: str,
        driver: str,
        namespace: str,
        key: str,
        raw_key: str,
        item_key_expr: str = "",
        node_id: str = "",
    ) -> None:
        clean_key = str(key or "").strip()
        clean_raw = str(raw_key or "").strip()
        if not clean_key or not clean_raw:
            return
        clean_profile_id = str(profile_id or "").strip()
        entry = {
            "profileId": clean_profile_id,
            "profileName": str(profile_name or "").strip(),
            "driver": str(driver or "").strip(),
            "namespace": str(namespace or "default").strip() or "default",
            "key": clean_key,
            "rawKey": clean_raw[:512],
            "rawKeyExact": clean_raw,
            "itemKeyExpr": str(item_key_expr or "").strip(),
            "nodeId": str(node_id or "").strip(),
        }
        for idx, existing in enumerate(self._cache_writes):
            if existing["profileId"] == clean_profile_id and existing["key"] == clean_key:
                self._cache_writes[idx] = entry
                return
        self._cache_writes.append(entry)

    def remove_cache_writes(self, *, profile_id: str, key: str, by_prefix: bool = False) -> None:
        clean_pid = str(profile_id or "").strip()
        clean_key = str(key or "").strip()
        if not clean_key:
            return
        if by_prefix:
            self._cache_writes = [
                e for e in self._cache_writes
                if not (e["profileId"] == clean_pid and e["key"].startswith(clean_key))
            ]
        else:
            self._cache_writes = [
                e for e in self._cache_writes
                if not (e["profileId"] == clean_pid and e["key"] == clean_key)
            ]

    @property
    def cache_writes(self) -> list[dict[str, Any]]:
        return list(self._cache_writes)

    def merge_cache_writes(self, entries: list[dict[str, Any]]) -> None:
        for entry in entries:
            self.record_cache_write(
                profile_id=entry.get("profileId", ""),
                profile_name=entry.get("profileName", ""),
                driver=entry.get("driver", ""),
                namespace=entry.get("namespace", "default"),
                key=entry.get("key", ""),
                raw_key=entry.get("rawKeyExact") or entry.get("rawKey", ""),
                item_key_expr=entry.get("itemKeyExpr", ""),
                node_id=entry.get("nodeId", ""),
            )

    def match_cache_refs_for_item(self, item: Any, *, start_index: int = 0) -> list[dict[str, Any]]:
        candidates = self._cache_writes[start_index:]
        if not candidates or item is None:
            return []
        scalar_values = _collect_item_scalar_values(item)
        item_scalar = (
            str(item).strip()
            if isinstance(item, (str, int, float)) and not isinstance(item, bool)
            else None
        )
        expr_cache: dict[str, str] = {}
        matched: list[dict[str, Any]] = []
        seen_pairs: set[tuple[str, str]] = set()
        for entry in candidates:
            raw_exact = entry["rawKeyExact"]
            ok = False
            expr = entry["itemKeyExpr"]
            if expr:
                resolved = expr_cache.get(expr)
                if resolved is None:
                    resolved = _eval_simple_item_key_expr(item, expr)
                    expr_cache[expr] = resolved
                if resolved and resolved == raw_exact:
                    ok = True
            if not ok and raw_exact in scalar_values:
                ok = True
            if not ok and item_scalar is not None and item_scalar == raw_exact:
                ok = True
            if not ok:
                continue
            pair = (entry["profileId"], entry["key"])
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            matched.append(_to_public_cache_ref(entry))
        return matched

    def record_emitted_records(
        self,
        record_ids: list[str],
        items: list[Any],
        attached_refs_per_item: list[list[dict[str, Any]]],
    ) -> None:
        cursor = len(self._cache_writes)
        for rec_id, item, refs in zip(record_ids, items, attached_refs_per_item):
            pairs = {
                (str(r.get("profileId") or ""), str(r.get("key") or ""))
                for r in refs
                if r.get("key")
            }
            self._emitted_ledger.append((rec_id, copy.deepcopy(item), pairs, cursor))

    def collect_post_emit_cache_refs(self) -> dict[str, list[dict[str, Any]]]:
        updates: dict[str, list[dict[str, Any]]] = {}
        total_writes = len(self._cache_writes)
        for rec_id, item, attached_pairs, cursor in self._emitted_ledger:
            if cursor >= total_writes:
                continue
            extra: list[dict[str, Any]] = []
            for ref in self.match_cache_refs_for_item(item, start_index=cursor):
                pair = (ref["profileId"], ref["key"])
                if pair not in attached_pairs:
                    attached_pairs.add(pair)
                    extra.append(ref)
            if extra:
                updates.setdefault(rec_id, []).extend(extra)
        return updates

    async def set_value(self, key: str, value: Any) -> Any:
        async with self._lock:
            self._data[key] = copy.deepcopy(value)
            return self._data[key]

    async def append_value(self, key: str, value: Any) -> int:
        async with self._lock:
            bucket = self._data.get(key)
            if not isinstance(bucket, list):
                bucket = []
                self._data[key] = bucket
            if isinstance(value, list):
                bucket.extend(copy.deepcopy(value))
            elif value is not None:
                bucket.append(copy.deepcopy(value))
            return len(bucket)

    async def upsert_value(self, key: str, value: Any, dedupe_key: str = "") -> int:
        async with self._lock:
            bucket = self._data.get(key)
            if not isinstance(bucket, list):
                bucket = []
                self._data[key] = bucket

            incoming = value if isinstance(value, list) else ([value] if value is not None else [])
            if not dedupe_key:
                bucket.extend(copy.deepcopy(incoming))
                return len(bucket)

            index_by_key: dict[Any, int] = {}
            for idx, existing in enumerate(bucket):
                if isinstance(existing, dict) and dedupe_key in existing and existing[dedupe_key] not in (None, ""):
                    index_by_key[existing[dedupe_key]] = idx

            for row in incoming:
                row_copy = copy.deepcopy(row)
                if isinstance(row_copy, dict) and dedupe_key in row_copy and row_copy[dedupe_key] not in (None, ""):
                    k = row_copy[dedupe_key]
                    if k in index_by_key:
                        bucket[index_by_key[k]] = {**bucket[index_by_key[k]], **row_copy}
                    else:
                        index_by_key[k] = len(bucket)
                        bucket.append(row_copy)
                else:
                    bucket.append(row_copy)
            return len(bucket)

    def snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(self._data)

    @property
    def raw(self) -> dict[str, Any]:
        return self._data


class ExecutionScope:
    """Lexical execution environment supporting nested loops, tab scopes, and catch blocks."""

    def __init__(
        self,
        inputs: dict[str, Any] | None = None,
        input_schema: list[FieldSchema] | None = None,
        state_store: StateStore | None = None,
        parent: ExecutionScope | None = None,
        local_bindings: dict[str, Any] | None = None,
        loop_element: Locator | None = None,
        dry_run: bool | None = None,
    ) -> None:
        self.parent = parent
        self.state_store = state_store or (parent.state_store if parent else StateStore())
        self._loop_element = loop_element if loop_element is not None else (parent.loop_element if parent else None)
        self.dry_run = bool(parent.dry_run) if (dry_run is None and parent is not None) else bool(dry_run)

        if parent is None:
            resolved_inputs: dict[str, Any] = {}
            for field in input_schema or []:
                if field.default is not None:
                    resolved_inputs[field.name] = copy.deepcopy(field.default)
            if inputs:
                resolved_inputs.update(copy.deepcopy(inputs))
            self._inputs = resolved_inputs
        else:
            self._inputs = parent._inputs

        self._locals: dict[str, Any] = dict(local_bindings or {})

    @property
    def loop_element(self) -> Locator | None:
        return self._loop_element

    @property
    def is_dry_run(self) -> bool:
        if self.dry_run:
            return True
        cur: ExecutionScope | None = self
        while cur is not None:
            if cur.dry_run or cur._locals.get("$dryRun"):
                return True
            cur = cur.parent
        return False

    def fork(
        self,
        bindings: dict[str, Any] | None = None,
        loop_element: Locator | None = None,
    ) -> ExecutionScope:
        return ExecutionScope(
            state_store=self.state_store,
            parent=self,
            local_bindings=bindings,
            loop_element=loop_element,
            dry_run=self.dry_run,
        )

    def set_output(self, slug: str, node_id: str, value: Any) -> None:
        self._locals[slug] = value
        self._locals[node_id] = value

    def copy_for_replay(self) -> ExecutionScope:
        bindings = copy.deepcopy(self.to_eval_dict())
        inputs = bindings.pop("$input")
        state_store = StateStore()
        state_store.raw.clear()
        state_store.raw.update(bindings.pop("$state"))
        bindings.pop("input")
        bindings.pop("state")
        return ExecutionScope(
            inputs=inputs,
            state_store=state_store,
            local_bindings=bindings,
            loop_element=self.loop_element,
            dry_run=self.is_dry_run,
        )

    def to_eval_dict(self) -> dict[str, Any]:
        merged: dict[str, Any] = {}
        chain: list[ExecutionScope] = []
        cur: ExecutionScope | None = self
        while cur is not None:
            chain.append(cur)
            cur = cur.parent
        for frame in reversed(chain):
            merged.update(frame._locals)
        merged["$input"] = self._inputs
        merged["input"] = self._inputs
        merged["$state"] = self.state_store.raw
        merged["state"] = self.state_store.raw
        return merged
