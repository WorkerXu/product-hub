"""High-level Product Attribute Center service orchestrating the 4-step pipeline,
dataset batch jobs, and non-blocking Data Center auto-trigger hooks.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Callable

import httpx

from geefox_actuator.models.events import utc_now_iso
from product_intel.extractor import compute_content_hash
from product_intel.model_client import ModelClient
from product_intel.store import ProductIntelStore
from product_intel.tree_runner import run_tree_extraction
from product_intel.v3_engine import run_batch_v3

logger = logging.getLogger("product_intel")


def _extract_images_from_value(val: Any) -> list[str]:
    out: list[str] = []
    if isinstance(val, str):
        s = val.strip()
        if s:
            if s.startswith("[") and s.endswith("]"):
                try:
                    parsed = json.loads(s)
                    return _extract_images_from_value(parsed)
                except Exception:
                    pass
            # Support comma/newline separated URLs
            if "\n" in s:
                for line in s.splitlines():
                    if line.strip():
                        out.append(line.strip())
            else:
                out.append(s)
    elif isinstance(val, list):
        for item in val:
            out.extend(_extract_images_from_value(item))
    elif isinstance(val, dict):
        for k in ("url", "src", "image", "imageUrl", "path"):
            if isinstance(val.get(k), str) and val[k].strip():
                out.append(val[k].strip())
    return out


def extract_text_and_images_from_record(
    payload: Any,
    *,
    text_fields: list[str] | None = None,
    image_fields: list[str] | None = None,
) -> tuple[str, list[str]]:
    """Convert a Data Center record payload or generic item dict into (text, images)."""
    if not isinstance(payload, dict):
        return str(payload or ""), []

    images: list[str] = []
    seen_imgs: set[str] = set()
    img_keys = [k.strip() for k in (image_fields or []) if str(k).strip()]
    if not img_keys:
        # Auto-detect common image field names only when caller didn't specify explicit imageFields
        img_keys = [
            k
            for k in payload.keys()
            if str(k).lower() in ("images", "image", "image_url", "image_urls", "imageurl", "img", "imgs", "pics", "photos")
        ]
    for key in img_keys:
        if key in payload:
            for ref in _extract_images_from_value(payload.get(key)):
                if ref not in seen_imgs:
                    seen_imgs.add(ref)
                    images.append(ref)

    txt_keys = [k.strip() for k in (text_fields or []) if str(k).strip()]
    lines: list[str] = []
    if txt_keys:
        for key in txt_keys:
            if key in payload and payload[key] is not None and str(payload[key]).strip() != "":
                val = payload[key]
                formatted = json.dumps(val, ensure_ascii=False) if isinstance(val, (dict, list)) else str(val)
                lines.append(f"{key}: {formatted}")
    else:
        img_key_set = set(img_keys)
        for key, val in payload.items():
            if key in img_key_set or val is None:
                continue
            sval = json.dumps(val, ensure_ascii=False) if isinstance(val, (dict, list)) else str(val)
            if sval.strip():
                lines.append(f"{key}: {sval}")

    return "\n".join(lines), images


class ProductIntelService:
    """Facade combining ProductIntelStore, ModelClient, 4-step pipeline, and async job execution."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        desktop_store: Any = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.store = ProductIntelStore(data_dir)
        self.desktop_store = desktop_store
        self._transport = transport
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._profile_locks: dict[str, asyncio.Lock] = {}

    def _get_profile_lock(self, profile_id: str) -> asyncio.Lock:
        lock = self._profile_locks.get(profile_id)
        if lock is None:
            lock = asyncio.Lock()
            self._profile_locks[profile_id] = lock
        return lock

    def bind_event_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        self._loop = loop

    def set_change_callback(self, cb: Callable[[str, str, str | None, dict[str, Any] | None], Any] | None) -> None:
        self.store.set_change_callback(cb)

    def _build_model_client(self) -> ModelClient:
        settings = self.store.get_settings(include_secrets=True)
        return ModelClient(settings=settings, transport=self._transport)

    async def test_model_settings(
        self,
        target: str = "default",
        override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        client = self._build_model_client()
        return await client.test_connection(target=target, override=override)  # type: ignore[arg-type]

    def _refresh_group_redirects(self, groups: dict[str, Any]) -> dict[str, Any]:
        """Ensure any cached group references transparently follow merged_into_group_id chains."""
        refreshed: dict[str, Any] = {}
        for attr_code, entry in (groups or {}).items():
            if isinstance(entry, dict) and entry.get("groupId"):
                resolved = self.store.resolve_group_redirect(entry["groupId"])
                if resolved is not None:
                    refreshed[attr_code] = {
                        "groupId": resolved["id"],
                        "groupCode": resolved["groupCode"],
                        "canonicalName": resolved["canonicalName"],
                        "scopeKey": resolved["scopeKey"],
                        "status": resolved["status"],
                    }
                else:
                    refreshed[attr_code] = entry
            elif isinstance(entry, list):
                next_list = []
                for sub in entry:
                    if isinstance(sub, dict) and sub.get("groupId"):
                        resolved = self.store.resolve_group_redirect(sub["groupId"])
                        if resolved is not None:
                            next_list.append(
                                {
                                    "groupId": resolved["id"],
                                    "groupCode": resolved["groupCode"],
                                    "canonicalName": resolved["canonicalName"],
                                    "scopeKey": resolved["scopeKey"],
                                    "status": resolved["status"],
                                }
                            )
                            continue
                    next_list.append(sub)
                refreshed[attr_code] = next_list
            else:
                refreshed[attr_code] = entry
        return refreshed

    def _refresh_node_path_redirects(self, matched_node_path: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Refresh canonical names & group IDs in a cached matchedNodePath across merges/promotions."""
        out: list[dict[str, Any]] = []
        for hop in matched_node_path or []:
            if not isinstance(hop, dict):
                continue
            copy_hop = dict(hop)
            rgid = copy_hop.get("routeGroupId")
            if rgid:
                resolved = self.store.resolve_group_redirect(str(rgid))
                if resolved is not None:
                    copy_hop["routeGroupId"] = resolved["id"]
                    copy_hop["routeCanonicalName"] = resolved["canonicalName"]
            out.append(copy_hop)
        return out

    async def process_single(
        self,
        *,
        profile_id: str,
        text: str = "",
        item: dict[str, Any] | None = None,
        images: list[str] | None = None,
        persist_result: bool = True,
        bypass_cache: bool = False,
        source_dataset: str | None = None,
        source_record_id: str | None = None,
        engine: str = "auto",
    ) -> dict[str, Any]:
        """Execute recursive tree extraction pipeline on one product item (v2 or v3)."""
        profile = self.store.get_profile(profile_id)
        settings = self.store.get_settings(include_secrets=True)
        resolved_engine = (
            engine
            if engine in ("v2", "v3")
            else str(settings.get("engineMode") or "v2")
        )

        final_text = str(text or "").strip()
        final_images = [str(r).strip() for r in (images or []) if str(r or "").strip()]
        raw_item = item if isinstance(item, dict) else None
        if raw_item is not None:
            item_text, item_images = extract_text_and_images_from_record(raw_item)
            if not final_text:
                final_text = item_text
            if not final_images:
                final_images = item_images

        content_hash = compute_content_hash(
            profile_id=profile["id"],
            profile_version=profile["version"],
            text=final_text,
            images=final_images,
            item=raw_item,
        )

        # Content-hash cache lookup
        if not bypass_cache:
            cached = self.store.find_cached_item(profile["id"], profile["version"], content_hash)
            if cached is not None:
                refreshed_groups = self._refresh_group_redirects(cached["groups"])
                refreshed_path = self._refresh_node_path_redirects(cached.get("matchedNodePath") or [])
                return {
                    "itemId": cached["id"],
                    "profileId": profile["id"],
                    "profileVersion": profile["version"],
                    "cacheHit": True,
                    "contentHash": content_hash,
                    "matchedNodePath": refreshed_path,
                    "attributes": cached["attributes"],
                    "groups": refreshed_groups,
                    "discoveredAttributes": cached["discoveredAttributes"],
                    "trace": {
                        **(cached.get("trace") or {}),
                        "matchedNodePath": refreshed_path,
                        "cacheHit": True,
                    },
                }

        model_client = self._build_model_client()
        try:
            if resolved_engine == "v3":
                batch_res = await run_batch_v3(
                    store=self.store,
                    model_client=model_client,
                    profile=profile,
                    records=[{
                        "recordId": source_record_id,
                        "sourceDataset": source_dataset,
                        "text": final_text,
                        "item": raw_item,
                        "images": final_images,
                    }],
                    concurrency=4,
                    persist_result=persist_result,
                    profile_lock=self._get_profile_lock(profile["id"]),
                )
                first = batch_res["results"][0]
                return {
                    "itemId": first.get("itemId"),
                    "profileId": profile["id"],
                    "profileVersion": profile["version"],
                    "status": first.get("status", "completed"),
                    "error": first.get("error"),
                    "cacheHit": False,
                    "contentHash": content_hash,
                    "matchedNodePath": first["matchedNodePath"],
                    "attributes": first["attributes"],
                    "groups": first["groups"],
                    "discoveredAttributes": [],
                    "trace": {
                        **first["trace"],
                        "cacheHit": False,
                        "contentHash": content_hash,
                    },
                }

            tree_result = await run_tree_extraction(
                store=self.store,
                model_client=model_client,
                profile=profile,
                text=final_text,
                images=final_images,
                raw_item=raw_item,
            )
        finally:
            await model_client.aclose()
        attributes_map = tree_result["attributes"]
        groups_map = tree_result["groups"]
        discovered = tree_result["discoveredAttributes"]
        matched_node_path = tree_result["matchedNodePath"]
        full_trace = {
            **tree_result["trace"],
            "cacheHit": False,
            "contentHash": content_hash,
        }

        # Persist item & aggregate discoveries
        item_id: str | None = None
        if persist_result:
            saved_item = self.store.save_item(
                profile_id=profile["id"],
                profile_version=profile["version"],
                input_text=final_text,
                input_images=final_images,
                attributes=attributes_map,
                groups=groups_map,
                discovered_attributes=discovered,
                matched_node_path=matched_node_path,
                trace=full_trace,
                content_hash=content_hash,
                image_triggered=bool((full_trace.get("step2Image") or {}).get("triggered")),
                source_dataset=source_dataset,
                source_record_id=source_record_id,
                status="completed",
            )
            item_id = saved_item["id"]
            if discovered:
                self.store.record_discoveries(profile["id"], discovered)

        return {
            "itemId": item_id,
            "profileId": profile["id"],
            "profileVersion": profile["version"],
            "cacheHit": False,
            "contentHash": content_hash,
            "matchedNodePath": matched_node_path,
            "attributes": attributes_map,
            "groups": groups_map,
            "discoveredAttributes": discovered,
            "trace": full_trace,
        }

    async def process_batch_v3(
        self,
        *,
        profile_id: str,
        items: list[dict[str, Any]],
        concurrency: int = 16,
        persist_result: bool = True,
        use_secondary: bool = True,
    ) -> dict[str, Any]:
        """Run high-throughput concurrent Two-Phase v3 extraction + order-invariant canonicalization."""
        profile = self.store.get_profile(profile_id)
        normalized_records: list[dict[str, Any]] = []
        for idx, entry in enumerate(items):
            raw_item = entry.get("item") if isinstance(entry.get("item"), dict) else None
            txt = str(entry.get("text") or "").strip()
            imgs = [str(u).strip() for u in (entry.get("images") or []) if str(u or "").strip()]
            if raw_item is not None:
                item_text, item_images = extract_text_and_images_from_record(raw_item)
                if not txt:
                    txt = item_text
                if not imgs:
                    imgs = item_images
            normalized_records.append({
                "recordId": entry.get("recordId") or entry.get("sourceRecordId"),
                "sourceDataset": entry.get("sourceDataset"),
                "text": txt,
                "item": raw_item,
                "images": imgs,
            })

        model_client = self._build_model_client()
        try:
            return await run_batch_v3(
                store=self.store,
                model_client=model_client,
                profile=profile,
                records=normalized_records,
                concurrency=concurrency,
                persist_result=persist_result,
                use_secondary=use_secondary,
                profile_lock=self._get_profile_lock(profile["id"]),
            )
        finally:
            await model_client.aclose()

    # ------------------------------------------------------------------
    # Dataset Batch Processing & Auto-Trigger Hook
    # ------------------------------------------------------------------

    async def _execute_records_job(
        self,
        *,
        job_id: str,
        profile_id: str,
        dataset_name: str,
        records: list[dict[str, Any]],
        text_fields: list[str],
        image_fields: list[str],
        bypass_cache: bool = False,
    ) -> dict[str, Any]:
        self.store.update_job(job_id, status="running", total=len(records), startedAt=utc_now_iso())

        processed = 0
        succeeded = 0
        failed = 0
        cache_hits = 0
        image_triggered = 0
        dict_hits = 0
        llm_group_calls = 0
        new_groups = 0
        discoveries_found = 0
        last_err: str | None = None

        try:
            settings = self.store.get_settings(include_secrets=True)
            if str(settings.get("engineMode") or "v2") == "v3" and records:
                # Production-eval parity with per-profile locking, cache reuse, and 32-item fault-isolated chunks
                profile = self.store.get_profile(profile_id)
                pending_inputs: list[dict[str, Any]] = []
                for rec in records:
                    rec_id = str(rec.get("id") or "") or None
                    payload = rec.get("payload") if "payload" in rec else rec
                    txt, imgs = extract_text_and_images_from_record(
                        payload,
                        text_fields=text_fields,
                        image_fields=image_fields,
                    )
                    if not bypass_cache:
                        c_hash = compute_content_hash(
                            profile_id=profile["id"],
                            profile_version=profile["version"],
                            text=txt,
                            images=imgs,
                            item=payload if isinstance(payload, dict) else None,
                        )
                        cached = self.store.find_cached_item(profile["id"], profile["version"], c_hash)
                        if cached is not None and cached.get("status") != "failed":
                            cache_hits += 1
                            succeeded += 1
                            processed += 1
                            continue
                    pending_inputs.append({
                        "recordId": rec_id,
                        "sourceDataset": dataset_name,
                        "text": txt,
                        "item": payload if isinstance(payload, dict) else None,
                        "images": imgs,
                    })

                if cache_hits > 0:
                    self.store.update_job(
                        job_id,
                        processed=processed,
                        succeeded=succeeded,
                        failed=failed,
                        cacheHitCount=cache_hits,
                    )

                chunk_size = 32
                for offset in range(0, len(pending_inputs), chunk_size):
                    chunk_inputs = pending_inputs[offset: offset + chunk_size]
                    try:
                        v3_out = await self.process_batch_v3(
                            profile_id=profile_id,
                            items=chunk_inputs,
                            concurrency=16,
                            persist_result=True,
                        )
                        v3_results = v3_out.get("results") or []
                        chunk_ok = sum(1 for r in v3_results if r.get("status") != "failed")
                        chunk_fail = max(0, len(chunk_inputs) - chunk_ok)
                        succeeded += chunk_ok
                        failed += chunk_fail
                        if chunk_fail > 0:
                            errs = [str(r.get("error") or "item failed") for r in v3_results if r.get("status") == "failed"]
                            if errs:
                                last_err = errs[-1]
                        image_triggered += sum(
                            1 for r in v3_results if bool(((r.get("trace") or {}).get("step2Image") or {}).get("triggered"))
                        )
                        dict_hits += int(v3_out.get("dictHitCount") or 0)
                        llm_group_calls += int(v3_out.get("canonicalizeLlmCalls") or 0)
                        new_groups += int(v3_out.get("newGroupsCreated") or 0)
                    except Exception as chunk_exc:
                        failed += len(chunk_inputs)
                        last_err = str(chunk_exc)
                        logger.warning(
                            "ProductIntel v3 batch chunk failed (job=%s, offset=%s, size=%s): %s",
                            job_id,
                            offset,
                            len(chunk_inputs),
                            chunk_exc,
                        )
                    finally:
                        processed += len(chunk_inputs)
                        self.store.update_job(
                            job_id,
                            processed=processed,
                            succeeded=succeeded,
                            failed=failed,
                            cacheHitCount=cache_hits,
                            imageTriggeredCount=image_triggered,
                            dictHitCount=dict_hits,
                            llmGroupCalls=llm_group_calls,
                            newGroupsCreated=new_groups,
                            discoveriesFound=0,
                        )

                return self.store.update_job(
                    job_id,
                    status="completed" if (failed == 0 or succeeded > 0) else "failed",
                    errorMessage=last_err if failed > 0 else None,
                    finishedAt=utc_now_iso(),
                )

            for rec in records:
                rec_id = str(rec.get("id") or "") or None
                payload = rec.get("payload") if "payload" in rec else rec
                txt, imgs = extract_text_and_images_from_record(
                    payload,
                    text_fields=text_fields,
                    image_fields=image_fields,
                )
                try:
                    res = await self.process_single(
                        profile_id=profile_id,
                        text=txt,
                        item=payload if isinstance(payload, dict) else None,
                        images=imgs,
                        persist_result=True,
                        bypass_cache=bypass_cache,
                        source_dataset=dataset_name,
                        source_record_id=rec_id,
                    )
                    succeeded += 1
                    if res.get("cacheHit"):
                        cache_hits += 1
                    else:
                        trace = res.get("trace") or {}
                        if (trace.get("step2Image") or {}).get("triggered"):
                            image_triggered += 1
                        attr_trace_map = trace.get("attributes") or trace.get("step3Grouping") or {}
                        for g_trace in attr_trace_map.values():
                            if not isinstance(g_trace, dict):
                                continue
                            entries = g_trace["items"] if g_trace.get("multiValue") and isinstance(g_trace.get("items"), list) else [g_trace]
                            for entry in entries:
                                if not isinstance(entry, dict):
                                    continue
                                if entry.get("path") in ("dict_hit", "dict_recheck_hit", "cache_hit"):
                                    dict_hits += 1
                                if entry.get("llmCallCount"):
                                    llm_group_calls += int(entry.get("llmCallCount") or 0)
                                elif entry.get("llmCalled"):
                                    llm_group_calls += 1
                                if entry.get("created"):
                                    new_groups += 1
                        discoveries_found += len(res.get("discoveredAttributes") or [])
                except Exception as exc:
                    failed += 1
                    last_err = str(exc)
                    logger.warning("ProductIntel batch item failed (job=%s, rec=%s): %s", job_id, rec_id, exc)
                finally:
                    processed += 1
                    self.store.update_job(
                        job_id,
                        processed=processed,
                        succeeded=succeeded,
                        failed=failed,
                        cacheHitCount=cache_hits,
                        imageTriggeredCount=image_triggered,
                        dictHitCount=dict_hits,
                        llmGroupCalls=llm_group_calls,
                        newGroupsCreated=new_groups,
                        discoveriesFound=discoveries_found,
                    )

            final_status = "completed" if (failed == 0 or succeeded > 0) else "failed"
            return self.store.update_job(
                job_id,
                status=final_status,
                errorMessage=last_err if failed > 0 else None,
                finishedAt=utc_now_iso(),
            )
        except Exception as exc:
            return self.store.update_job(
                job_id,
                status="failed",
                errorMessage=str(exc),
                finishedAt=utc_now_iso(),
            )

    def _track_bg_task(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def _execute_dataset_stream_job(
        self,
        *,
        job_id: str,
        profile_id: str,
        dataset_name: str,
        rule_id: str | None,
        text_fields: list[str],
        image_fields: list[str],
        limit: int,
        offset: int,
        after_emitted_at: str | None,
        after_record_id: str | None,
        bypass_cache: bool,
    ) -> dict[str, Any]:
        """Cursor-paginated resumable streaming backfill for large datasets (no 200-row ceiling, O(page) RAM)."""
        self.store.update_job(job_id, status="running", startedAt=utc_now_iso())
        processed = 0
        succeeded = 0
        failed = 0
        cache_hits = 0
        image_triggered = 0
        dict_hits = 0
        llm_group_calls = 0
        new_groups = 0
        last_err: str | None = None
        cur_ts = after_emitted_at
        cur_ridx: int | None = None
        cur_id = after_record_id
        cur_offset = max(0, int(offset))
        remaining = int(limit) if int(limit) > 0 else None  # None = full dataset backfill
        page_size = 256
        chunk_size = 32

        try:
            profile = self.store.get_profile(profile_id)
            while True:
                fetch_n = page_size if remaining is None else min(page_size, remaining)
                if fetch_n <= 0:
                    break
                page = await asyncio.to_thread(
                    self.desktop_store.query_emitted_records_cursor,
                    dataset_name=dataset_name,
                    rule_id=rule_id,
                    after_emitted_at=cur_ts,
                    after_record_index=cur_ridx,
                    after_id=cur_id,
                    offset=0 if cur_ts else cur_offset,
                    limit=fetch_n,
                )
                recs = page.get("records") or []
                if not recs:
                    break
                nxt = page.get("nextCursor") or {}
                if nxt.get("afterEmittedAt"):
                    cur_ts = str(nxt["afterEmittedAt"])
                    cur_ridx = int(nxt["afterRecordIndex"]) if nxt.get("afterRecordIndex") is not None else None
                    cur_id = str(nxt.get("afterRecordId") or "")
                else:
                    cur_offset += len(recs)
                if remaining is not None:
                    remaining -= len(recs)

                pending_inputs: list[dict[str, Any]] = []
                for rec in recs:
                    rec_id = str(rec.get("id") or "") or None
                    payload = rec.get("payload") if "payload" in rec else rec
                    txt, imgs = extract_text_and_images_from_record(
                        payload,
                        text_fields=text_fields,
                        image_fields=image_fields,
                    )
                    if not bypass_cache:
                        c_hash = compute_content_hash(
                            profile_id=profile["id"],
                            profile_version=profile["version"],
                            text=txt,
                            images=imgs,
                            item=payload if isinstance(payload, dict) else None,
                        )
                        cached = await asyncio.to_thread(
                            self.store.find_cached_item, profile["id"], profile["version"], c_hash
                        )
                        if cached is not None and cached.get("status") != "failed":
                            cache_hits += 1
                            succeeded += 1
                            processed += 1
                            continue
                    pending_inputs.append({
                        "recordId": rec_id,
                        "sourceDataset": dataset_name,
                        "text": txt,
                        "item": payload if isinstance(payload, dict) else None,
                        "images": imgs,
                    })

                if cache_hits > 0 and not pending_inputs:
                    self.store.update_job(
                        job_id,
                        total=max(processed, int(limit) if int(limit) > 0 else processed),
                        processed=processed,
                        succeeded=succeeded,
                        failed=failed,
                        cacheHitCount=cache_hits,
                    )

                for c_off in range(0, len(pending_inputs), chunk_size):
                    chunk_inputs = pending_inputs[c_off : c_off + chunk_size]
                    try:
                        v3_out = await self.process_batch_v3(
                            profile_id=profile_id,
                            items=chunk_inputs,
                            concurrency=16,
                            persist_result=True,
                        )
                        v3_results = v3_out.get("results") or []
                        chunk_ok = sum(1 for r in v3_results if r.get("status") != "failed")
                        chunk_fail = max(0, len(chunk_inputs) - chunk_ok)
                        succeeded += chunk_ok
                        failed += chunk_fail
                        if chunk_fail > 0:
                            errs = [str(r.get("error") or "item failed") for r in v3_results if r.get("status") == "failed"]
                            if errs:
                                last_err = errs[-1]
                        image_triggered += sum(
                            1 for r in v3_results if bool(((r.get("trace") or {}).get("step2Image") or {}).get("triggered"))
                        )
                        dict_hits += int(v3_out.get("dictHitCount") or 0)
                        llm_group_calls += int(v3_out.get("canonicalizeLlmCalls") or 0)
                        new_groups += int(v3_out.get("newGroupsCreated") or 0)
                    except Exception as chunk_exc:
                        failed += len(chunk_inputs)
                        last_err = str(chunk_exc)
                        logger.warning("ProductIntel stream backfill chunk failed (job=%s): %s", job_id, chunk_exc)
                    finally:
                        processed += len(chunk_inputs)
                        self.store.update_job(
                            job_id,
                            total=max(processed, int(limit) if int(limit) > 0 else processed),
                            processed=processed,
                            succeeded=succeeded,
                            failed=failed,
                            cacheHitCount=cache_hits,
                            imageTriggeredCount=image_triggered,
                            dictHitCount=dict_hits,
                            llmGroupCalls=llm_group_calls,
                            newGroupsCreated=new_groups,
                            discoveriesFound=0,
                        )

                if not page.get("hasMore"):
                    break

            return self.store.update_job(
                job_id,
                total=processed,
                processed=processed,
                succeeded=succeeded,
                failed=failed,
                status="completed" if (failed == 0 or succeeded > 0 or processed == 0) else "failed",
                errorMessage=last_err if failed > 0 else None,
                finishedAt=utc_now_iso(),
            )
        except Exception as exc:
            return self.store.update_job(
                job_id,
                status="failed",
                errorMessage=str(exc),
                finishedAt=utc_now_iso(),
            )

    async def start_dataset_batch(
        self,
        *,
        profile_id: str,
        dataset_name: str,
        rule_id: str | None = None,
        text_fields: list[str] | None = None,
        image_fields: list[str] | None = None,
        limit: int = 200,
        offset: int = 0,
        after_emitted_at: str | None = None,
        after_record_id: str | None = None,
        bypass_cache: bool = False,
        wait_for_completion: bool = False,
        trigger_source: str = "manual",
        binding_id: str | None = None,
    ) -> dict[str, Any]:
        self.store.get_profile(profile_id)
        if self.desktop_store is None:
            raise RuntimeError("Data Center store is not attached to ProductIntelService.")

        settings = self.store.get_settings(include_secrets=True)
        use_stream = (
            str(settings.get("engineMode") or "v2") == "v3"
            and hasattr(self.desktop_store, "query_emitted_records_cursor")
            and (int(limit) <= 0 or int(limit) > 200 or int(offset) > 0 or bool(after_emitted_at))
        )
        if use_stream:
            job = self.store.create_job(
                profile_id=profile_id,
                dataset_name=dataset_name,
                total=max(0, int(limit)),
                rule_id=rule_id,
                binding_id=binding_id,
                trigger_source=trigger_source,
            )
            coro = self._execute_dataset_stream_job(
                job_id=job["id"],
                profile_id=profile_id,
                dataset_name=dataset_name,
                rule_id=rule_id,
                text_fields=list(text_fields or []),
                image_fields=list(image_fields or []),
                limit=int(limit),
                offset=int(offset),
                after_emitted_at=after_emitted_at,
                after_record_id=after_record_id,
                bypass_cache=bypass_cache,
            )
            if wait_for_completion:
                return await coro
            self._track_bg_task(coro)
            return job

        queried = self.desktop_store.query_emitted_records(
            dataset_name=dataset_name,
            rule_id=rule_id,
            limit=max(1, int(limit)),
            offset=max(0, int(offset)),
        )
        records = queried.get("records") or []
        job = self.store.create_job(
            profile_id=profile_id,
            dataset_name=dataset_name,
            total=len(records),
            rule_id=rule_id,
            binding_id=binding_id,
            trigger_source=trigger_source,
        )

        coro = self._execute_records_job(
            job_id=job["id"],
            profile_id=profile_id,
            dataset_name=dataset_name,
            records=records,
            text_fields=list(text_fields or []),
            image_fields=list(image_fields or []),
            bypass_cache=bypass_cache,
        )
        if wait_for_completion:
            return await coro

        self._track_bg_task(coro)
        return job

    def on_records_persisted(
        self,
        *,
        dataset_name: str,
        rule_id: str | None,
        record_ids: list[str],
        items: list[Any],
    ) -> list[str]:
        """Non-blocking hook invoked after Data Center `insert_emitted_records`.

        Checks active `autoTrigger` bindings and schedules async batch jobs cleanly
        without ever blocking `output.emit`.
        """
        if not items or not dataset_name:
            return []
        bindings = self.store.find_auto_trigger_bindings(dataset_name, rule_id=rule_id)
        if not bindings:
            return []

        records = [
            {
                "id": record_ids[idx] if idx < len(record_ids) else f"rec_{idx}",
                "payload": item,
            }
            for idx, item in enumerate(items)
        ]

        job_ids: list[str] = []
        for binding in bindings:
            job = self.store.create_job(
                profile_id=binding["profileId"],
                dataset_name=dataset_name,
                total=len(records),
                rule_id=rule_id,
                binding_id=binding["id"],
                trigger_source="auto_trigger",
            )
            job_ids.append(job["id"])

            def _schedule(
                _jid: str = job["id"],
                _pid: str = binding["profileId"],
                _tf: list[str] = list(binding.get("textFields") or []),
                _imf: list[str] = list(binding.get("imageFields") or []),
            ) -> None:
                self._track_bg_task(
                    self._execute_records_job(
                        job_id=_jid,
                        profile_id=_pid,
                        dataset_name=dataset_name,
                        records=records,
                        text_fields=_tf,
                        image_fields=_imf,
                        bypass_cache=False,
                    )
                )

            try:
                running_loop = asyncio.get_running_loop()
                running_loop.call_soon(_schedule)
            except RuntimeError:
                if self._loop is not None and not self._loop.is_closed():
                    self._loop.call_soon_threadsafe(_schedule)
                else:
                    logger.debug("No running event loop to schedule auto-trigger job %s", job["id"])

        return job_ids

    async def wait_background_jobs(self, timeout: float = 10.0) -> None:
        if not self._bg_tasks:
            return
        tasks = list(self._bg_tasks)
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=timeout)

    async def close(self) -> None:
        tasks = list(self._bg_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._bg_tasks.clear()

    # ------------------------------------------------------------------
    # Optional Example Template Helper (invoked ONLY on explicit user click)
    # ------------------------------------------------------------------

    def create_example_template_profile(self, name: str = "通用商品示例方案") -> dict[str, Any]:
        """Optional helper for UI one-click demo setup. Never auto-loaded by core engine."""
        profile = self.store.create_profile(
            name=name,
            description="示例模板：演示递归路由树、标准词分批比对、精确编码匹配、数值单位换算与按需看图补抽。",
            discover_undiscovered=True,
        )
        pid = profile["id"]
        root_node_id = profile.get("rootNodeId")
        root_attrs = [
            {
                "nodeId": root_node_id,
                "code": "category",
                "label": "一级品类",
                "description": "商品所属大类",
                "extractionHint": "提取核心品类（如 腕表 / 箱包 / 珠宝），不带修饰词",
                "required": True,
                "sortOrder": 10,
                "valueType": "enum",
                "imagePolicy": "on_missing",
                "imageConfig": {"visualHint": "观察主图判断商品品类", "requiresOcr": False},
                "extractionStrategy": "standard_guided",
                "maxGroupsPerCall": 40,
                "autoAliasEnabled": True,
                "autoAliasMaxLen": 20,
                "sourceFieldHints": ["category_name"],
                "groupingConfig": {"newGroupStatus": "pending"},
            },
            {
                "nodeId": root_node_id,
                "code": "brand",
                "label": "品牌",
                "description": "商品所属品牌名称",
                "extractionHint": "优先提取中英文官方品牌名，去除“正品/专柜/旗舰店”等修饰词",
                "required": True,
                "sortOrder": 20,
                "valueType": "enum",
                "imagePolicy": "on_missing",
                "imageConfig": {"visualHint": "检查主图Logo或吊牌商标", "requiresOcr": True},
                "extractionStrategy": "standard_guided",
                "maxGroupsPerCall": 40,
                "autoAliasEnabled": True,
                "autoAliasMaxLen": 20,
                "sourceFieldHints": ["brand_name"],
                "groupingConfig": {"newGroupStatus": "active"},
            },
            {
                "nodeId": root_node_id,
                "code": "model_code",
                "label": "型号编码",
                "description": "品牌下用于区分具体款式的型号或货号",
                "extractionHint": "提取字母与数字组合的型号/款号/货号，不要混入颜色或尺码",
                "required": False,
                "sortOrder": 30,
                "valueType": "identifier",
                "parseConfig": {"stripSpaces": True, "stripPunctuation": False, "uppercase": True},
                "imagePolicy": "on_ambiguous",
                "imageConfig": {"visualHint": "识别包装标签或铭牌上的型号文字", "requiresOcr": True},
                "extractionStrategy": "exact_code",
                "scopeAttrCodes": ["brand"],
                "sourceFieldHints": ["model"],
                "groupingConfig": {"newGroupStatus": "pending"},
            },
            {
                "nodeId": root_node_id,
                "code": "primary_color",
                "label": "主色系",
                "description": "商品主体外观颜色",
                "extractionHint": "提取主体颜色描述，忽略赠品颜色",
                "required": False,
                "sortOrder": 40,
                "valueType": "enum",
                "imagePolicy": "on_missing",
                "imageConfig": {"visualHint": "直接观察商品主体外观颜色", "requiresOcr": False},
                "extractionStrategy": "standard_guided",
                "maxGroupsPerCall": 40,
                "autoAliasEnabled": True,
                "autoAliasMaxLen": 20,
                "groupingConfig": {"newGroupStatus": "active"},
            },
        ]
        for attr in root_attrs:
            self.store.upsert_attribute(pid, attr)

        # Create two illustrative category branches: 腕表 & 箱包
        watch_grp = self.store.create_group(
            profile_id=pid,
            attr_code="category",
            canonical_name="腕表",
            aliases=["手表", "机械表", "石英表"],
        )
        bag_grp = self.store.create_group(
            profile_id=pid,
            attr_code="category",
            canonical_name="箱包",
            aliases=["手提包", "女包", "斜挎包"],
        )
        watch_node = self.store.create_tree_node(
            pid,
            parent_node_id=root_node_id,
            name="腕表",
            route_attr_code="category",
            route_group_id=watch_grp["id"],
            sort_order=10,
        )
        bag_node = self.store.create_tree_node(
            pid,
            parent_node_id=root_node_id,
            name="箱包",
            route_attr_code="category",
            route_group_id=bag_grp["id"],
            sort_order=20,
        )
        self.store.upsert_attribute(
            pid,
            {
                "nodeId": watch_node["id"],
                "code": "case_diameter_mm",
                "label": "表径",
                "description": "表壳直径",
                "extractionHint": "提取表盘/表壳直径并保留原单位（如 40mm / 4.0cm）",
                "sortOrder": 10,
                "valueType": "numeric",
                "parseConfig": {
                    "targetUnit": "mm",
                    "unitConversions": {"mm": 1, "cm": 10, "毫米": 1, "厘米": 10},
                    "minValue": 16,
                    "maxValue": 60,
                },
                "imagePolicy": "never",
                "extractionStrategy": "raw_only",
            },
        )
        self.store.upsert_attribute(
            pid,
            {
                "nodeId": bag_node["id"],
                "code": "dimensions",
                "label": "箱包尺寸",
                "description": "长宽高尺寸",
                "extractionHint": "提取长×宽×高，保留原始单位（如 cm / mm）",
                "sortOrder": 10,
                "valueType": "composite",
                "parseConfig": {
                    "targetUnit": "mm",
                    "unitConversions": {"mm": 1, "cm": 10, "m": 1000, "毫米": 1, "厘米": 10},
                    "subFields": [
                        {"key": "length", "label": "长", "valueType": "numeric", "minValue": 1, "maxValue": 5000},
                        {"key": "width", "label": "宽", "valueType": "numeric", "minValue": 1, "maxValue": 5000},
                        {"key": "height", "label": "高", "valueType": "numeric", "minValue": 1, "maxValue": 5000},
                    ],
                },
                "imagePolicy": "never",
                "extractionStrategy": "raw_only",
            },
        )
        return self.store.get_profile(pid)
