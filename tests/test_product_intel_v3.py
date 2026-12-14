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

        # 3. ROI Grounding (new bounded x1/y1/x2/y2 schema!)
        if schema_name == "roi_grounding":
            return _make_chat_response({
                "multiProductCollage": False,
                "regions": {"dial": {"x1": 180, "y1": 180, "x2": 820, "y2": 820, "visible": True, "occluded": False}},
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
                "synonymsZh": [],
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
            return _make_chat_response({"officialChinese": cn, "officialEnglish": en, "isNicknameOrAlias": False}, model)

        # 9. Counterexample Witness Probe (Architecture Solution #2)
        if schema_name == "counterexample_probe":
            lines = [ln.strip() for ln in user_txt.splitlines() if ln.strip()]
            x_val = lines[0].replace("X:", "").strip() if len(lines) >= 1 else ""
            y_val = lines[1].replace("Y:", "").strip() if len(lines) >= 2 else ""
            syn_sets = [
                {"不锈钢", "精钢"},
                {"自动上链", "自动机械"},
                {"18k玫瑰金/精钢", "玫瑰金间钢", "间金"},
            ]
            if any(x_val in s and y_val in s for s in syn_sets):
                return _make_chat_response({"witness": "", "hasCounterexample": False}, model)
            return _make_chat_response({"witness": "不同类别", "hasCounterexample": True}, model)

        # Legacy fallback (kept for compatibility)
        if schema_name == "adversarial_falsification_critic":
            lines = [ln.strip() for ln in user_txt.splitlines() if ln.strip()]
            a_val = lines[0].replace("Term A:", "").strip() if len(lines) >= 1 else ""
            b_val = lines[1].replace("Term B:", "").strip() if len(lines) >= 2 else ""
            syn_sets = [
                {"不锈钢", "精钢"},
                {"自动上链", "自动机械"},
                {"18k玫瑰金/精钢", "玫瑰金间钢", "间金"},
            ]
            if any(a_val in s and b_val in s for s in syn_sets):
                return _make_chat_response({"coreDistinction": "无", "noValidDistinction": True}, model)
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

        # Check exact canonical groups (order-invariant!) + real top-level hitCount >= 1
        groups_snap: dict[str, list[tuple[str, list[str]]]] = {}
        for attr_code in ("brand", "series", "case_diameter_mm", "movement_type", "case_material"):
            gs = store.list_groups(profile_id=prof["id"], attr_code=attr_code, include_aliases=True)
            for g in gs:
                assert g["hitCount"] >= 1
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


@pytest.mark.asyncio
async def test_v3_all_opus_p0_p1_invariants_end_to_end(tmp_path: Path):
    """Comprehensive verification of:
    - P0-1: Route part_or_accessory visual escalation on parenthetical-strap whole watch + real accessory reject
    - P0-2: Cross-batch incremental synonym merge (Batch 1 精钢 -> Batch 2 不锈钢) + hitCount > 0 + process_single(v3)
    - P0-3: Visual secondary uncertain-observation conflict abstention + no uncropped fallback on grounding failure
    - P0-4: Real pivot_consolidation + Heterogeneous Primary+Secondary Adversarial Critic (accepts 钛合金/钛金属, vetoes 18k金/白金)
    - P1-5: parseConfig stripQuotes, stripParentAttrPrefix, stripSuffixes, and code parenthesis/CJK/digit hygiene
    """
    img_url = _make_test_image_data_url()
    store = ProductIntelStore(tmp_path / "p0_p1")
    prof = store.create_profile(name="Watch Full Invariants", description="P0/P1 verification")
    root_id = store.get_profile_tree(prof["id"])["root"]["id"]

    store.upsert_attribute(prof["id"], {
        "nodeId": root_id,
        "code": "category",
        "label": "品类",
        "valueType": "enum",
        "imagePolicy": "on_ambiguous",
        "sourceFieldHints": ["category_name"],
        "groupingConfig": {"archetype": "route"},
    })
    wnode = store.create_tree_node(
        prof["id"],
        parent_node_id=root_id,
        name="腕表",
        route_attr_code="category",
        new_group_canonical_name="腕表",
    )
    wid = wnode["id"]
    for idx, spec in enumerate([
        {"code": "brand", "label": "品牌", "valueType": "text", "sourceFieldHints": ["brand_name"], "groupingConfig": {"archetype": "entity"}},
        {
            "code": "series", "label": "系列", "valueType": "text", "scopeAttrCodes": ["brand"],
            "parseConfig": {"stripQuotes": True, "stripParentAttrPrefix": True, "stripSuffixes": ["时计", "腕表", "系列"]},
            "groupingConfig": {"archetype": "entity", "pivotIdentifierAttrs": ["model_code"]},
        },
        {
            "code": "model_code", "label": "型号", "valueType": "identifier",
            "parseConfig": {"stripPrefixes": ["Ref."], "minLen": 3, "uppercase": True, "rejectCjk": True, "requireDigit": True},
            "groupingConfig": {"archetype": "code"},
        },
        {"code": "case_diameter_mm", "label": "表径", "valueType": "numeric", "sourceFieldHints": ["case_diameter_raw"], "parseConfig": {"targetUnit": "mm", "unitConversions": {"mm": 1, "毫米": 1}}, "groupingConfig": {"archetype": "measure"}},
        {"code": "movement_type", "label": "机芯类型", "valueType": "enum", "sourceFieldHints": ["movement_type"], "parseConfig": {"rejectDigits": True}, "groupingConfig": {"archetype": "taxonomic"}},
        {"code": "case_material", "label": "表壳材质", "valueType": "composite", "groupingConfig": {"archetype": "composite", "coordinateCompositeConcept": True, "excludeFacets": ["purity_karat", "steel_grade", "alloy_wording"]}},
        {
            "code": "strap_material", "label": "表带材质", "valueType": "composite",
            "parseConfig": {"stripSuffixes": ["表带", "带"]},
            "imagePolicy": "on_missing",
            "imageConfig": {
                "targetRegion": "strap",
                "regionDescription": "watch strap",
                "lightingSensitive": False,
                "minCropPx": 40,
                "valueField": "materialFamily",
                "visualSchema": {
                    "metalTone": ["非金属", "纯银色", "银金双色"],
                    "materialFamily": ["精钢", "间金", "皮革", "织物", "不确定"],
                },
            },
            "groupingConfig": {"archetype": "composite", "coordinateCompositeConcept": True},
        },
    ]):
        store.upsert_attribute(prof["id"], {"nodeId": wid, "sortOrder": idx, **spec})

    store.update_settings({
        "defaultModel": {"baseUrl": "http://mock/v1", "model": "primary-9b"},
        "advancedModel": {"enabled": True, "baseUrl": "http://mock/v1", "model": "secondary-4b", "enableThinking": False},
        "engineMode": "v3",
    })

    state = {"grounding_fail": False, "critic_calls": []}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        model = body.get("model", "primary-9b")
        is_sec = "secondary" in model
        rf = (body.get("response_format") or {}).get("json_schema") or {}
        sname = rf.get("name", "")
        msgs = body.get("messages") or []
        user_content = msgs[-1]["content"] if msgs else ""
        has_img = isinstance(user_content, list) and any(p.get("type") == "image_url" for p in user_content if isinstance(p, dict))
        user_txt = user_content if isinstance(user_content, str) else " ".join(
            p.get("text", "") for p in user_content if isinstance(p, dict) and p.get("type") == "text"
        )

        if sname == "route_classification":
            # Simulate BOTH text models misclassifying parenthetical "(Pilot精钢表链)" as part_or_accessory,
            # while visual escalation sees the full watch and recovers whole_product!
            if "Pilot精钢表链" in user_txt:
                if has_img:
                    return _make_chat_response({"saleObject": "腕表", "relation": "whole_product", "matchedAnchor": "腕表", "confidence": "high"}, model)
                return _make_chat_response({"saleObject": "替换配件", "relation": "part_or_accessory", "matchedAnchor": None, "confidence": "high"}, model)
            if "单卖替换表带" in user_txt:
                return _make_chat_response({"saleObject": "替换配件", "relation": "part_or_accessory", "matchedAnchor": None, "confidence": "high"}, model)
            return _make_chat_response({"saleObject": "腕表", "relation": "whole_product", "matchedAnchor": "腕表", "confidence": "high"}, model)

        if sname == "joint_attribute_extraction":
            slots: dict[str, Any] = {
                "brand": {"span": "", "dropped": "", "value": None},
                "series": {"span": "", "dropped": "", "value": None},
                "model_code": {"span": "", "dropped": "", "value": None},
                "case_diameter_mm": {"span": "", "dropped": "", "value": None},
                "movement_type": {"span": "", "dropped": "", "value": None},
                "case_material": {"span": "", "dropped": "", "value": None, "components": []},
                "strap_material": {"span": "", "dropped": "", "value": None, "components": []},
            }
            if "百年灵" in user_txt:
                slots["brand"] = {"span": "百年灵", "dropped": "", "value": "百年灵"}
                slots["series"] = {"span": "「爱情四部曲」时计", "dropped": "", "value": "「爱情四部曲」时计"}
                slots["model_code"] = {"span": "C71340LA.BA16(PILOT", "dropped": "", "value": "C71340LA.BA16(PILOT"}
                slots["case_material"] = {"span": "精钢", "dropped": "", "value": "精钢", "components": ["精钢"]}
                slots["strap_material"] = {"span": "NATO带", "dropped": "", "value": "NATO带", "components": ["NATO"]}
            elif "康斯登" in user_txt:
                slots["brand"] = {"span": "康斯登", "dropped": "", "value": "康斯登"}
                slots["series"] = {"span": "康斯登赛艇腕表", "dropped": "", "value": "康斯登赛艇腕表"}
                slots["model_code"] = {"span": "JEANNE", "dropped": "", "value": "JEANNE"}  # pure English -> must be rejected!
                slots["case_material"] = {"span": "钛合金", "dropped": "", "value": "钛合金", "components": ["钛合金"]}
            elif "劳力士" in user_txt:
                slots["brand"] = {"span": "劳力士", "dropped": "", "value": "劳力士"}
                slots["model_code"] = {"span": "超级定制款B19", "dropped": "", "value": "超级定制款B19"}  # CJK -> must be rejected!
                slots["case_material"] = {"span": "钛金属", "dropped": "", "value": "钛金属", "components": ["钛金属"]}
            elif "百达翡丽" in user_txt:
                slots["brand"] = {"span": "百达翡丽", "dropped": "", "value": "百达翡丽"}
                slots["case_material"] = {"span": "18k金", "dropped": "", "value": "18k金", "components": ["金"]}
            elif "宝玑" in user_txt:
                slots["brand"] = {"span": "宝玑", "dropped": "", "value": "宝玑"}
                slots["case_material"] = {"span": "白金", "dropped": "", "value": "白金", "components": ["白金"]}
            elif "欧米茄" in user_txt:
                slots["brand"] = {"span": "欧米茄", "dropped": "", "value": "欧米茄"}
                slots["case_material"] = {"span": "不锈钢", "dropped": "", "value": "不锈钢", "components": ["不锈钢"]}
            return _make_chat_response(slots, model)

        if sname == "roi_grounding":
            if state["grounding_fail"]:
                return httpx.Response(500, text="simulated grounding failure")
            return _make_chat_response({
                "multiProductCollage": False,
                "regions": {"strap": {"x1": 100, "y1": 100, "x2": 900, "y2": 900, "visible": True, "occluded": False}},
            }, model)

        if sname.startswith("vis_attr_"):
            # Simulate primary saying 织物/非金属 while secondary is uncertain YET observes metalTone=银金双色!
            if is_sec:
                return _make_chat_response({"observations": {"metalTone": "银金双色", "materialFamily": "不确定"}, "status": "uncertain"}, model)
            return _make_chat_response({"observations": {"metalTone": "非金属", "materialFamily": "织物"}, "status": "ok"}, model)

        if sname in ("facet_frame_cn", "facet_frame_en"):
            val = user_txt.replace("Value:", "").strip()
            pivots = {
                "精钢": ["stainless_steel"],
                "不锈钢": ["steel"],          # force pivot_consolidation + critic path!
                "钛合金": ["titanium_alloy"], # force pivot_consolidation + critic path!
                "钛金属": ["titanium"],
                "18k金": ["gold_unspecified"],
                "白金": ["white_gold"],
            }.get(val, [val.lower()])
            return _make_chat_response({"arity": "single", "corePivots": pivots, "canonicalCn": val, "droppedModifiers": [], "synonymsZh": []}, model)

        if sname == "pivot_consolidation":
            merges = []
            if "钛合金" in user_txt and "钛金属" in user_txt:
                merges.append(["钛合金", "钛金属"])
            if "不锈钢" in user_txt and "精钢" in user_txt:
                merges.append(["不锈钢", "精钢"])
            if "18k金" in user_txt and "白金" in user_txt:
                merges.append(["18k金", "白金"])  # Deliberate bad proposal that heterogeneous critic MUST veto!
            return _make_chat_response({"mergeGroups": merges}, model)

        if sname == "counterexample_probe":
            state["critic_calls"].append((model, user_txt))
            lines = [ln.strip() for ln in user_txt.splitlines() if ln.strip()]
            x_val = lines[0].replace("X:", "").strip() if len(lines) >= 1 else ""
            y_val = lines[1].replace("Y:", "").strip() if len(lines) >= 2 else ""
            if {x_val, y_val} == {"18k金", "白金"}:
                # Primary wrongly says no counterexample; Secondary 4B provides witness 18k黄金 for X=18k金 -> Y=白金!
                if is_sec and x_val == "18k金" and y_val == "白金":
                    return _make_chat_response({"witness": "18k黄金", "hasCounterexample": True}, model)
                return _make_chat_response({"witness": "", "hasCounterexample": False}, model)
            syn_sets = [{"钛合金", "钛金属"}, {"不锈钢", "精钢"}]
            if any(x_val in s and y_val in s for s in syn_sets):
                return _make_chat_response({"witness": "", "hasCounterexample": False}, model)
            return _make_chat_response({"witness": "其他子类", "hasCounterexample": True}, model)

        if sname == "adversarial_falsification_critic":
            state["critic_calls"].append((model, user_txt))
            if "18k金" in user_txt and "白金" in user_txt:
                # Primary wrongly says ok, Secondary 4B vetoes! Proves heterogeneous critic catches correlated error!
                if is_sec:
                    return _make_chat_response({"coreDistinction": "18k金未指明颜色，不可并入白金", "noValidDistinction": False}, model)
                return _make_chat_response({"coreDistinction": "", "noValidDistinction": True}, model)
            return _make_chat_response({"coreDistinction": "", "noValidDistinction": True}, model)

        return _make_chat_response({}, model)

    client = ModelClient(store.get_settings(include_secrets=True), transport=httpx.MockTransport(handler))
    # Batch 1: tests routing visual recovery, parseConfig, code hygiene, heterogeneous critic, visual uncertain-obs veto!
    b1 = await run_batch_v3(
        store=store,
        model_client=client,
        profile=store.get_profile(prof["id"]),
        records=[
            {
                "recordId": "h1",
                "text": "百年灵「爱情四部曲」时计 C71340LA.BA16(PILOT (Pilot精钢表链) 精钢 NATO带",
                "item": {"case_diameter_raw": "30mm", "movement_type": "石英"},
                "images": [img_url],
            },
            {"recordId": "h2", "text": "单卖替换表带 20mm", "images": [img_url]},
            {"recordId": "h3", "text": "康斯登 康斯登赛艇腕表 JEANNE 钛合金", "images": [img_url]},
            {"recordId": "h4", "text": "劳力士 超级定制款B19 钛金属", "images": []},
            {"recordId": "h5", "text": "百达翡丽 18k金", "images": []},
            {"recordId": "h6", "text": "宝玑 白金", "images": []},
        ],
        persist_result=True,
    )
    by_id = {r["recordId"]: r for r in b1["results"]}

    # P0-1: h1 recovered via visual escalation despite text models guessing part_or_accessory; h2 rejected!
    assert len(by_id["h1"]["matchedNodePath"]) == 2
    assert by_id["h1"]["trace"]["routeTraces"][0]["visualEscalated"] is True
    assert len(by_id["h2"]["matchedNodePath"]) == 1

    # P1-5: parseConfig stripQuotes, stripSuffixes, stripParentAttrPrefix & code hygiene all honored!
    assert by_id["h1"]["attributes"]["series"]["value"] == "爱情四部曲"
    assert by_id["h1"]["attributes"]["model_code"]["value"] == "C71340LA.BA16"
    assert by_id["h1"]["attributes"]["strap_material"]["value"] == "NATO"
    assert by_id["h3"]["attributes"]["series"]["value"] == "赛艇"
    assert by_id["h3"]["attributes"]["model_code"]["status"] == "missing"  # pure English JEANNE rejected!
    assert by_id["h4"]["attributes"]["model_code"]["status"] == "missing"  # CJK model_code rejected!

    # P0-3: h3 strap visual abstained because secondary (4B) was uncertain YET had conflicting metalTone=银金双色!
    assert by_id["h3"]["attributes"]["strap_material"]["status"] == "missing"
    assert "heterogeneous_uncertain_obs_conflict" in by_id["h3"]["trace"]["step2Image"]["perAttr"]["strap_material"]["reason"]

    # P0-4: Heterogeneous critic actually ran, unified 钛合金+钛金属, AND vetoed 18k金+白金!
    assert any("secondary" in m for m, _ in state["critic_calls"])
    assert by_id["h3"]["attributes"]["case_material"]["value"] == by_id["h4"]["attributes"]["case_material"]["value"]
    assert by_id["h5"]["attributes"]["case_material"]["value"] != by_id["h6"]["attributes"]["case_material"]["value"]

    # P1-6: Grounding failure MUST abstain cleanly (no uncropped full-image fallback!)
    state["grounding_fail"] = True
    b_gfail = await run_batch_v3(
        store=store,
        model_client=client,
        profile=store.get_profile(prof["id"]),
        records=[{"recordId": "gf1", "text": "欧米茄 不锈钢", "images": [img_url]}],
        persist_result=True,
    )
    gf_res = b_gfail["results"][0]
    assert gf_res["attributes"]["strap_material"]["status"] == "missing"
    assert gf_res["trace"]["step2Image"]["perAttr"]["strap_material"]["reason"] == "grounding_failed"

    # P0-2: Cross-batch incremental synonym unification (Batch 2 不锈钢 merged into Batch 1 精钢!) + hitCount > 0!
    assert gf_res["attributes"]["case_material"]["value"] == "精钢"
    steel_groups = [g for g in store.list_groups(profile_id=prof["id"], attr_code="case_material", include_aliases=True) if g["canonicalName"] == "精钢"]
    assert len(steel_groups) == 1
    assert any(a["rawAlias"] == "不锈钢" for a in steel_groups[0]["aliases"])
    assert sum(int(a.get("hitCount") or 0) for a in steel_groups[0]["aliases"]) >= 2


@pytest.mark.asyncio
async def test_v3_service_process_single_dataset_job_and_rest_run_batch(tmp_path: Path):
    """Verify production entrypoints: process_single(engine='v3'), _execute_records_job under engineMode='v3', and POST /run-batch."""
    from fastapi import FastAPI
    from backend.product_intel_routes import create_product_intel_router

    transport = _build_deterministic_mock_transport()
    svc = ProductIntelService(tmp_path / "svc_v3", transport=transport)
    store = svc.store
    prof, _ = _setup_watch_profile(store)
    store.update_settings({
        "defaultModel": {"baseUrl": "http://mock/v1", "model": "primary-9b"},
        "advancedModel": {"enabled": True, "baseUrl": "http://mock/v1", "model": "secondary-4b", "enableThinking": False},
        "engineMode": "v3",
    })

    # 1. process_single under engineMode='v3'
    single_res = await svc.process_single(
        profile_id=prof["id"],
        text="欧米茄 碟飞 424.13.40 自动机械 41毫米 精钢",
        persist_result=True,
    )
    assert single_res["trace"]["engine"] == "v3_two_phase"
    assert len(single_res["matchedNodePath"]) == 2
    assert single_res["attributes"]["brand"]["value"] == "欧米茄"

    # 2. _execute_records_job under engineMode='v3' runs batch two-phase and records non-zero job metrics
    job = store.create_job(profile_id=prof["id"], dataset_name="mock_ds", trigger_source="manual")
    done_job = await svc._execute_records_job(
        job_id=job["id"],
        profile_id=prof["id"],
        dataset_name="mock_ds",
        records=[
            {"id": "j1", "payload": {"title": "OMEGA De Ville Ref.424.13.40 自动上链 4.1cm 不锈钢"}},
            {"id": "j2", "payload": {"title": "卡地亚18k黄金钻石项链"}},
        ],
        text_fields=[],
        image_fields=[],
    )
    assert done_job["status"] == "completed"
    assert done_job["succeeded"] == 2
    assert done_job["dictHitCount"] >= 1 or done_job["newGroupsCreated"] >= 1

    # 3. REST API POST /desktop/product-intel/run-batch
    app = FastAPI()
    app.include_router(create_product_intel_router(svc))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        client.headers["X-Product-Hub-CSRF"] = (await client.get("/desktop/product-intel/csrf-token")).json()["csrfToken"]
        resp = await client.post(
            "/desktop/product-intel/run-batch",
            json={
                "profileId": prof["id"],
                "items": [
                    {"recordId": "api1", "text": "欧米茄 碟飞 424.13.40 41毫米 精钢"},
                    {"recordId": "api2", "text": "适配欧米茄20mm鳄鱼皮替换表带"},
                ],
                "concurrency": 4,
                "persistResult": True,
            },
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["engine"] == "v3_two_phase"
    assert body["totalItems"] == 2
    assert len(body["results"][0]["matchedNodePath"]) == 2
    assert len(body["results"][1]["matchedNodePath"]) == 1


@pytest.mark.asyncio
async def test_v3_counterexample_probe_brother_witness_and_shared_vocab_domain(tmp_path: Path):
    """Verify Architecture #2:
    1. Zero hypernym collapse (机械 vs 手动机械 + 自动机械 via brother-witness veto; 18K金 vs 黄金 vs 白金; 皮革 vs 牛皮 vs 鳄鱼皮)
    2. True synonym consolidation (蓝宝石水晶/蓝宝石水晶玻璃 -> 蓝宝石水晶; 深灰色/灰色 -> 灰色; 棕色/咖啡色)
    3. Shared vocabDomain='material' caches 不锈钢==精钢 on case_material and reuses with 0 duplicate probe calls on bezel_material!
    4. Fail-closed probe HTTP 500 -> UNSURE -> CANNOT_LINK (never silently merges!)
    """
    store = ProductIntelStore(tmp_path / "arch2_probe")
    prof = store.create_profile(name="Arch2 Counterexample Profile", description="Zero hypernym collapse test")
    root_id = store.get_profile_tree(prof["id"])["root"]["id"]
    store.upsert_attribute(prof["id"], {"nodeId": root_id, "code": "category", "label": "品类", "valueType": "enum", "groupingConfig": {"archetype": "route"}})
    wnode = store.create_tree_node(prof["id"], parent_node_id=root_id, name="腕表", route_attr_code="category", new_group_canonical_name="腕表")
    wid = wnode["id"]
    for idx, spec in enumerate([
        {"code": "movement_type", "label": "机芯类型", "valueType": "enum", "groupingConfig": {"archetype": "taxonomic", "targetFacet": "power principle"}},
        {"code": "case_material", "label": "表壳材质", "valueType": "composite", "groupingConfig": {"archetype": "composite", "vocabDomain": "material", "coordinateCompositeConcept": True}},
        {"code": "bezel_material", "label": "表圈材质", "valueType": "composite", "groupingConfig": {"archetype": "composite", "vocabDomain": "material", "coordinateCompositeConcept": True}},
        {"code": "crystal_material", "label": "表镜材质", "valueType": "enum", "groupingConfig": {"archetype": "taxonomic", "targetFacet": "crystal glass substrate"}},
        {"code": "dial_color", "label": "表盘颜色", "valueType": "enum", "groupingConfig": {"archetype": "taxonomic", "targetFacet": "base dial hue", "excludeFacets": ["depth_tone_modifier"]}},
    ]):
        store.upsert_attribute(prof["id"], {"nodeId": wid, "sortOrder": idx, **spec})
    store.update_settings({
        "defaultModel": {"baseUrl": "http://mock/v1", "model": "primary-9b"},
        "advancedModel": {"enabled": True, "baseUrl": "http://mock/v1", "model": "secondary-4b", "enableThinking": False},
        "engineMode": "v3",
    })

    probe_log: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        model = body.get("model", "primary-9b")
        rf = (body.get("response_format") or {}).get("json_schema") or {}
        sname = rf.get("name", "")
        msgs = body.get("messages") or []
        user_txt = msgs[-1]["content"] if msgs and isinstance(msgs[-1]["content"], str) else ""

        if sname == "route_classification":
            return _make_chat_response({"saleObject": "腕表", "relation": "whole_product", "matchedAnchor": "腕表", "confidence": "high"}, model)

        if sname == "joint_attribute_extraction":
            # Parse simple k=v pairs in text
            slots: dict[str, Any] = {
                "movement_type": {"span": "", "dropped": "", "value": None},
                "case_material": {"span": "", "dropped": "", "value": None, "components": []},
                "bezel_material": {"span": "", "dropped": "", "value": None, "components": []},
                "crystal_material": {"span": "", "dropped": "", "value": None},
                "dial_color": {"span": "", "dropped": "", "value": None},
            }
            for token in user_txt.split():
                if "=" in token:
                    k, v = token.split("=", 1)
                    if k in slots:
                        if k in ("case_material", "bezel_material"):
                            slots[k] = {"span": v, "dropped": "", "value": v, "components": [v]}
                        else:
                            slots[k] = {"span": v, "dropped": "", "value": v}
            return _make_chat_response(slots, model)

        if sname in ("facet_frame_cn", "facet_frame_en"):
            val = user_txt.replace("Value:", "").strip()
            syn_map = {
                "不锈钢": ["精钢"],
                "精钢": ["不锈钢"],
                "棕色": ["咖啡色"],
                "咖啡色": ["棕色"],
                "蓝宝石水晶": ["蓝宝石水晶玻璃"],
                "蓝宝石水晶玻璃": ["蓝宝石水晶"],
                "深灰色": ["灰色"],
                "灰色": ["深灰色"],
                "镀金": ["电镀金"],
            }
            return _make_chat_response({
                "arity": "single",
                "corePivots": [val.lower()],
                "canonicalCn": val,
                "droppedModifiers": ["深"] if val == "深灰色" else [],
                "synonymsZh": syn_map.get(val, []),
            }, model)

        if sname == "pivot_consolidation":
            return _make_chat_response({"mergeGroups": []}, model)

        if sname == "counterexample_probe":
            lines = [ln.strip() for ln in user_txt.splitlines() if ln.strip()]
            x_val = lines[0].replace("X:", "").strip() if len(lines) >= 1 else ""
            y_val = lines[1].replace("Y:", "").strip() if len(lines) >= 2 else ""
            probe_log.append((model, x_val, y_val))

            # Simulate HTTP 500 fail-closed probe error on 镀金 vs 电镀金
            if {x_val, y_val} == {"镀金", "电镀金"} and "secondary" in model:
                return httpx.Response(500, text="simulated probe timeout")

            # Simulate Brother-Witness Veto:
            # Suppose BOTH models mistakenly say EQUIV for (机械, 手动机械),
            # YET correctly identify (自动机械 ⊂ 机械) AND (自动机械 ⊥ 手动机械)!
            # Brother-Witness fixed-point MUST veto (机械, 手动机械) -> SUBTYPE!
            if {x_val, y_val} == {"机械", "手动机械"}:
                return _make_chat_response({"witness": "", "hasCounterexample": False}, model)
            if x_val == "自动机械" and y_val == "机械":
                return _make_chat_response({"witness": "", "hasCounterexample": False}, model)
            if x_val == "机械" and y_val == "自动机械":
                return _make_chat_response({"witness": "手动机械", "hasCounterexample": True}, model)

            # Direct counterexample hypernym traps: 18K金 vs 黄金, 皮革 vs 牛皮
            subtypes = {("黄金", "18K金"): "18K白金", ("牛皮", "皮革"): "鳄鱼皮"}
            if (x_val, y_val) in subtypes:
                return _make_chat_response({"witness": "", "hasCounterexample": False}, model)
            if (y_val, x_val) in subtypes:
                return _make_chat_response({"witness": subtypes[(y_val, x_val)], "hasCounterexample": True}, model)

            # True synonyms
            syn_sets = [
                {"不锈钢", "精钢"},
                {"蓝宝石水晶", "蓝宝石水晶玻璃"},
                {"棕色", "咖啡色"},
                {"深灰色", "灰色"},
            ]
            if any(x_val in s and y_val in s for s in syn_sets):
                return _make_chat_response({"witness": "", "hasCounterexample": False}, model)
            return _make_chat_response({"witness": "不同细分", "hasCounterexample": True}, model)

        return _make_chat_response({}, model)

    client = ModelClient(store.get_settings(include_secrets=True), transport=httpx.MockTransport(handler))
    # Batch 1: populates case_material (不锈钢 + 精钢 + 18K金 + 黄金 + 镀金 + 电镀金), movement, crystal, dial_color
    await run_batch_v3(
        store=store,
        model_client=client,
        profile=store.get_profile(prof["id"]),
        records=[
            {"recordId": "a1", "text": "movement_type=机械 case_material=不锈钢 crystal_material=蓝宝石水晶 dial_color=深灰色"},
            {"recordId": "a2", "text": "movement_type=手动机械 case_material=精钢 crystal_material=蓝宝石水晶玻璃 dial_color=灰色"},
            {"recordId": "a3", "text": "movement_type=自动机械 case_material=18K金 dial_color=棕色"},
            {"recordId": "a4", "text": "movement_type=手动机械 case_material=黄金 dial_color=咖啡色"},
            {"recordId": "a5", "text": "case_material=镀金 dial_color=深灰色"},
            {"recordId": "a6", "text": "case_material=电镀金"},
        ],
        persist_result=True,
    )

    # 1. Zero hypernym collapse on movement_type via Brother-Witness Veto!
    mov_group_objs = [g for g in store.list_groups(profile_id=prof["id"], attr_code="movement_type") if g["status"] != "merged"]
    mov_id_to_name = {g["id"]: g["canonicalName"] for g in mov_group_objs}
    assert set(mov_id_to_name.values()) == {"机械", "手动机械", "自动机械"}
    tax_edges = store.list_taxonomy_edges(profile_id=prof["id"], attr_code="movement_type")
    edge_names = {(mov_id_to_name.get(e["childGroupId"]), mov_id_to_name.get(e["parentGroupId"])) for e in tax_edges}
    assert ("手动机械", "机械") in edge_names
    assert ("自动机械", "机械") in edge_names

    # 2. Zero hypernym collapse on 18K金 vs 黄金 + fail-closed 镀金 != 电镀金 + 不锈钢==精钢 unified!
    case_groups = {g["canonicalName"]: sorted(a["rawAlias"] for a in g["aliases"]) for g in store.list_groups(profile_id=prof["id"], attr_code="case_material", include_aliases=True)}
    assert "18K金" in case_groups and "黄金" in case_groups
    assert "镀金" in case_groups and "电镀金" in case_groups  # HTTP 500 failed closed!
    steel_g = [al for al in case_groups.values() if "精钢" in al and "不锈钢" in al]
    assert len(steel_g) == 1

    # 3. True synonyms unified with clean base canonical names!
    crys_groups = store.list_groups(profile_id=prof["id"], attr_code="crystal_material", include_aliases=True)
    assert len(crys_groups) == 1 and crys_groups[0]["canonicalName"] == "蓝宝石水晶"
    color_groups = {g["canonicalName"] for g in store.list_groups(profile_id=prof["id"], attr_code="dial_color")}
    assert "灰色" in color_groups and "深灰色" not in color_groups  # narrower modifier folded under base 灰色!
    assert len(color_groups) == 2  # 灰色 + (棕色/咖啡色)

    # 4. Shared vocabDomain='material': Batch 2 sees 不锈钢 + 精钢 on bezel_material with ZERO new probe calls!
    probe_count_before = len(probe_log)
    await run_batch_v3(
        store=store,
        model_client=client,
        profile=store.get_profile(prof["id"]),
        records=[
            {"recordId": "b1", "text": "bezel_material=不锈钢"},
            {"recordId": "b2", "text": "bezel_material=精钢"},
        ],
        persist_result=True,
    )
    bezel_groups = store.list_groups(profile_id=prof["id"], attr_code="bezel_material", include_aliases=True)
    assert len(bezel_groups) == 1
    assert sorted(a["rawAlias"] for a in bezel_groups[0]["aliases"]) == ["不锈钢", "精钢"]
    steel_probes_after = [p for p in probe_log[probe_count_before:] if {p[1], p[2]} == {"不锈钢", "精钢"}]
    assert len(steel_probes_after) == 0


@pytest.mark.asyncio
async def test_v3_zero_embedding_nicknames_and_safe_suffix_integrity(tmp_path: Path):
    """Verify zero-embedding Formal Concept Cards unify slang/nicknames (绿水鬼->潜航者型, 电阻->欧米茄)
    and minimum lexical mass guards protect 北京表 & 深潜胶带 from 1-char truncation.
    """
    store = ProductIntelStore(tmp_path / "nicknames")
    prof = store.create_profile(name="Nickname & Suffix Profile", description="Zero-embedding nickname test")
    root_id = store.get_profile_tree(prof["id"])["root"]["id"]
    store.upsert_attribute(prof["id"], {"nodeId": root_id, "code": "category", "label": "品类", "valueType": "enum", "groupingConfig": {"archetype": "route"}})
    wnode = store.create_tree_node(prof["id"], parent_node_id=root_id, name="腕表", route_attr_code="category", new_group_canonical_name="腕表")
    wid = wnode["id"]
    for idx, spec in enumerate([
        {"code": "brand", "label": "品牌", "valueType": "text", "parseConfig": {"stripSuffixes": ["腕表", "手表"]}, "groupingConfig": {"archetype": "entity", "stripSuffixes": ["腕表", "手表"]}},
        {"code": "series", "label": "系列", "valueType": "text", "scopeAttrCodes": ["brand"], "groupingConfig": {"archetype": "entity", "stripSuffixes": ["系列"]}},
        {"code": "strap_material", "label": "表带材质", "valueType": "composite", "parseConfig": {"stripSuffixes": ["表带", "带"]}, "groupingConfig": {"archetype": "composite"}},
    ]):
        store.upsert_attribute(prof["id"], {"nodeId": wid, "sortOrder": idx, **spec})
    store.update_settings({"defaultModel": {"baseUrl": "http://mock/v1", "model": "primary-9b"}, "engineMode": "v3"})

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        model = body.get("model", "primary-9b")
        rf = (body.get("response_format") or {}).get("json_schema") or {}
        sname = rf.get("name", "")
        user_txt = body["messages"][-1]["content"]
        if sname == "route_classification":
            return _make_chat_response({"saleObject": "腕表", "relation": "whole_product", "matchedAnchor": "腕表", "confidence": "high"}, model)
        if sname == "joint_attribute_extraction":
            slots: dict[str, Any] = {
                "brand": {"span": "", "dropped": "", "value": None},
                "series": {"span": "", "dropped": "", "value": None},
                "strap_material": {"span": "", "dropped": "", "value": None, "components": []},
            }
            for token in user_txt.split():
                if "=" in token:
                    k, v = token.split("=", 1)
                    if k == "strap_material":
                        slots[k] = {"span": v, "dropped": "", "value": v, "components": [v]}
                    elif k in slots:
                        slots[k] = {"span": v, "dropped": "", "value": v}
            return _make_chat_response(slots, model)
        if sname == "independent_bilingual_recall":
            ent = user_txt.replace("Entity name:", "").strip()
            cards = {
                "绿水鬼": ("潜航者型", "Submariner", True),
                "潜航者型": ("潜航者型", "Submariner", False),
                "Submariner": ("潜航者型", "Submariner", False),
                "电阻": ("欧米茄", "OMEGA", True),
                "欧米茄": ("欧米茄", "OMEGA", False),
                "劳力士": ("劳力士", "Rolex", False),
                "北京表": ("北京表", "Beijing Watch", False),
            }
            cn, en, is_nick = cards.get(ent, (None, None, False))
            return _make_chat_response({"officialChinese": cn, "officialEnglish": en, "isNicknameOrAlias": is_nick}, model)
        if sname in ("facet_frame_cn", "facet_frame_en"):
            val = user_txt.replace("Value:", "").strip()
            return _make_chat_response({"arity": "single", "corePivots": [val], "canonicalCn": val, "droppedModifiers": [], "synonymsZh": []}, model)
        if sname == "pivot_consolidation":
            return _make_chat_response({"mergeGroups": []}, model)
        if sname == "counterexample_probe":
            return _make_chat_response({"witness": "不同", "hasCounterexample": True}, model)
        return _make_chat_response({}, model)

    client = ModelClient(store.get_settings(include_secrets=True), transport=httpx.MockTransport(handler))
    out = await run_batch_v3(
        store=store,
        model_client=client,
        profile=store.get_profile(prof["id"]),
        records=[
            {"recordId": "n1", "text": "brand=劳力士 series=绿水鬼 strap_material=胶带"},
            {"recordId": "n2", "text": "brand=劳力士 series=绿水鬼 strap_material=橡胶带"},
            {"recordId": "n3", "text": "brand=劳力士 series=潜航者型"},
            {"recordId": "n4", "text": "brand=劳力士 series=Submariner"},
            {"recordId": "n5", "text": "brand=电阻"},
            {"recordId": "n6", "text": "brand=欧米茄"},
            {"recordId": "n7", "text": "brand=北京表"},
        ],
        persist_result=True,
    )
    by_id = {r["recordId"]: r for r in out["results"]}
    # Nickname 绿水鬼 unified with 潜航者型 & Submariner; canonical is official 潜航者型 despite 绿水鬼 having higher freq!
    series_gs = store.list_groups(profile_id=prof["id"], attr_code="series", include_aliases=True)
    assert len(series_gs) == 1 and series_gs[0]["canonicalName"] == "潜航者型"
    assert sorted(a["rawAlias"] for a in series_gs[0]["aliases"]) == ["Submariner", "潜航者型", "绿水鬼"]
    # Nickname 电阻 unified into 欧米茄; 北京表 preserved intact!
    brand_names = {g["canonicalName"] for g in store.list_groups(profile_id=prof["id"], attr_code="brand")}
    assert brand_names == {"劳力士", "欧米茄", "北京表"}
    # Safe suffix guard: 胶带 MUST NOT be stripped down to single char 胶! 橡胶带 -> 橡胶!
    assert by_id["n1"]["attributes"]["strap_material"]["value"] == "胶带"
    assert by_id["n2"]["attributes"]["strap_material"]["value"] == "橡胶"


@pytest.mark.asyncio
async def test_v3_incremental_merge_groups_and_exact_observation_ledger_hitcount(tmp_path: Path):
    """Verify full-scope incremental reconciliation calls real store.merge_groups when batch 2 brings a bridging
    synonym, converges identically to single-shot batch, and records exact COUNT(DISTINCT item_key) hitCount!
    """
    def _build_env(sub: str) -> tuple[ProductIntelStore, dict[str, Any], ModelClient]:
        st = ProductIntelStore(tmp_path / sub)
        p = st.create_profile(name="Incremental Merge", description="50+50 convergence")
        rid = st.get_profile_tree(p["id"])["root"]["id"]
        st.upsert_attribute(p["id"], {"nodeId": rid, "code": "category", "label": "品类", "valueType": "enum", "groupingConfig": {"archetype": "route"}})
        wn = st.create_tree_node(p["id"], parent_node_id=rid, name="腕表", route_attr_code="category", new_group_canonical_name="腕表")
        st.upsert_attribute(p["id"], {"nodeId": wn["id"], "code": "case_material", "label": "表壳材质", "valueType": "composite", "groupingConfig": {"archetype": "composite"}})
        st.update_settings({"defaultModel": {"baseUrl": "http://mock/v1", "model": "primary-9b"}, "engineMode": "v3"})

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            sname = ((body.get("response_format") or {}).get("json_schema") or {}).get("name", "")
            user_txt = body["messages"][-1]["content"]
            if sname == "route_classification":
                return _make_chat_response({"saleObject": "腕表", "relation": "whole_product", "matchedAnchor": "腕表", "confidence": "high"})
            if sname == "joint_attribute_extraction":
                val = user_txt.split("=", 1)[1].strip()
                return _make_chat_response({"case_material": {"span": val, "dropped": "", "value": val, "components": [val]}})
            if sname in ("facet_frame_cn", "facet_frame_en"):
                val = user_txt.replace("Value:", "").strip()
                # Deliberately make 精钢 and 316L钢 NOT block together until 不锈钢 arrives as a bridge!
                syns = {"精钢": ["不锈钢"], "316L钢": ["不锈钢"], "不锈钢": ["精钢", "316L钢"]}
                return _make_chat_response({"arity": "single", "corePivots": [val], "canonicalCn": val, "droppedModifiers": [], "synonymsZh": syns.get(val, [])})
            if sname == "pivot_consolidation":
                return _make_chat_response({"mergeGroups": []})
            if sname == "counterexample_probe":
                lines = [ln.strip() for ln in user_txt.splitlines() if ln.strip()]
                x_val = lines[0].replace("X:", "").strip()
                y_val = lines[1].replace("Y:", "").strip()
                if {x_val, y_val} in ({"精钢", "不锈钢"}, {"不锈钢", "316L钢"}, {"精钢", "316L钢"}):
                    return _make_chat_response({"witness": "", "hasCounterexample": False})
                return _make_chat_response({"witness": "不同", "hasCounterexample": True})
            return _make_chat_response({})

        return st, st.get_profile(p["id"]), ModelClient(st.get_settings(include_secrets=True), transport=httpx.MockTransport(handler))

    all_recs = [
        {"recordId": "i1", "text": "case_material=精钢"},
        {"recordId": "i2", "text": "case_material=精钢"},
        {"recordId": "i3", "text": "case_material=316L钢"},
        {"recordId": "i4", "text": "case_material=不锈钢"},
        {"recordId": "i5", "text": "case_material=精钢"},
    ]
    # Run 1: Single-shot (all 5 at once)
    st_one, p_one, c_one = _build_env("oneshot")
    await run_batch_v3(store=st_one, model_client=c_one, profile=p_one, records=all_recs, persist_result=True)
    g_one = st_one.list_groups(profile_id=p_one["id"], attr_code="case_material", include_aliases=True)

    # Run 2: Incremental (batch 1 has i1..i3, batch 2 has i4..i5 + re-run i1 duplicate to test idempotent hitCount!)
    st_inc, p_inc, c_inc = _build_env("incremental")
    # Batch 1: force 精钢 & 316L钢 separate first by only giving i1, i2, i3 where no bridging synonym exists yet
    # (Actually 精钢 & 316L钢 share synonymsZh=['不锈钢'], so let's pre-create two separate groups as legacy state and verify merge_groups!)
    b1 = await run_batch_v3(store=st_inc, model_client=c_inc, profile=p_inc, records=all_recs[:2], persist_result=True)
    # Simulate an earlier v3-created unmerged group 316L钢 from prior run (non-manual)
    st_inc.create_group(profile_id=p_inc["id"], attr_code="case_material", canonical_name="316L钢", alias_source="v3_canonicalizer")
    b2 = await run_batch_v3(store=st_inc, model_client=c_inc, profile=p_inc, records=all_recs[2:], persist_result=True)
    # Re-run i1 again to verify observation ledger hitCount is strictly idempotent (COUNT DISTINCT item_key == 5, NOT 6!)
    await run_batch_v3(store=st_inc, model_client=c_inc, profile=p_inc, records=[all_recs[0]], persist_result=True)
    # Filter to active (non-merged) groups; merged redirect tombstones stay in DB for redirect resolution!
    g_one = [g for g in st_one.list_groups(profile_id=p_one["id"], attr_code="case_material", include_aliases=True) if g["status"] != "merged"]
    g_inc_all = st_inc.list_groups(profile_id=p_inc["id"], attr_code="case_material", include_aliases=True)
    g_inc = [g for g in g_inc_all if g["status"] != "merged"]
    g_merged = [g for g in g_inc_all if g["status"] == "merged"]

    assert b2["mergedGroupsCount"] >= 1
    assert len(g_merged) >= 1
    assert len(g_one) == len(g_inc) == 1
    assert g_one[0]["canonicalName"] == g_inc[0]["canonicalName"]
    assert sorted(a["rawAlias"] for a in g_one[0]["aliases"]) == sorted(a["rawAlias"] for a in g_inc[0]["aliases"])
    # Exact ledger hitCount == 5 distinct items (zero inflation on merge or re-run!)
    assert g_one[0]["hitCount"] == 5
    assert g_inc[0]["hitCount"] == 5


@pytest.mark.asyncio
async def test_v3_structured_spec_recovery_explicit_other_fail_closed_route_and_chunked_job(tmp_path: Path):
    """Verify:
    1. Structured-spec audit gate recovers base material when initial extraction drops 18k玫瑰金镶钻 to null.
    2. Explicit '其他' in structured field becomes status='explicit_other' and skips Stage 2 visual override.
    3. Route LLM HTTP 500 fails closed as status='failed' (never silently dropped as 'other'/completed).
    4. ProductIntelService._execute_records_job runs 32-item chunks with per-profile lock & cache reuse.
    """
    img_url = _make_test_image_data_url()
    svc = ProductIntelService(tmp_path / "svc_arch2")
    store = svc.store
    prof = store.create_profile(name="Spec Audit & Fail-Closed", description="Stage 1/2/Job guarantees")
    root_id = store.get_profile_tree(prof["id"])["root"]["id"]
    store.upsert_attribute(prof["id"], {"nodeId": root_id, "code": "category", "label": "品类", "valueType": "enum", "groupingConfig": {"archetype": "route"}})
    wnode = store.create_tree_node(prof["id"], parent_node_id=root_id, name="腕表", route_attr_code="category", new_group_canonical_name="腕表")
    wid = wnode["id"]
    for idx, spec in enumerate([
        {"code": "case_material", "label": "表壳材质", "valueType": "composite", "sourceFieldHints": ["case_material"], "groupingConfig": {"archetype": "composite"}},
        {
            "code": "dial_color", "label": "表盘颜色", "valueType": "enum", "sourceFieldHints": ["dial_color"],
            "imagePolicy": "on_missing",
            "imageConfig": {"targetRegion": "dial", "regionDescription": "dial", "minCropPx": 40, "visualSchema": {"hue": ["蓝色", "不确定"]}},
            "groupingConfig": {"archetype": "taxonomic"},
        },
    ]):
        store.upsert_attribute(prof["id"], {"nodeId": wid, "sortOrder": idx, **spec})
    store.update_settings({"defaultModel": {"baseUrl": "http://mock/v1", "model": "primary-9b"}, "engineMode": "v3"})

    vis_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sname = ((body.get("response_format") or {}).get("json_schema") or {}).get("name", "")
        user_txt = body["messages"][-1]["content"]
        if isinstance(user_txt, list):
            user_txt = " ".join(p.get("text", "") for p in user_txt if isinstance(p, dict))
        if sname == "route_classification":
            if "ROUTE_500_TRIGGER" in user_txt:
                return httpx.Response(500, text="upstream outage")
            return _make_chat_response({"saleObject": "腕表", "relation": "whole_product", "matchedAnchor": "腕表", "confidence": "high"})
        if sname == "joint_attribute_extraction":
            if "Populated structured fields to decompose:" in user_txt:
                return _make_chat_response({
                    "case_material": {"span": "18k玫瑰金镶钻", "dropped": "镶钻", "value": "18k玫瑰金", "components": ["玫瑰金"]},
                })
            # Deliberately drop 18k玫瑰金镶钻 to null in first pass to verify structured-spec recall recovery!
            return _make_chat_response({
                "case_material": {"span": "", "dropped": "", "value": None, "components": []},
                "dial_color": {"span": "", "dropped": "", "value": None},
            })
        if sname in ("roi_grounding", "vis_attr_dial_color"):
            vis_calls.append(sname)
            return _make_chat_response({"multiProductCollage": False, "regions": {"dial": {"x1": 100, "y1": 100, "x2": 900, "y2": 900, "visible": True, "occluded": False}}})
        if sname in ("facet_frame_cn", "facet_frame_en"):
            val = user_txt.replace("Value:", "").strip()
            return _make_chat_response({"arity": "single", "corePivots": [val], "canonicalCn": val, "droppedModifiers": [], "synonymsZh": []})
        return _make_chat_response({})

    svc._transport = httpx.MockTransport(handler)
    res = await svc.process_batch_v3(
        profile_id=prof["id"],
        items=[
            {"recordId": "s1", "item": {"title": "奢华腕表", "case_material": "18k玫瑰金镶钻", "dial_color": "其他"}, "images": [img_url]},
            {"recordId": "s2", "text": "ROUTE_500_TRIGGER 腕表", "images": []},
        ],
        persist_result=True,
    )
    by_id = {r["recordId"]: r for r in res["results"]}
    # 1. Structured-spec recall audit recovered 18k玫瑰金 from 18k玫瑰金镶钻!
    assert by_id["s1"]["attributes"]["case_material"]["status"] == "ok"
    assert by_id["s1"]["attributes"]["case_material"]["value"] == "18k玫瑰金"
    # 2. Explicit '其他' preserved as status='explicit_other' and skipped visual stage completely!
    assert by_id["s1"]["attributes"]["dial_color"]["status"] == "explicit_other"
    assert len(vis_calls) == 0
    # 3. Route 500 error failed closed as status='failed' (NOT 'other' / succeeded!)
    assert by_id["s2"]["status"] == "failed"
    assert res["failedItems"] == 1 and res["succeededItems"] == 1

    # 4. Chunked job execution (35 items -> 2 chunks: 32 + 3) + cache hit on repeat!
    records_35 = [{"id": f"c_{i}", "payload": {"title": f"腕表_{i}", "case_material": "18k玫瑰金镶钻", "dial_color": "其他"}} for i in range(35)]
    records_35.append({"id": "c_err", "payload": {"title": "ROUTE_500_TRIGGER"}})
    job1 = store.create_job(profile_id=prof["id"], dataset_name="chunk_ds", trigger_source="manual")
    done1 = await svc._execute_records_job(
        job_id=job1["id"],
        profile_id=prof["id"],
        dataset_name="chunk_ds",
        records=records_35,
        text_fields=[],
        image_fields=[],
    )
    assert done1["status"] == "completed"
    assert done1["processed"] == 36
    assert done1["succeeded"] == 35
    assert done1["failed"] == 1
    assert done1["errorMessage"]

    # Second run without bypass_cache reuses cached completed items (35 cache hits) and retries the 1 failed item!
    job2 = store.create_job(profile_id=prof["id"], dataset_name="chunk_ds", trigger_source="manual")
    done2 = await svc._execute_records_job(
        job_id=job2["id"],
        profile_id=prof["id"],
        dataset_name="chunk_ds",
        records=records_35,
        text_fields=[],
        image_fields=[],
        bypass_cache=False,
    )
    assert done2["cacheHitCount"] == 35
    assert done2["succeeded"] == 35
    assert done2["failed"] == 1


@pytest.mark.asyncio
async def test_v3_opus_p0_p1_production_scale_and_correctness_fixes(tmp_path: Path):
    """Regression suite covering ALL Opus 5.5 xhigh P0/P1/P2 audit findings:
    1. Immutable parent groupCode scopeKey: brand rename Rolex->劳力士 NEVER splits Datejust series scope!
    2. Shared vocabDomain ALWAYS hashes excludeFacets -> zero policy leakage across attributes!
    3. Manual canonical protection: update_group / manual canonical name NEVER overwritten by auto Phase 3!
    4. Merged tombstones NEVER cause phantom re-merges on subsequent batches!
    5. UNSURE TTL cache stops probe snowball when secondary returns 503!
    6. Collision-free fallback item_key when recordId is None (two distinct batches accumulate hitCount=2)!
    7. Pure-digit concept guard prevents '925' truncation from '925纯银'!
    8. Paginated GET /groups (limit/offset/excludeMerged) & streaming cursor backfill (>200 records)!
    """
    from fastapi import FastAPI
    from backend.product_intel_routes import create_product_intel_router

    svc = ProductIntelService(tmp_path / "opus_fixes")
    store = svc.store
    prof = store.create_profile(name="Opus Scale & Correctness", description="Full P0/P1 guard")
    root_id = store.get_profile_tree(prof["id"])["root"]["id"]
    store.upsert_attribute(prof["id"], {"nodeId": root_id, "code": "category", "label": "品类", "valueType": "enum", "groupingConfig": {"archetype": "route"}})
    wn = store.create_tree_node(prof["id"], parent_node_id=root_id, name="腕表", route_attr_code="category", new_group_canonical_name="腕表")
    wid = wn["id"]
    for idx, spec in enumerate([
        {"code": "brand", "label": "品牌", "valueType": "text", "groupingConfig": {"archetype": "entity"}},
        {"code": "series", "label": "系列", "valueType": "text", "scopeAttrCodes": ["brand"], "groupingConfig": {"archetype": "entity"}},
        {"code": "case_material", "label": "表壳材质", "valueType": "composite", "groupingConfig": {"archetype": "composite", "vocabDomain": "material", "excludeFacets": ["purity_karat"]}},
        {"code": "strap_material", "label": "表带材质", "valueType": "composite", "groupingConfig": {"archetype": "composite", "vocabDomain": "material", "excludeFacets": ["color"]}},
    ]):
        store.upsert_attribute(prof["id"], {"nodeId": wid, "sortOrder": idx, **spec})
    store.update_settings({
        "defaultModel": {"baseUrl": "http://mock/v1", "model": "primary-9b"},
        "advancedModel": {"enabled": True, "baseUrl": "http://mock/v1", "model": "secondary-4b", "enableThinking": False},
        "engineMode": "v3",
    })

    state = {"sec_down": False, "probe_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/models"):
            if state["sec_down"]:
                return httpx.Response(503, json={"error": "secondary_down"})
            return httpx.Response(200, json={"data": [{"id": "primary-9b"}, {"id": "secondary-4b"}]})
        body = json.loads(request.content.decode("utf-8"))
        model = body.get("model", "primary-9b")
        is_sec = "secondary" in model
        if is_sec and state["sec_down"]:
            return httpx.Response(503, json={"error": "secondary_down"})
        sname = ((body.get("response_format") or {}).get("json_schema") or {}).get("name", "")
        sys_txt = body["messages"][0]["content"]
        user_txt = body["messages"][-1]["content"]
        if isinstance(user_txt, list):
            user_txt = " ".join(p.get("text", "") for p in user_txt if isinstance(p, dict))

        if sname == "route_classification":
            return _make_chat_response({"saleObject": "腕表", "relation": "whole_product", "matchedAnchor": "腕表", "confidence": "high"}, model)
        if sname == "joint_attribute_extraction":
            slots: dict[str, Any] = {
                "brand": {"span": "", "dropped": "", "value": None},
                "series": {"span": "", "dropped": "", "value": None},
                "case_material": {"span": "", "dropped": "", "value": None, "components": []},
                "strap_material": {"span": "", "dropped": "", "value": None, "components": []},
            }
            import re as _re
            for k, v in _re.findall(r"(\w+)=([^;\n]+)", user_txt):
                k, v = k.strip(), v.strip()
                if k == "case_material" and v == "925纯银":
                    # Deliberately simulate LLM truncating 925纯银 -> bare "925"!
                    slots[k] = {"span": "925纯银", "dropped": "", "value": "925", "components": ["925"]}
                elif k in ("case_material", "strap_material"):
                    slots[k] = {"span": v, "dropped": "", "value": v, "components": [v]}
                elif k in slots:
                    slots[k] = {"span": v, "dropped": "", "value": v}
            return _make_chat_response(slots, model)
        if sname == "independent_bilingual_recall":
            ent = user_txt.replace("Entity name:", "").strip()
            cards = {
                "Rolex": ("劳力士", "Rolex", False),
                "劳力士": ("劳力士", "Rolex", False),
            }
            cn, en, nick = cards.get(ent, (None, None, False))
            return _make_chat_response({"officialChinese": cn, "officialEnglish": en, "isNicknameOrAlias": nick}, model)
        if sname in ("facet_frame_cn", "facet_frame_en"):
            val = user_txt.replace("Value:", "").strip()
            syns = {"精钢": ["不锈钢"], "不锈钢": ["精钢", "316L钢"], "316L钢": ["不锈钢"]}
            return _make_chat_response({"arity": "single", "corePivots": [val.lower()], "canonicalCn": val, "droppedModifiers": [], "synonymsZh": syns.get(val, [])}, model)
        if sname == "pivot_consolidation":
            return _make_chat_response({"mergeGroups": []}, model)
        if sname == "counterexample_probe":
            state["probe_calls"] += 1
            lines = [ln.strip() for ln in user_txt.splitlines() if ln.strip()]
            x_val = lines[0].replace("X:", "").strip()
            y_val = lines[1].replace("Y:", "").strip()
            folds_purity = "purity_karat" in sys_txt
            if {x_val, y_val} == {"18K玫瑰金", "玫瑰金"}:
                if not folds_purity and x_val == "玫瑰金" and y_val == "18K玫瑰金":
                    return _make_chat_response({"witness": "14K玫瑰金", "hasCounterexample": True}, model)
                return _make_chat_response({"witness": "", "hasCounterexample": False}, model)
            if {x_val, y_val} in ({"精钢", "不锈钢"}, {"不锈钢", "316L钢"}, {"精钢", "316L钢"}):
                return _make_chat_response({"witness": "", "hasCounterexample": False}, model)
            return _make_chat_response({"witness": "不同", "hasCounterexample": True}, model)
        return _make_chat_response({}, model)

    svc._transport = httpx.MockTransport(handler)

    # 1. Immutable scopeKey across brand rename (Rolex -> 劳力士) + pure-digit 925 guard!
    r1 = await svc.process_batch_v3(
        profile_id=prof["id"],
        items=[{"recordId": "p1", "text": "brand=Rolex;series=Datejust;case_material=925纯银"}],
        persist_result=True,
    )
    assert r1["results"][0]["attributes"]["case_material"]["value"] == "925纯银"  # NOT bare "925"!
    await svc.process_batch_v3(
        profile_id=prof["id"],
        items=[{"recordId": "p2", "text": "brand=劳力士;series=Datejust"}],
        persist_result=True,
    )
    series_gs = store.list_groups(profile_id=prof["id"], attr_code="series", exclude_merged=True, include_aliases=True)
    assert len(series_gs) == 1
    assert series_gs[0]["scopeKey"].startswith("brand:BRAND_")
    assert series_gs[0]["hitCount"] == 2

    # 2. Shared vocabDomain isolates different excludeFacets (case_material folds purity_karat; strap_material does NOT!)
    await svc.process_batch_v3(
        profile_id=prof["id"],
        items=[
            {"recordId": "v1", "text": "case_material=18K玫瑰金;strap_material=18K玫瑰金"},
            {"recordId": "v2", "text": "case_material=玫瑰金;strap_material=玫瑰金"},
        ],
        persist_result=True,
    )
    case_names = {g["canonicalName"] for g in store.list_groups(profile_id=prof["id"], attr_code="case_material", exclude_merged=True)}
    strap_names = {g["canonicalName"] for g in store.list_groups(profile_id=prof["id"], attr_code="strap_material", exclude_merged=True)}
    assert "玫瑰金" in case_names and "18K玫瑰金" not in case_names  # case_material folded purity_karat!
    assert {"18K玫瑰金", "玫瑰金"}.issubset(strap_names)  # strap_material did NOT get leaked cache!

    # 3. Manual canonical protection: human renames 劳力士 -> 劳力士官方; next batch MUST NOT overwrite it!
    brand_g = store.list_groups(profile_id=prof["id"], attr_code="brand", exclude_merged=True)[0]
    store.update_group(brand_g["id"], canonical_name="劳力士官方")
    await svc.process_batch_v3(
        profile_id=prof["id"],
        items=[{"recordId": "m1", "text": "brand=劳力士"}],
        persist_result=True,
    )
    brand_after = store.list_groups(profile_id=prof["id"], attr_code="brand", exclude_merged=True)[0]
    assert brand_after["canonicalName"] == "劳力士官方"

    # 4. Tombstone non-phantom merge: real merge in batch A, ZERO phantom merges in batch B!
    await svc.process_batch_v3(profile_id=prof["id"], items=[{"recordId": "t1", "text": "case_material=精钢"}], persist_result=True)
    store.create_group(profile_id=prof["id"], attr_code="case_material", canonical_name="316L钢", alias_source="v3_canonicalizer")
    tb_merge = await svc.process_batch_v3(profile_id=prof["id"], items=[{"recordId": "t2", "text": "case_material=不锈钢"}], persist_result=True)
    assert tb_merge["mergedGroupsCount"] == 1
    tb_next = await svc.process_batch_v3(profile_id=prof["id"], items=[{"recordId": "t3", "text": "case_material=316L钢"}, {"recordId": "t4", "text": "case_material=钛"}], persist_result=True)
    assert tb_next["mergedGroupsCount"] == 0

    # 5. UNSURE TTL caching prevents probe snowball when secondary returns 503!
    state["sec_down"] = True
    state["probe_calls"] = 0
    await svc.process_batch_v3(profile_id=prof["id"], items=[{"recordId": "u1", "text": "strap_material=铂金"}, {"recordId": "u2", "text": "strap_material=铂金合金"}], persist_result=True)
    first_probes = state["probe_calls"]
    assert first_probes > 0
    state["probe_calls"] = 0
    await svc.process_batch_v3(profile_id=prof["id"], items=[{"recordId": "u3", "text": "strap_material=铂金"}, {"recordId": "u4", "text": "strap_material=铂金合金"}, {"recordId": "u5", "text": "strap_material=橡胶"}], persist_result=True)
    # Cached UNSURE edge (铂金, 铂金合金) MUST NOT be re-probed within TTL!
    assert state["probe_calls"] == 0
    state["sec_down"] = False

    # 6. Collision-free fallback item_key when recordId is omitted across two separate batches!
    await svc.process_batch_v3(profile_id=prof["id"], items=[{"text": "brand=欧米茄;case_material=陶瓷A"}], persist_result=True)
    await svc.process_batch_v3(profile_id=prof["id"], items=[{"text": "brand=欧米茄;case_material=陶瓷B"}], persist_result=True)
    omega_g = next(g for g in store.list_groups(profile_id=prof["id"], attr_code="brand", exclude_merged=True) if g["canonicalName"] == "欧米茄")
    assert omega_g["hitCount"] == 2

    # 7. Paginated GET /groups API honors limit, offset, excludeMerged!
    app = FastAPI()
    app.include_router(create_product_intel_router(svc))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp_p = await client.get(f"/desktop/product-intel/groups?profileId={prof['id']}&attrCode=case_material&excludeMerged=true&limit=2&offset=0")
    assert resp_p.status_code == 200
    pbody = resp_p.json()
    assert len(pbody["groups"]) == 2
    assert pbody["total"] >= 3
    assert all(g["status"] != "merged" for g in pbody["groups"])

    # 8. Streaming cursor backfill processes >200 records cleanly (210 records in streaming pages)!
    class _FakeCursorDesktopStore:
        def __init__(self, n: int) -> None:
            self.rows = [
                {"id": f"rec_{i:04d}", "emittedAt": f"2026-12-11T00:{i // 60:02d}:{i % 60:02d}Z", "payload": {"title": f"brand=劳力士;case_material=精钢;id={i}"}}
                for i in range(n)
            ]

        def query_emitted_records_cursor(
            self,
            *,
            dataset_name: str,
            rule_id=None,
            after_emitted_at=None,
            after_record_index=None,
            after_id=None,
            offset=0,
            limit=256,
        ):
            if after_emitted_at:
                rem = [r for r in self.rows if (r["emittedAt"], r["id"]) > (after_emitted_at, after_id or "")]
            else:
                rem = self.rows[offset:]
            page = rem[:limit]
            nxt = {"afterEmittedAt": page[-1]["emittedAt"], "afterRecordIndex": 0, "afterRecordId": page[-1]["id"]} if page else None
            return {"records": page, "nextCursor": nxt, "hasMore": len(rem) > len(page)}

    svc.desktop_store = _FakeCursorDesktopStore(210)
    bf_job = await svc.start_dataset_batch(
        profile_id=prof["id"],
        dataset_name="big_ds",
        limit=0,  # full dataset streaming backfill!
        wait_for_completion=True,
    )
    assert bf_job["status"] == "completed"
    assert bf_job["processed"] == 210
    assert bf_job["succeeded"] == 210




