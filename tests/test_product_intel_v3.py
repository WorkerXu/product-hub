"""Comprehensive unit & property tests for Product Hub Attribute Engine v3."""

from __future__ import annotations

import base64
import io
import json
import random
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image, ImageDraw

from product_intel.image_prep import (
    apply_gray_world_white_balance,
    compute_sharpness_score,
    crop_normalized_bbox,
)
from product_intel.model_client import ModelClient
from product_intel.service import ProductIntelService
from product_intel.store import ProductIntelStore
from product_intel.v3_engine import run_batch_v3


def _make_test_image_data_url(width: int = 320, height: int = 320, color: tuple[int, int, int] = (230, 210, 180)) -> str:
    img = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    # Draw sharp high-contrast geometric dial/strap shapes so sharpness gate passes
    draw.rectangle([40, 20, width - 40, height - 20], fill=color, outline=(20, 20, 20), width=4)
    draw.ellipse([70, 70, width - 70, height - 70], fill=(30, 60, 150), outline=(10, 10, 10), width=5)
    draw.line([width // 2, height // 2, width // 2, 95], fill=(245, 245, 245), width=4)
    draw.line([width // 2, height // 2, width - 95, height // 2], fill=(245, 245, 245), width=4)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _make_chat_response(payload_obj: Any, model: str = "mock-v3") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-mock",
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(payload_obj, ensure_ascii=False),
                    },
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 30, "total_tokens": 80},
        },
    )


def _setup_watch_profile(store: ProductIntelStore) -> tuple[dict[str, Any], str]:
    prof = store.create_profile(name="Test Watch Tree v3", description="Pure cold start watch tree")
    tree = store.get_profile_tree(prof["id"])
    root_id = tree["root"]["id"]

    store.upsert_attribute(prof["id"], {
        "nodeId": root_id,
        "code": "category",
        "label": "品类",
        "valueType": "enum",
        "imagePolicy": "on_ambiguous",
        "groupingConfig": {"archetype": "route"},
    })
    watch_node = store.create_tree_node(
        prof["id"],
        parent_node_id=root_id,
        name="腕表",
        route_attr_code="category",
        new_group_canonical_name="腕表",
    )
    w_id = watch_node["id"]

    attrs = [
        {"code": "brand", "label": "品牌", "valueType": "text", "groupingConfig": {"archetype": "entity", "stripSuffixes": ["表"]}},
        {"code": "series", "label": "系列", "valueType": "text", "scopeAttrCodes": ["brand"], "sourceFieldHints": ["series_other_name", "series_name"], "groupingConfig": {"archetype": "entity", "stripSuffixes": ["系列", "Collection"]}},
        {"code": "model_code", "label": "型号", "valueType": "identifier", "parseConfig": {"stripPrefixes": ["Ref.", "型号"]}, "groupingConfig": {"archetype": "code"}},
        {"code": "movement_type", "label": "机芯类型", "valueType": "enum", "parseConfig": {"rejectDigits": True}, "groupingConfig": {"archetype": "taxonomic", "targetFacet": "mechanical power principle"}},
        {"code": "case_diameter_mm", "label": "表径", "valueType": "numeric", "parseConfig": {"targetUnit": "mm", "unitConversions": {"mm": 1, "毫米": 1, "cm": 10}, "minValue": 10, "maxValue": 70}, "groupingConfig": {"archetype": "measure"}},
        {"code": "case_material", "label": "表壳材质", "valueType": "composite", "groupingConfig": {"archetype": "composite", "coordinateCompositeConcept": True, "excludeFacets": ["purity", "coating", "gem"]}},
        {
            "code": "dial_color",
            "label": "表盘颜色",
            "valueType": "enum",
            "imagePolicy": "on_missing",
            "imageConfig": {
                "targetRegion": "dial",
                "regionDescription": "inner watch dial face",
                "lightingSensitive": True,
                "minCropPx": 40,
                "visualSchema": {"hue": ["蓝色", "黑色", "白色", "金色", "不确定"]},
                "observationValueRules": [
                    {"when": {"hue": "蓝色"}, "allowedValues": ["蓝色"]},
                    {"when": {"hue": "不确定"}, "abstain": True},
                ],
            },
            "groupingConfig": {"archetype": "taxonomic", "excludeFacets": ["texture", "pattern"]},
        },
    ]
    for idx, a in enumerate(attrs):
        store.upsert_attribute(prof["id"], {"nodeId": w_id, "sortOrder": idx, **a})
    return store.get_profile(prof["id"]), w_id


def _build_deterministic_mock_transport(*, flip_wb_color: bool = False, secondary_conflict: bool = False) -> httpx.MockTransport:
    """Stateless deterministic mock simulating 9B primary + 2B secondary + visual ROI."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        model = body.get("model", "primary-9b")
        is_sec = "secondary" in model
        rf = (body.get("response_format") or {}).get("json_schema") or {}
        schema_name = rf.get("name", "")
        msgs = body.get("messages") or []
        sys_txt = msgs[0]["content"] if msgs else ""
        user_content = msgs[-1]["content"] if msgs else ""
        user_txt = user_content if isinstance(user_content, str) else " ".join(
            p.get("text", "") for p in user_content if isinstance(p, dict) and p.get("type") == "text"
        )

        # 1. Route classification
        if schema_name == "route_classification":
            if "手提包" in sys_txt:
                if "钱包" in user_txt or "钥匙扣" in user_txt:
                    return _make_chat_response({"saleObject": "钱包", "relation": "other", "matchedAnchor": None, "confidence": "high"}, model)
                return _make_chat_response({"saleObject": "手提包", "relation": "whole_product", "matchedAnchor": "手提包", "confidence": "high"}, model)
            if "替换表带" in user_txt or "表盒" in user_txt:
                return _make_chat_response({"saleObject": "替换表带", "relation": "part_or_accessory", "matchedAnchor": None, "confidence": "high"}, model)
            if "项链" in user_txt:
                return _make_chat_response({"saleObject": "项链", "relation": "other", "matchedAnchor": None, "confidence": "high"}, model)
            return _make_chat_response({"saleObject": "腕表", "relation": "whole_product", "matchedAnchor": "腕表", "confidence": "high"}, model)

        # 2. Joint extraction (Watch OR Handbag!)
        if schema_name == "joint_attribute_extraction":
            if "bag_width_cm" in sys_txt:
                return _make_chat_response({
                    "brand": {"span": "Louis Vuitton" if "Louis Vuitton" in user_txt else "路易威登", "dropped": "", "value": "Louis Vuitton" if "Louis Vuitton" in user_txt else "路易威登"},
                    "product_line": {"span": "Neverfull", "dropped": "", "value": "Neverfull"},
                    "bag_width_cm": {"span": "310mm" if "310mm" in user_txt else "31cm", "dropped": "", "value": "310mm" if "310mm" in user_txt else "31cm"},
                    "leather_material": {"span": "棕色牛皮", "dropped": "棕色", "value": "牛皮", "components": ["牛皮"]},
                }, model)
            slots: dict[str, Any] = {
                "brand": {"span": "", "dropped": "", "value": None},
                "series": {"span": "", "dropped": "", "value": None},
                "model_code": {"span": "", "dropped": "", "value": None},
                "movement_type": {"span": "", "dropped": "", "value": None},
                "case_diameter_mm": {"span": "", "dropped": "", "value": None},
                "case_material": {"span": "", "dropped": "", "value": None, "components": []},
                "dial_color": {"span": "", "dropped": "", "value": None},
            }
            if "OMEGA" in user_txt:
                slots["brand"] = {"span": "OMEGA", "dropped": "", "value": "OMEGA"}
            elif "欧米茄" in user_txt:
                slots["brand"] = {"span": "欧米茄", "dropped": "", "value": "欧米茄"}
            if "Speedmaster" in user_txt:
                slots["series"] = {"span": "Speedmaster", "dropped": "", "value": "Speedmaster"}
            elif "De Ville" in user_txt:
                slots["series"] = {"span": "De Ville", "dropped": "", "value": "De Ville"}
            elif "碟飞" in user_txt:
                slots["series"] = {"span": "碟飞系列" if "碟飞系列" in user_txt else "碟飞", "dropped": "", "value": "碟飞系列" if "碟飞系列" in user_txt else "碟飞"}
            if "424.13.40" in user_txt:
                slots["model_code"] = {"span": "Ref.424.13.40", "dropped": "Ref.", "value": "Ref.424.13.40"}
            if "310.30.42" in user_txt:
                slots["model_code"] = {"span": "310.30.42", "dropped": "", "value": "310.30.42"}
            if "L2235" in user_txt:
                # Deliberately simulate a bad LLM leaking caliber into movement_type to prove CPU rejectDigits blocks it!
                slots["movement_type"] = {"span": "L2235", "dropped": "", "value": "L2235"}
            elif "自动上链" in user_txt:
                slots["movement_type"] = {"span": "自动上链", "dropped": "", "value": "自动上链"}
            elif "自动机械" in user_txt:
                slots["movement_type"] = {"span": "自动机械", "dropped": "", "value": "自动机械"}
            if "4.1cm" in user_txt:
                slots["case_diameter_mm"] = {"span": "4.1cm", "dropped": "", "value": "4.1cm"}
            elif "41毫米" in user_txt:
                slots["case_diameter_mm"] = {"span": "41毫米", "dropped": "", "value": "41毫米"}
            if "18k玫瑰金/精钢" in user_txt:
                slots["case_material"] = {"span": "18k玫瑰金/精钢", "dropped": "18k", "value": "18k玫瑰金/精钢", "components": ["玫瑰金", "精钢"]}
            elif "玫瑰金间钢" in user_txt:
                slots["case_material"] = {"span": "玫瑰金间钢", "dropped": "", "value": "玫瑰金间钢", "components": ["玫瑰金", "精钢"]}
            elif "间金" in user_txt:
                slots["case_material"] = {"span": "间金", "dropped": "", "value": "间金", "components": ["金", "精钢"]}
            elif "不锈钢" in user_txt:
                slots["case_material"] = {"span": "不锈钢", "dropped": "", "value": "不锈钢", "components": ["不锈钢"]}
            elif "精钢" in user_txt:
                slots["case_material"] = {"span": "精钢", "dropped": "", "value": "精钢", "components": ["精钢"]}
            elif "18k玫瑰金" in user_txt:
                slots["case_material"] = {"span": "18k玫瑰金", "dropped": "18k", "value": "18k玫瑰金", "components": ["玫瑰金"]}
            if "蓝色太阳纹" in user_txt:
                slots["dial_color"] = {"span": "蓝色太阳纹", "dropped": "太阳纹", "value": "蓝色"}
            return _make_chat_response(slots, model)

        # 3. ROI Grounding
        if schema_name == "roi_grounding":
            return _make_chat_response({
                "multiProductCollage": False,
                "regions": {"dial": {"bbox": [180, 180, 820, 820], "visible": True, "occluded": False}},
            }, model)

        # 4. Visual attr classification
        if schema_name.startswith("vis_attr_"):
            is_wb = "white-balanced" in user_txt.lower()
            if is_sec and secondary_conflict:
                return _make_chat_response({"observations": {"hue": "黑色"}, "status": "ok", "value": "黑色"}, model)
            if is_wb and flip_wb_color:
                return _make_chat_response({"observations": {"hue": "黑色"}, "status": "ok", "value": "黑色"}, model)
            return _make_chat_response({"observations": {"hue": "蓝色"}, "status": "ok", "value": "蓝色"}, model)

        # 5. Facet Frame decomposition (CN & EN views)
        if schema_name in ("facet_frame_cn", "facet_frame_en"):
            val = user_txt.replace("Value:", "").strip()
            table = {
                "不锈钢": ("single", ["stainless_steel"], "精钢", []),
                "精钢": ("single", ["stainless_steel"], "精钢", []),
                "18k玫瑰金": ("single", ["rose_gold"], "18k玫瑰金", ["18k"]),
                "18k玫瑰金/精钢": ("multi", ["gold", "stainless_steel"], "间金", ["18k"]),
                "玫瑰金间钢": ("multi", ["gold", "stainless_steel"], "间金", []),
                "间金": ("multi", ["gold", "stainless_steel"], "间金", []),
                "自动上链": ("single", ["automatic_mechanical"], "自动机械", []),
                "自动机械": ("single", ["automatic_mechanical"], "自动机械", []),
                "牛皮": ("single", ["cowhide_leather"], "牛皮", []),
            }
            arity, pivots, cn, dropped = table.get(val, ("single", [val.lower()], val, []))
            return _make_chat_response({
                "arity": arity,
                "corePivots": pivots,
                "canonicalCn": cn,
                "droppedModifiers": dropped,
            }, model)

        # 6. Pivot Consolidation
        if schema_name == "pivot_consolidation":
            return _make_chat_response({"mergeGroups": []}, model)

        # 7. Bidirectional Contrastive Slate
        if schema_name.startswith("contrastive_slate_"):
            # Parse source names from user_txt
            src_block = user_txt.split("Target names:")[0]
            tgt_block = user_txt.split("Target names:")[1]
            srcs = [line[2:].strip() for line in src_block.splitlines() if line.startswith("- ")]
            tgts = set(line[2:].strip() for line in tgt_block.splitlines() if line.startswith("- "))
            known = {
                "OMEGA": "欧米茄", "欧米茄": "OMEGA",
                "De Ville": "碟飞", "碟飞": "De Ville",
                "Louis Vuitton": "路易威登", "路易威登": "Louis Vuitton",
                # Speedmaster -> 超霸 (NOT 碟飞!)
                "Speedmaster": "超霸",
            }
            return _make_chat_response({s: (known.get(s) if known.get(s) in tgts else None) for s in srcs}, model)

        # 8. Independent Bilingual Recall Critic
        if schema_name == "independent_bilingual_recall":
            ent = user_txt.replace("Entity name:", "").strip()
            ref = {
                "OMEGA": ("欧米茄", "OMEGA"),
                "欧米茄": ("欧米茄", "OMEGA"),
                "De Ville": ("碟飞", "De Ville"),
                "碟飞": ("碟飞", "De Ville"),
                "Speedmaster": ("超霸", "Speedmaster"),
                "Louis Vuitton": ("路易威登", "Louis Vuitton"),
                "路易威登": ("路易威登", "Louis Vuitton"),
            }
            cn, en = ref.get(ent, (None, None))
            return _make_chat_response({"officialChinese": cn, "officialEnglish": en}, model)

        # 9. Adversarial Falsification Critic
        if schema_name == "adversarial_falsification_critic":
            return _make_chat_response({"coreDistinction": "distinct", "noValidDistinction": False}, model)

        return _make_chat_response({}, model)

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_v3_five_permutation_invariance_arity_and_anti_confabulation(tmp_path: Path):
    """Exact 5-permutation invariance test + composite arity barrier + anti-confabulation + rejectDigits."""
    img_url = _make_test_image_data_url()
    base_records = [
        {"recordId": "r1", "text": "OMEGA De Ville Ref.424.13.40 自动上链 4.1cm 不锈钢 蓝色太阳纹", "images": [img_url]},
        {"recordId": "r2", "text": "欧米茄 碟飞系列 424.13.40 自动机械 41毫米 精钢", "images": [img_url]},  # dial_color missing -> visual!
        {"recordId": "r3", "text": "OMEGA Speedmaster 310.30.42 机芯L2235 18k玫瑰金/精钢", "images": [img_url]},
        {"recordId": "r4", "text": "欧米茄 玫瑰金间钢 18k玫瑰金 41毫米", "images": []},
        {"recordId": "r5", "text": "欧米茄 间金 41毫米", "images": []},
        {"recordId": "r6", "text": "欧米茄 18k玫瑰金 41毫米", "images": []},
        {"recordId": "r7", "text": "适配欧米茄20mm鳄鱼皮替换表带", "images": []},  # part_or_accessory -> non-watch!
        {"recordId": "r8", "text": "卡地亚18k黄金钻石项链", "images": []},          # other -> non-watch!
    ]

    snapshots: list[dict[str, Any]] = []
    rng = random.Random(20261211)
    orders = [
        list(range(len(base_records))),
        list(reversed(range(len(base_records)))),
        [2, 5, 0, 7, 3, 1, 6, 4],
        [4, 3, 2, 1, 0, 5, 6, 7],
    ]
    perm5 = list(range(len(base_records)))
    rng.shuffle(perm5)
    orders.append(perm5)

    for run_idx, order in enumerate(orders):
        store = ProductIntelStore(tmp_path / f"perm_{run_idx}")
        prof, _ = _setup_watch_profile(store)
        settings = store.update_settings({
            "defaultModel": {"baseUrl": "http://mock/v1", "model": "primary-9b"},
            "advancedModel": {"enabled": True, "baseUrl": "http://mock/v1", "model": "secondary-2b", "enableThinking": False},
            "engineMode": "v3",
        })
        client = ModelClient(store.get_settings(include_secrets=True), transport=_build_deterministic_mock_transport())
        ordered_recs = [base_records[i] for i in order]
        out = await run_batch_v3(
            store=store,
            model_client=client,
            profile=prof,
            records=ordered_recs,
            concurrency=8,
            persist_result=True,
        )
        by_rec = {r["recordId"]: r for r in out["results"]}

        # Check routing: r1..r6 routed to watch, r7 (replacement strap) and r8 (necklace) rejected!
        for rid in ("r1", "r2", "r3", "r4", "r5", "r6"):
            assert len(by_rec[rid]["matchedNodePath"]) == 2
        for rid in ("r7", "r8"):
            assert len(by_rec[rid]["matchedNodePath"]) == 1

        # Check rejectDigits blocked L2235 from leaking into movement_type on r3!
        assert by_rec["r3"]["attributes"]["movement_type"]["status"] == "missing"

        # Check visual ROI supplemented dial_color="蓝色" on r2!
        assert by_rec["r2"]["attributes"]["dial_color"]["source"] == "image"
        assert by_rec["r2"]["attributes"]["dial_color"]["value"] == "蓝色"

        # Check exact canonical groups (order-invariant!)
        groups_snap: dict[str, list[tuple[str, list[str]]]] = {}
        for attr_code in ("brand", "series", "case_diameter_mm", "movement_type", "case_material"):
            gs = store.list_groups(profile_id=prof["id"], attr_code=attr_code, include_aliases=True)
            groups_snap[attr_code] = sorted(
                (g["canonicalName"], sorted(a["rawAlias"] for a in g["aliases"]))
                for g in gs
            )
        snapshots.append(groups_snap)

        # Verify specific structural invariants on EVERY permutation:
        # 1. brand unified OMEGA + 欧米茄 into 1 group
        assert len(groups_snap["brand"]) == 1 and groups_snap["brand"][0][0] == "欧米茄"
        # 2. series unified De Ville + 碟飞/碟飞系列 AND kept Speedmaster strictly SEPARATE!
        series_names = [name for name, _ in groups_snap["series"]]
        assert sorted(series_names) == sorted(["碟飞", "Speedmaster"])
        # 3. case_diameter_mm unified 4.1cm + 41毫米 into 1 deterministic group (41mm)
        assert len(groups_snap["case_diameter_mm"]) == 1 and groups_snap["case_diameter_mm"][0][0] == "41mm"
        # 4. movement_type unified 自动上链 + 自动机械 into 1 group (0 caliber leaks!)
        assert len(groups_snap["movement_type"]) == 1
        # 5. case_material: 3 clean groups (精钢, 18k玫瑰金, 间金) — Arity barrier prevents collapse!
        mat_names = sorted(name for name, _ in groups_snap["case_material"])
        assert len(mat_names) == 3
        assert "间金" in mat_names and "18k玫瑰金" in mat_names

    # EXACT 5-PERMUTATION INVARIANCE: all 5 shuffled cold-start runs produced byte-identical clusters!
    for snap in snapshots[1:]:
        assert snap == snapshots[0]


@pytest.mark.asyncio
async def test_v3_visual_lighting_flip_and_heterogeneous_conflict_abstain(tmp_path: Path):
    """Lighting flip (Raw != White-Balanced) AND 2nd VLM conflict must BOTH trigger clean open-exit abstention."""
    img_url = _make_test_image_data_url()
    rec = [{"recordId": "v1", "text": "欧米茄 精钢 41毫米", "images": [img_url]}]

    # Case 1: White-balance flip -> ABSTAIN
    store1 = ProductIntelStore(tmp_path / "vis_flip")
    prof1, _ = _setup_watch_profile(store1)
    store1.update_settings({"defaultModel": {"baseUrl": "http://mock/v1", "model": "primary-9b"}})
    c1 = ModelClient(store1.get_settings(include_secrets=True), transport=_build_deterministic_mock_transport(flip_wb_color=True))
    out1 = await run_batch_v3(store=store1, model_client=c1, profile=prof1, records=rec, persist_result=False)
    r1 = out1["results"][0]
    assert r1["attributes"]["dial_color"]["status"] == "missing"
    assert "lighting_flip_disagreement" in r1["trace"]["step2Image"]["perAttr"]["dial_color"]["reason"]

    # Case 2: Heterogeneous 2nd VLM conflict -> ABSTAIN
    store2 = ProductIntelStore(tmp_path / "vis_conflict")
    prof2, _ = _setup_watch_profile(store2)
    store2.update_settings({
        "defaultModel": {"baseUrl": "http://mock/v1", "model": "primary-9b"},
        "advancedModel": {"enabled": True, "baseUrl": "http://mock/v1", "model": "secondary-2b", "enableThinking": False},
    })
    c2 = ModelClient(store2.get_settings(include_secrets=True), transport=_build_deterministic_mock_transport(secondary_conflict=True))
    out2 = await run_batch_v3(store=store2, model_client=c2, profile=prof2, records=rec, persist_result=False)
    r2 = out2["results"][0]
    assert r2["attributes"]["dial_color"]["status"] == "missing"
    assert "heterogeneous_vlm_conflict" in r2["trace"]["step2Image"]["perAttr"]["dial_color"]["reason"]


@pytest.mark.asyncio
async def test_v3_zero_code_cross_category_handbag_canary(tmp_path: Path):
    """Zero-code cross-category canary proving v3 engine has zero watch assumptions in Python."""
    store = ProductIntelStore(tmp_path / "handbag")
    prof = store.create_profile(name="Luxury Handbags", description="Non-watch canary")
    root_id = store.get_profile_tree(prof["id"])["root"]["id"]
    store.upsert_attribute(prof["id"], {"nodeId": root_id, "code": "category", "label": "品类", "valueType": "enum", "groupingConfig": {"archetype": "route"}})
    bag_node = store.create_tree_node(
        prof["id"],
        parent_node_id=root_id,
        name="手提包",
        route_attr_code="category",
        new_group_canonical_name="手提包",
    )
    bid = bag_node["id"]
    store.upsert_attribute(prof["id"], {"nodeId": bid, "code": "brand", "label": "品牌", "valueType": "text", "groupingConfig": {"archetype": "entity"}})
    store.upsert_attribute(prof["id"], {"nodeId": bid, "code": "product_line", "label": "包款系列", "valueType": "text", "scopeAttrCodes": ["brand"], "groupingConfig": {"archetype": "entity"}})
    store.upsert_attribute(prof["id"], {"nodeId": bid, "code": "bag_width_cm", "label": "包宽", "valueType": "numeric", "parseConfig": {"targetUnit": "cm", "unitConversions": {"cm": 1, "mm": 0.1}}, "groupingConfig": {"archetype": "measure"}})
    store.upsert_attribute(prof["id"], {"nodeId": bid, "code": "leather_material", "label": "皮质", "valueType": "composite", "groupingConfig": {"archetype": "composite", "excludeFacets": ["color"]}})

    store.update_settings({"defaultModel": {"baseUrl": "http://mock/v1", "model": "primary-9b"}, "engineMode": "v3"})
    client = ModelClient(store.get_settings(include_secrets=True), transport=_build_deterministic_mock_transport())
    out = await run_batch_v3(
        store=store,
        model_client=client,
        profile=store.get_profile(prof["id"]),
        records=[
            {"recordId": "b1", "text": "Louis Vuitton Neverfull 棕色牛皮 310mm 手提包"},
            {"recordId": "b2", "text": "路易威登 Neverfull 31cm 棕色牛皮 手提包"},
            {"recordId": "b3", "text": "LV 零钱包 钥匙扣"},
        ],
        persist_result=True,
    )
    by_rec = {r["recordId"]: r for r in out["results"]}
    assert len(by_rec["b1"]["matchedNodePath"]) == 2
    assert len(by_rec["b2"]["matchedNodePath"]) == 2
    assert len(by_rec["b3"]["matchedNodePath"]) == 1  # wallet rejected cleanly!
    # Brand unified Louis Vuitton + 路易威登, width unified 310mm + 31cm -> 31cm, material stripped color -> 牛皮
    assert by_rec["b1"]["attributes"]["brand"]["value"] == by_rec["b2"]["attributes"]["brand"]["value"] == "路易威登"
    assert by_rec["b1"]["attributes"]["bag_width_cm"]["value"] == by_rec["b2"]["attributes"]["bag_width_cm"]["value"] == "31cm"
    assert by_rec["b1"]["attributes"]["leather_material"]["value"] == "牛皮"


def test_pillow_roi_crop_sharpness_and_white_balance():
    """Verify pure-Pillow ROI cropping, min_px guard, sharpness metric, and Gray-World white balance."""
    img = Image.new("RGB", (400, 400), (240, 200, 150))  # warm yellow cast
    draw = ImageDraw.Draw(img)
    draw.rectangle([100, 100, 300, 300], fill=(180, 150, 110), outline=(10, 10, 10), width=5)
    assert compute_sharpness_score(img) > 10.0

    crop, meta = crop_normalized_bbox(img, [250, 250, 750, 750], min_px=40)
    assert crop is not None and meta["valid"] is True and meta["nativeWidth"] == 200

    tiny, tiny_meta = crop_normalized_bbox(img, [100, 100, 120, 120], min_px=40)
    assert tiny is None and tiny_meta["reason"] == "roi_too_small"

    wb_img, wb_meta = apply_gray_world_white_balance(crop)
    assert wb_meta["wbShift"] > 0.05
    assert wb_img.size == crop.size
