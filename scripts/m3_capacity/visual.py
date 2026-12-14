"""Independent merged-slot capacity probe. Nothing reaches a product or a score."""

import asyncio
import json
import time

from product_intel.image_prep import (
    acquire_and_prepare_image,
    compute_sharpness_score,
    decode_rgb_image,
)
from product_intel.replay_errors import ModelClientError, ReplayError
from product_intel.v4_engine import v4_input
from product_intel.v4_visual import extract_visual

from .trace import item


def probe_slots(upper):
    """Fictional on_missing attributes with the same imageConfig as a V4 branch."""
    attrs = []
    colors = ["红", "蓝", "黑", "白", "银", "金"]
    for code, label, options in (
        ("body_hue", "物体甲的主色", colors),
        ("outline", "物体甲的轮廓", ["圆", "方", "椭圆", "矩形"]),
        ("joint_hue", "连接部位乙的颜色", colors),
    ):
        values = options + ([f"候选{i:03}" for i in range(80)] if upper else []) + ["不确定"]
        config = dict(
            targetRegion=code,
            regionDescription=label,
            visualPrompt="只观察主物，忽略背景、文字与反光。多物、遮挡、目标不清或框过小时弃权。",
            valueField="value",
            abstainToken="不确定",
            visualSchema=dict(type="object", properties=dict(value=dict(type="string", enum=values))),
        )
        attrs.append(dict(code=code, imagePolicy="on_missing", imageConfig=config))
    return attrs


async def _replay_legacy(client, image, pixels, upper):
    """Reconstruct the pre-schema request only for strict replay of existing v2 recordings."""
    slots = ["物体甲的主色", "物体甲的轮廓", "连接部位乙的颜色"]
    rules = "只观察主物，忽略背景、文字与反光。多物、遮挡、目标不清或框过小时弃权。"
    values = ["红", "蓝", "黑", "白", "银", "金", "圆", "方", "椭圆", "矩形"]
    if upper:
        values += [f"候选色{i:03}" for i in range(80)]
    spec = {s: dict(values=values, rule=rules) for s in slots}
    prompt = (
        "只输出 JSON，每槽含一段简短观察、归一化框、可见性、混淆项与枚举值或 null。"
        f"原图目标框短边至少 {pixels['minTargetBoxShortEdgePx']} 像素。" + json.dumps(spec, ensure_ascii=False)
    )
    await client.chat_completion(
        static_system_prompt=prompt,
        user_content=[
            {"type": "image_url", "image_url": {"url": image.dataUrl}},
            {"type": "text", "text": "按给定白名单一次判读全部槽。"},
        ],
        tier="default",
        thinking=False,
        strict_mode=True,
        temperature_override=0,
        max_completion_tokens_override=1536 if upper else 512,
        retry_on_truncation=False,
    )


async def probe(client, images, profile, row, upper, slot, log):
    rid = row["id"]
    pixels = profile.pixel_params
    refs = v4_input(row, profile.bindings_by_dataset[row["datasetName"]])["images"]
    start = time.monotonic()
    bundle = client.replay_bundle
    with (
        log.attempt(rid, probe=True, upper=upper),
        bundle.record_scope(
            rid,
            input_record=dict(
                id=rid, datasetName=row["datasetName"], payload=row["payload"], upper=upper, visualSchema=1
            ),
            dataset_name=row["datasetName"],
            auto_commit=False,
        ) as ctx,
    ):
        result = dict(status="failed", upper=upper, pixels=0)
        try:
            if not refs:
                result["error"] = "image_disappeared"
                return result
            acq = await acquire_and_prepare_image(
                refs[0],
                http_client=images,
                logical_call="visual",
                min_short_edge_px=pixels["minOriginalShortEdgePx"],
                max_pixels=pixels["maxModelPixels"],
                failure_branch="failed",
            )
            if not acq.prepared:
                result["error"] = acq.status
                return result
            raw = (
                ctx._staged_blobs[acq.rawSha256].data
                if bundle.mode == "record"
                else bundle.read_blob_verified(acq.rawSha256)[0]
            )
            sharpness = compute_sharpness_score(decode_rgb_image(raw))
            result.update(pixels=acq.prepared.pixelArea, sharpness=sharpness, prep_s=time.monotonic() - start)
            if sharpness < pixels["minSharpnessEdgeVar"]:
                result["error"] = "low_sharpness"
                return result
            item.set(dict(item.get(), probe=True, pixels=acq.prepared.pixelArea))
            async with slot:
                if bundle.mode == "replay" and "visualSchema" not in row:
                    await _replay_legacy(client, acq.prepared, pixels, upper)
                else:
                    values = await extract_visual(
                        client,
                        acq.prepared,
                        probe_slots(upper),
                        pixels,
                        max_tokens=1536 if upper else 512,
                        before_send=lambda digest: log("visual_request", digest=digest),
                    )
                    result["abstentions"] = sum(v is None for v in values.values())
            result.update(status="ok")
        except ReplayError:
            raise
        except ModelClientError as exc:
            result.update(error=exc.error_type, http=getattr(exc, "status_code", None))
        finally:
            if bundle.mode == "record":
                bundle.commit_record(ctx, semantic_result=result)
            log("probe", **result, elapsed=time.monotonic() - start)
        return result


async def run_visual(svc, profile, rows, log, concurrency):
    pool = svc.v4.pool
    if not await pool.probe(pool.model):
        return False
    bundle = pool.model.replay_bundle
    done = {
        r[0]
        for r in bundle._open_rw().execute(
            "SELECT record_id FROM record_commits WHERE json_extract(semantic_result_json,'$.status')='ok'"
        )
    }
    for start in range(0, len(rows), concurrency):
        batch = rows[start : start + concurrency]
        ids = [r["id"] for r in batch if r["id"] not in done]
        if not ids:
            continue
        records = svc.desktop_store.read_emitted_ids(ids)
        results = await asyncio.gather(
            *(
                probe(pool.model, pool.images, profile, records[r["id"]], bool((start + i) % 2), pool.primary, log)
                for i, r in enumerate(batch)
                if r["id"] not in done
            )
        )
        if any(r.get("http") == 503 or r.get("error") in ("timeout", "transport_error") for r in results):
            return False
    return True
