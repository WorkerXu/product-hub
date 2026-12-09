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
from product_intel.extractor import compute_content_hash, extract_attributes_with_image_supplement
from product_intel.grouper import group_extracted_attributes
from product_intel.model_client import ModelClient
from product_intel.store import ProductIntelStore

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
    ) -> dict[str, Any]:
        """Execute full 4-step pipeline on one product item."""
        profile = self.store.get_profile(profile_id)
        enabled_attrs = [a for a in (profile.get("effectiveAttributes") or []) if a.get("enabled", True)]

        final_text = str(text or "").strip()
        final_images = [str(r).strip() for r in (images or []) if str(r or "").strip()]
        if item is not None and isinstance(item, dict):
            item_text, item_images = extract_text_and_images_from_record(item)
            if not final_text:
                final_text = item_text
            if not final_images:
                final_images = item_images

        content_hash = compute_content_hash(
            profile_id=profile["id"],
            profile_version=profile["version"],
            text=final_text,
            images=final_images,
        )

        # Content-hash cache lookup
        if not bypass_cache:
            cached = self.store.find_cached_item(profile["id"], profile["version"], content_hash)
            if cached is not None:
                refreshed_groups = self._refresh_group_redirects(cached["groups"])
                return {
                    "itemId": cached["id"],
                    "profileId": profile["id"],
                    "profileVersion": profile["version"],
                    "cacheHit": True,
                    "contentHash": content_hash,
                    "attributes": cached["attributes"],
                    "groups": refreshed_groups,
                    "discoveredAttributes": cached["discoveredAttributes"],
                    "trace": {
                        **(cached.get("trace") or {}),
                        "cacheHit": True,
                    },
                }

        model_client = self._build_model_client()

        # Steps 1 & 2: Text Extraction + Open-Schema Discovery + On-Demand Multi-Image Supplement
        ext_result = await extract_attributes_with_image_supplement(
            profile=profile,
            enabled_attrs=enabled_attrs,
            text=final_text,
            images=final_images,
            model_client=model_client,
        )
        attributes_map = ext_result["attributes"]
        discovered = ext_result["discoveredAttributes"]

        # Step 3: Per-Attribute Configurable Grouping
        groups_map, grouping_trace = await group_extracted_attributes(
            store=self.store,
            model_client=model_client,
            profile_id=profile["id"],
            enabled_attrs=enabled_attrs,
            extracted_attrs=attributes_map,
            product_context=final_text,
        )

        full_trace = {
            "cacheHit": False,
            "contentHash": content_hash,
            "step1Text": ext_result["step1Trace"],
            "step2Image": ext_result["step2Trace"],
            "step3Grouping": grouping_trace,
        }

        # Step 4: Persist item & aggregate discoveries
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
                trace=full_trace,
                content_hash=content_hash,
                image_triggered=bool(ext_result["step2Trace"].get("triggered")),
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
            "attributes": attributes_map,
            "groups": groups_map,
            "discoveredAttributes": discovered,
            "trace": full_trace,
        }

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
                        for g_trace in (trace.get("step3Grouping") or {}).values():
                            if not isinstance(g_trace, dict):
                                continue
                            entries = g_trace["items"] if g_trace.get("multiValue") and isinstance(g_trace.get("items"), list) else [g_trace]
                            for entry in entries:
                                if not isinstance(entry, dict):
                                    continue
                                if entry.get("path") in ("dict_hit", "cache_hit"):
                                    dict_hits += 1
                                if entry.get("llmCalled"):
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

    async def start_dataset_batch(
        self,
        *,
        profile_id: str,
        dataset_name: str,
        rule_id: str | None = None,
        text_fields: list[str] | None = None,
        image_fields: list[str] | None = None,
        limit: int = 200,
        bypass_cache: bool = False,
        wait_for_completion: bool = False,
        trigger_source: str = "manual",
        binding_id: str | None = None,
    ) -> dict[str, Any]:
        self.store.get_profile(profile_id)
        if self.desktop_store is None:
            raise RuntimeError("Data Center store is not attached to ProductIntelService.")

        queried = self.desktop_store.query_emitted_records(
            dataset_name=dataset_name,
            rule_id=rule_id,
            limit=limit,
            offset=0,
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
            description="可选示例模板：演示枚举全量归组、作用域召回归组、数值单位换算、复合尺寸拆分与按需看图补抽。",
            discover_undiscovered=True,
        )
        pid = profile["id"]
        example_attrs = [
            {
                "code": "brand",
                "label": "品牌",
                "description": "商品所属品牌名称",
                "extractionHint": "优先提取中英文官方品牌名，去除“正品/专柜/旗舰店”等修饰词",
                "required": True,
                "sortOrder": 10,
                "valueType": "enum",
                "imagePolicy": "on_missing",
                "imageConfig": {"visualHint": "检查主图Logo或吊牌商标", "requiresOcr": True},
                "groupingMode": "dict_then_llm_full",
                "groupingConfig": {"strictness": "normal", "newGroupStatus": "active", "modelTier": "default"},
            },
            {
                "code": "model_code",
                "label": "型号编码",
                "description": "品牌下用于区分具体款式的型号或货号",
                "extractionHint": "提取字母与数字组合的型号/款号/货号，不要混入颜色或尺码",
                "required": False,
                "sortOrder": 20,
                "valueType": "identifier",
                "parseConfig": {"stripSpaces": True, "stripPunctuation": False, "uppercase": True},
                "imagePolicy": "on_ambiguous",
                "imageConfig": {"visualHint": "识别包装标签或铭牌上的型号文字", "requiresOcr": True},
                "groupingMode": "dict_then_recall_llm",
                "groupingConfig": {
                    "scopeAttrCode": "brand",
                    "strictness": "strict",
                    "newGroupStatus": "pending",
                    "topK": 20,
                    "modelTier": "default",
                },
            },
            {
                "code": "primary_color",
                "label": "主色系",
                "description": "商品主体外观颜色",
                "extractionHint": "提取主体颜色描述，忽略赠品颜色",
                "required": False,
                "sortOrder": 30,
                "valueType": "enum",
                "imagePolicy": "on_missing",
                "imageConfig": {"visualHint": "直接观察商品主体外观颜色", "requiresOcr": False},
                "groupingMode": "dict_then_llm_full",
                "groupingConfig": {"strictness": "normal", "newGroupStatus": "active", "modelTier": "default"},
            },
            {
                "code": "dimensions",
                "label": "外形尺寸",
                "description": "商品长宽高尺寸",
                "extractionHint": "提取长×宽×高，保留原始单位（如 cm / mm）",
                "required": False,
                "sortOrder": 40,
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
                "groupingMode": "none",
            },
            {
                "code": "net_weight",
                "label": "净重",
                "description": "商品净重量",
                "extractionHint": "提取重量数值和单位（g/kg/克/千克）",
                "required": False,
                "sortOrder": 50,
                "valueType": "numeric",
                "parseConfig": {
                    "targetUnit": "g",
                    "unitConversions": {"g": 1, "kg": 1000, "克": 1, "千克": 1000, "斤": 500},
                    "minValue": 1,
                    "maxValue": 100000,
                },
                "imagePolicy": "never",
                "groupingMode": "none",
            },
        ]
        for attr in example_attrs:
            self.store.upsert_attribute(pid, attr)
        return self.store.get_profile(pid)
