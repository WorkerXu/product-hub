"""Targeted CPU regression tests for text-visual synonym grouping parity and re-projection.

Uses public V4.2 configuration and brand-new fictional listings only.
"""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
from unittest.mock import patch

import httpx
import pytest

from backend.store import DesktopStore
from product_intel import image_prep, v4_review_release as review
from product_intel.mock_model import MockModelTransport, generate_mock_chat_response
from product_intel.model_client import ModelClient
from product_intel.offline_eval import run_offline_eval_v4
from product_intel.service import ProductIntelService
from product_intel.store import ProductIntelStore
from product_intel.v4_engine import run_batch_v4
from product_intel.v4_export import (
    export_v4_group_index_from_sqlite,
    export_v4_predictions_from_sqlite,
)
from product_intel.v4_grouping import _visual_group, project_v4_text
from product_intel.v4_ledger import commit_v4_chunk
from product_intel.v4_m2_release import compile_m2_release
from product_intel.v4_profile import (
    V4_VISUAL_PROFILE_DIR,
    compile_v4_bundle,
    import_v4_bundle_to_store,
    load_v4_bundle_from_dir,
)
from product_intel.v4_visual_completion import SCHEMA_NAME
from test_product_intel_v4_m2_phase_a import _assert_a10_pass
from test_product_intel_v4_m2_phase_c import _preview_args
from test_product_intel_v4_m4_completion import SETTINGS, URL, png
from test_product_intel_v4_m4_visual_abstention_schema import build_frozen_15cell_v42_bundle

DS = "std_sku_products"
EQUIV_PATH = Path(__file__).resolve().parent.parent / "docs" / "attr-vocab" / "v3.0.9" / "equivalence.json"


@pytest.fixture(scope="module")
def profile():
    return compile_v4_bundle(load_v4_bundle_from_dir(V4_VISUAL_PROFILE_DIR))


@pytest.fixture(scope="module")
def release_with_equiv(profile):
    return compile_m2_release(
        {
            "releaseId": "syn-equiv-base",
            "equivalenceTablePath": str(EQUIV_PATH),
            "allowedEquivalenceExceptions": [["shape_rectangular", "shape_rectangle"]],
        },
        profile=profile,
    )


def _visual_cue(profile, category: str, code: str, value: str) -> str:
    slot = next(s for s in profile.visual_contract.branches[category] if s.code == code)
    return next(cue for cue, v in slot.observations.items() if v == value)


def _visual_override_transport(profile, per_record_overrides: dict[str, dict[str, tuple[str, str]]]):
    """Override specific visual slot answers deterministically by slot presence / sequence."""

    def handler(body, _index):
        spec = (body.get("response_format") or {}).get("json_schema") or {}
        if spec.get("name") != SCHEMA_NAME:
            return None
        payload = generate_mock_chat_response(body)
        answer = json.loads(payload["choices"][0]["message"]["content"])
        for tag, overrides in per_record_overrides.items():
            if tag == "*" or all(code in answer for code in overrides):
                for code, (category, value) in overrides.items():
                    if code not in answer:
                        continue
                    slot = next(s for s in profile.visual_contract.branches[category] if s.code == code)
                    answer[code]["observation"] = _visual_cue(profile, category, code, value)
                    answer[code][slot.value_field] = value
                break
        payload["choices"][0]["message"]["content"] = json.dumps(answer, ensure_ascii=False)
        return httpx.Response(200, json=payload)

    return MockModelTransport(fault_injector=handler)


def _snapshot_ledger_state(db_path: Path, profile_id: str) -> dict:
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.row_factory = sqlite3.Row
        groups = {
            (r["attr_code"], r["scope_key"], r["group_code"]): {
                "canonical_name": r["canonical_name"],
                "status": r["status"],
                "hit_count": r["hit_count"],
                "value_type": r["value_type"],
                "target_concept_id": r["target_concept_id"],
                "natural_key_json": r["natural_key_json"],
            }
            for r in conn.execute(
                """
                SELECT attr_code, scope_key, group_code, canonical_name, status,
                       hit_count, value_type, target_concept_id, natural_key_json
                FROM pi_attr_groups
                WHERE profile_id = ?
                """,
                (profile_id,),
            ).fetchall()
        }
        aliases = {
            (r["attr_code"], r["scope_key"], r["normalized_alias"]): {
                "group_code": r["group_code"],
                "target_concept_id": r["target_concept_id"],
                "hit_count": r["hit_count"],
            }
            for r in conn.execute(
                """
                SELECT a.attr_code, a.scope_key, a.normalized_alias, a.hit_count,
                       g.group_code, g.target_concept_id
                FROM pi_attr_aliases a
                JOIN pi_attr_groups g ON g.id = a.group_id
                WHERE a.profile_id = ? AND a.hit_count > 0
                """,
                (profile_id,),
            ).fetchall()
        }
        memberships = sorted(
            (r["item_key"], r["attr_code"], r["group_code"], r["normalized_alias"])
            for r in conn.execute(
                """
                SELECT o.item_key, o.attr_code, g.group_code, a.normalized_alias
                FROM pi_item_observations o
                JOIN pi_attr_aliases a ON a.id = o.alias_id
                JOIN pi_attr_groups g ON g.id = a.group_id
                WHERE o.profile_id = ?
                """,
                (profile_id,),
            ).fetchall()
        )
    return {"groups": groups, "aliases": aliases, "memberships": memberships}


@pytest.fixture(scope="module")
def legacy_15cell_bundle():
    return build_frozen_15cell_v42_bundle("ad4b5efd")


@pytest.fixture(scope="module")
def legacy_15cell_profile(legacy_15cell_bundle):
    return compile_v4_bundle(legacy_15cell_bundle)


def test_all_visual_concepts_match_text_projection_and_scope_guards(profile, legacy_15cell_profile, release_with_equiv):
    """Every visual concept across current 11 cells (114), legacy 12 cells (131), and legacy 15 cells (165) matches text projection."""
    from test_product_intel_v4_m4_visual_abstention_schema import build_frozen_12cell_v42_bundle

    legacy_12cell_profile = compile_v4_bundle(build_frozen_12cell_v42_bundle())
    for target_profile, expected_total in ((profile, 114), (legacy_12cell_profile, 131), (legacy_15cell_profile, 165)):
        rel = (
            release_with_equiv
            if target_profile is profile
            else compile_m2_release(
                {
                    "releaseId": "syn-equiv-legacy",
                    "equivalenceTablePath": str(EQUIV_PATH),
                    "allowedEquivalenceExceptions": [["shape_rectangular", "shape_rectangle"]],
                },
                profile=target_profile,
            )
        )
        total = 0
        for category, slots in target_profile.visual_contract.branches.items():
            branch = target_profile.branches_by_category[category]
            empty_text = project_v4_text(
                compiled=target_profile,
                m2_release=rel,
                item_result={"recordId": "vis", "status": "ok", "category": category, "attributes": {}, "oovEvidences": []},
                field_texts={},
            )
            for slot in slots:
                attr = branch.effective_attrs_by_code[slot.code]
                for val, raw_cid in slot.concepts.items():
                    total += 1
                    lk = rel.lexicon.lookup(slot.code, val, category=category)
                    assert lk.matched and lk.raw_concept_id == raw_cid
                    text_item = {
                        "recordId": "txt",
                        "status": "ok",
                        "category": category,
                        "attributes": {
                            slot.code: {
                                "code": slot.code,
                                "status": "ok",
                                "value": lk.canonical_label,
                                "rawValue": val,
                                "conceptId": lk.concept_id,
                                "source": "text",
                            }
                        },
                        "oovEvidences": [],
                    }
                    text_proj = project_v4_text(
                        compiled=target_profile, m2_release=rel, item_result=text_item, field_texts={}
                    )
                    vis_grp = _visual_group(rel, attr, val, raw_cid, empty_text, category=category)
                    assert vis_grp == text_proj["groups"][slot.code], f"Mismatch on {category}.{slot.code}={val!r}"
        assert total == expected_total

    bag_branch = profile.branches_by_category["箱包"]
    bag_empty = project_v4_text(
        compiled=profile,
        m2_release=release_with_equiv,
        item_result={"recordId": "bag", "status": "ok", "category": "箱包", "attributes": {}, "oovEvidences": []},
        field_texts={},
    )
    # 1. Body color vs hardware_color NEVER merge even when both resolve to color_gold
    body_gold = _visual_group(
        release_with_equiv, bag_branch.effective_attrs_by_code["color"], "金色", "color_gold", bag_empty, category="箱包"
    )
    hw_gold = _visual_group(
        release_with_equiv, bag_branch.effective_attrs_by_code["hardware_color"], "金色", "hw_gold", bag_empty, category="箱包"
    )
    hw_none = _visual_group(
        release_with_equiv, bag_branch.effective_attrs_by_code["hardware_color"], "无金属", "hw_none", bag_empty, category="箱包"
    )
    assert body_gold["targetConceptId"] == "color_gold"
    assert hw_gold["targetConceptId"] == "color_gold"
    assert body_gold["groupCode"] != hw_gold["groupCode"]
    assert hw_none["targetConceptId"] == "hw_none"
    assert hw_none["groupCode"] != hw_gold["groupCode"]

    # 2. Scope guards reject cross-attribute concept_id, wrong category, and fine-to-coarse hijack
    assert (
        _visual_group(
            release_with_equiv,
            bag_branch.effective_attrs_by_code["hardware_color"],
            "金色",
            "color_gold",
            bag_empty,
            category="箱包",
        )
        is None
    )
    assert (
        _visual_group(
            release_with_equiv,
            bag_branch.effective_attrs_by_code["hardware_color"],
            "金色",
            "hw_gold",
            bag_empty,
            category="服装",
        )
        is None
    )
    watch_branch = profile.branches_by_category["腕表"]
    watch_empty = project_v4_text(
        compiled=profile,
        m2_release=release_with_equiv,
        item_result={"recordId": "w", "status": "ok", "category": "腕表", "attributes": {}, "oovEvidences": []},
        field_texts={},
    )
    assert (
        _visual_group(
            release_with_equiv,
            watch_branch.effective_attrs_by_code["strap_material"],
            "精钢",
            "mat_metal",
            watch_empty,
            category="腕表",
        )
        is None
    )
    coarse_metal = _visual_group(
        release_with_equiv,
        watch_branch.effective_attrs_by_code["strap_material"],
        "金属",
        "mat_metal",
        watch_empty,
        category="腕表",
    )
    fine_steel_text = project_v4_text(
        compiled=profile,
        m2_release=release_with_equiv,
        item_result={
            "recordId": "w-fine",
            "status": "ok",
            "category": "腕表",
            "attributes": {
                "strap_material": {
                    "code": "strap_material",
                    "status": "ok",
                    "value": "精钢",
                    "rawValue": "精钢",
                    "conceptId": "mat_stainless_steel",
                    "source": "text",
                }
            },
            "oovEvidences": [],
        },
        field_texts={},
    )
    assert coarse_metal["targetConceptId"] == "mat_metal"
    assert fine_steel_text["groups"]["strap_material"]["targetConceptId"] == "mat_stainless_steel"
    assert coarse_metal["groupCode"] != fine_steel_text["groups"]["strap_material"]["groupCode"]


def test_ledger_still_rejects_genuine_alias_conflict_within_chunk(tmp_path):
    """Do not silence v4_ledger's conflicting alias guard."""
    store = ProductIntelStore(tmp_path)
    try:
        prof_row, compiled = import_v4_bundle_to_store(store, load_v4_bundle_from_dir(V4_VISUAL_PROFILE_DIR))
        rel = compile_m2_release({"releaseId": "guard-check"}, profile=compiled)
        g_a = {
            "attrCode": "hardware_color",
            "scopeKey": "",
            "groupCode": "a" * 64,
            "naturalKeyJson": '["hardware_color",[],"coarse","color_gold"]',
            "valueType": "coarse",
            "targetConceptId": "color_gold",
            "canonicalName": "金色",
            "status": "active",
            "isPendingOov": False,
            "aliasScopeKey": "",
            "rawAlias": "金色",
            "normalizedAlias": "金色",
            "ruleKind": "official",
        }
        g_b = dict(g_a, groupCode="b" * 64, naturalKeyJson='["hardware_color",[],"coarse","hw_gold"]', targetConceptId="hw_gold")
        items = [
            {
                "itemKey": "k1",
                "result": {"recordId": "r1", "sourceDataset": DS, "status": "ok", "category": "箱包", "attributes": {}, "groups": {"hardware_color": g_a}},
                "fieldTexts": {},
                "images": [],
            },
            {
                "itemKey": "k2",
                "result": {"recordId": "r2", "sourceDataset": DS, "status": "ok", "category": "箱包", "attributes": {}, "groups": {"hardware_color": g_b}},
                "fieldTexts": {},
                "images": [],
            },
        ]
        with pytest.raises(ValueError, match="Conflicting alias target within chunk"):
            commit_v4_chunk(
                store,
                profile_id=prof_row["id"],
                profile_version=compiled.profile_version,
                items=items,
                m2_release=rel,
            )
    finally:
        store.close()


async def test_same_chunk_cross_chunk_order_duplicates_negative_and_a10(tmp_path, legacy_15cell_bundle):
    """Same-chunk, cross-chunk, forward/reverse order, duplicates, negative hw_none, body vs hw, and A10."""
    gold_img = "https://synthetic.invalid/hw-gold"
    none_img = "https://synthetic.invalid/hw-none"
    metal_img = "https://synthetic.invalid/watch-metal"

    def make_records():
        return [
            # Text hardware_color = 金色 + body color = 金色 (must stay separate groups!)
            {
                "recordId": "bag-text-gold",
                "sourceDataset": DS,
                "images": [gold_img],
                "item": {
                    "category_name": "箱包",
                    "title": "云星 双肩包",
                    "properties_map": {"颜色": "金色", "五金颜色": "金色"},
                },
            },
            # Text synonym hardware_color = 金扣 -> canonical 金色
            {
                "recordId": "bag-text-jinkou",
                "sourceDataset": DS,
                "images": [gold_img],
                "item": {
                    "category_name": "箱包",
                    "title": "云星 双肩包",
                    "properties_map": {"颜色": "黑色", "五金颜色": "金扣"},
                },
            },
            # Visual hardware_color = 金色 (missing text hardware_color, visual returns hw_gold)
            {
                "recordId": "bag-vis-gold",
                "sourceDataset": DS,
                "images": [gold_img],
                "item": {
                    "category_name": "箱包",
                    "title": "云星 双肩包",
                    "properties_map": {"颜色": "黑色"},
                },
            },
            # Text unmapped negative hardware_color = 无金属 (hw_none)
            {
                "recordId": "bag-text-none",
                "sourceDataset": DS,
                "images": [none_img],
                "item": {
                    "category_name": "箱包",
                    "title": "云星 托特包",
                    "properties_map": {"颜色": "黑色", "五金颜色": "无金属"},
                },
            },
            # Visual unmapped negative hardware_color = 无金属 (hw_none)
            {
                "recordId": "bag-vis-none",
                "sourceDataset": DS,
                "images": [none_img],
                "item": {
                    "category_name": "箱包",
                    "title": "云星 托特包",
                    "properties_map": {"颜色": "蓝色"},
                },
            },
            # Watch fine-spec text strap_material = 精钢 (must NOT merge with visual 金属)
            {
                "recordId": "watch-text-steel",
                "sourceDataset": "xbiao_watch_products",
                "images": [metal_img],
                "item": {"dial_shape": "圆形", "dial_color": "黑色", "bracelet_material": "精钢"},
            },
            # Watch coarse visual strap_material = 金属 (must merge with text 金属, NOT 精钢)
            {
                "recordId": "watch-vis-metal",
                "sourceDataset": "xbiao_watch_products",
                "images": [metal_img],
                "item": {"dial_shape": "圆形", "dial_color": "黑色"},
            },
            # Watch coarse text strap_material = 金属
            {
                "recordId": "watch-text-metal",
                "sourceDataset": "xbiao_watch_products",
                "images": [metal_img],
                "item": {"dial_shape": "圆形", "dial_color": "白色", "bracelet_material": "金属"},
            },
        ]

    # Distinguish bag-vis-gold (color=黑色 locked, only hardware_color requested) vs bag-vis-none
    # using distinct synthetic image bytes -> processed size still 400x300, differentiated by mock call!
    gold_png = png((400, 300), color="white")
    none_png = png((400, 302), color="white")
    metal_png = png((402, 300), color="white")

    async def run_variant(name: str, recs: list[dict], chunk_size: int, *, repeat_second_pass: bool = False):
        store = ProductIntelStore(tmp_path / name)
        try:
            prof_row, compiled = import_v4_bundle_to_store(store, legacy_15cell_bundle)
            rel = compile_m2_release({"releaseId": "var-base"}, profile=compiled)
            gold_cue = _visual_cue(compiled, "箱包", "hardware_color", "金色")
            none_cue = _visual_cue(compiled, "箱包", "hardware_color", "无金属")
            metal_cue = _visual_cue(compiled, "腕表", "strap_material", "金属")

            def serve_img(req):
                u = str(req.url)
                if u == none_img:
                    return httpx.Response(200, content=none_png)
                if u == metal_img:
                    return httpx.Response(200, content=metal_png)
                return httpx.Response(200, content=gold_png)

            import base64
            from io import BytesIO
            from PIL import Image

            def answer_visual(body, _idx):
                spec = (body.get("response_format") or {}).get("json_schema") or {}
                if spec.get("name") != SCHEMA_NAME:
                    return None
                payload = generate_mock_chat_response(body)
                ans = json.loads(payload["choices"][0]["message"]["content"])
                url = body["messages"][-1]["content"][0]["image_url"]["url"]
                raw_jpeg = base64.b64decode(url.split(",")[1])
                with Image.open(BytesIO(raw_jpeg)) as im:
                    sz = im.size
                if "hardware_color" in ans:
                    if sz == (400, 302):
                        ans["hardware_color"]["observation"] = none_cue
                        ans["hardware_color"]["hardwareColor"] = "无金属"
                    else:
                        ans["hardware_color"]["observation"] = gold_cue
                        ans["hardware_color"]["hardwareColor"] = "金色"
                if "strap_material" in ans:
                    ans["strap_material"]["observation"] = metal_cue
                    ans["strap_material"]["materialFamily"] = "金属"
                payload["choices"][0]["message"]["content"] = json.dumps(ans, ensure_ascii=False)
                return httpx.Response(200, json=payload)

            client = ModelClient(SETTINGS, transport=MockModelTransport(fault_injector=answer_visual))
            img_tr = httpx.MockTransport(serve_img)
            out = await run_batch_v4(
                compiled=compiled,
                records=recs,
                model_client=client,
                m2_release=rel,
                store=store,
                persist_result=True,
                image_transport=img_tr,
                max_chunk_size=chunk_size,
            )
            if repeat_second_pass:
                # Re-commit duplicate records in a subsequent chunk to verify idempotency & A10.
                await run_batch_v4(
                    compiled=compiled,
                    records=[recs[0], recs[2], recs[4]],
                    model_client=client,
                    m2_release=rel,
                    store=store,
                    persist_result=True,
                    image_transport=img_tr,
                    max_chunk_size=chunk_size,
                )
            _assert_a10_pass(store.db_path, prof_row["id"])
            state = _snapshot_ledger_state(store.db_path, prof_row["id"])
            by_id = {it["recordId"]: it for it in out["items"]}
            return state, by_id
        finally:
            store.close()

    base_recs = make_records()
    # Include an in-chunk duplicate on same-chunk forward!
    same_fwd, items_fwd = await run_variant("same_fwd", [*base_recs, base_recs[0], base_recs[2]], chunk_size=32)
    same_rev, _ = await run_variant("same_rev", list(reversed(base_recs)), chunk_size=32)
    cross_fwd, _ = await run_variant("cross_fwd", base_recs, chunk_size=1, repeat_second_pass=True)
    cross_rev, _ = await run_variant("cross_rev", list(reversed(base_recs)), chunk_size=1)

    assert same_fwd == same_rev == cross_fwd == cross_rev

    # Verify exact group membership and isolation
    hw_gold_gc = items_fwd["bag-text-gold"]["groups"]["hardware_color"]["groupCode"]
    assert items_fwd["bag-text-jinkou"]["groups"]["hardware_color"]["groupCode"] == hw_gold_gc
    assert items_fwd["bag-vis-gold"]["groups"]["hardware_color"]["groupCode"] == hw_gold_gc
    assert same_fwd["groups"][("hardware_color", "", hw_gold_gc)]["target_concept_id"] == "color_gold"
    assert same_fwd["groups"][("hardware_color", "", hw_gold_gc)]["hit_count"] == 3
    assert same_fwd["aliases"][("hardware_color", "", "金色")]["group_code"] == hw_gold_gc
    assert same_fwd["aliases"][("hardware_color", "", "金扣")]["group_code"] == hw_gold_gc

    # Raw visual evidence preserved as hw_gold / hw_none
    assert items_fwd["bag-vis-gold"]["trace"]["visual"]["slots"]["hardware_color"]["conceptId"] == "hw_gold"
    assert items_fwd["bag-vis-gold"]["attributes"]["hardware_color"]["conceptId"] == "hw_gold"
    assert items_fwd["bag-vis-none"]["trace"]["visual"]["slots"]["hardware_color"]["conceptId"] == "hw_none"

    # Unmapped negative concept hw_none merges text + visual cleanly
    hw_none_gc = items_fwd["bag-text-none"]["groups"]["hardware_color"]["groupCode"]
    assert items_fwd["bag-vis-none"]["groups"]["hardware_color"]["groupCode"] == hw_none_gc
    assert same_fwd["groups"][("hardware_color", "", hw_none_gc)]["target_concept_id"] == "hw_none"
    assert same_fwd["groups"][("hardware_color", "", hw_none_gc)]["hit_count"] == 2

    # Body color 金色 NEVER merges with hardware_color 金色
    body_gold_gc = items_fwd["bag-text-gold"]["groups"]["color"]["groupCode"]
    assert body_gold_gc != hw_gold_gc
    assert same_fwd["groups"][("color", "", body_gold_gc)]["hit_count"] == 1

    # Watch fine spec 精钢 NEVER merges with coarse 金属; text 金属 + visual 金属 merge cleanly
    steel_gc = items_fwd["watch-text-steel"]["groups"]["strap_material"]["groupCode"]
    metal_gc = items_fwd["watch-text-metal"]["groups"]["strap_material"]["groupCode"]
    assert items_fwd["watch-vis-metal"]["groups"]["strap_material"]["groupCode"] == metal_gc
    assert steel_gc != metal_gc
    assert same_fwd["groups"][("strap_material", "", steel_gc)]["hit_count"] == 1
    assert same_fwd["groups"][("strap_material", "", metal_gc)]["hit_count"] == 2


async def test_cold_replay_parity_and_no_network_for_hw_conflict_bundle(tmp_path, legacy_15cell_bundle, legacy_15cell_profile):
    """Record a frozen 15-cell v2 bundle and cold-replay it offline into 32-item chunks with zero network calls."""
    gold_cue = _visual_cue(legacy_15cell_profile, "箱包", "hardware_color", "金色")
    none_cue = _visual_cue(legacy_15cell_profile, "箱包", "hardware_color", "无金属")
    gold_url = "https://synthetic.invalid/cold-gold"
    none_url = "https://synthetic.invalid/cold-none"
    gold_png = png((400, 300), color="white")
    none_png = png((400, 304), color="white")

    import base64
    from io import BytesIO
    from PIL import Image

    def mock_visual(body, _idx):
        spec = (body.get("response_format") or {}).get("json_schema") or {}
        if spec.get("name") != SCHEMA_NAME:
            return None
        payload = generate_mock_chat_response(body)
        ans = json.loads(payload["choices"][0]["message"]["content"])
        url = body["messages"][-1]["content"][0]["image_url"]["url"]
        with Image.open(BytesIO(base64.b64decode(url.split(",")[1]))) as im:
            sz = im.size
        if "hardware_color" in ans:
            if sz == (400, 304):
                ans["hardware_color"]["observation"] = none_cue
                ans["hardware_color"]["hardwareColor"] = "无金属"
            else:
                ans["hardware_color"]["observation"] = gold_cue
                ans["hardware_color"]["hardwareColor"] = "金色"
        payload["choices"][0]["message"]["content"] = json.dumps(ans, ensure_ascii=False)
        return httpx.Response(200, json=payload)

    records = [
        {
            "id": "cold-txt-gold",
            "datasetName": DS,
            "payload": {"category_name": "箱包", "title": "云星 双肩包", "properties_map": {"颜色": "黑色", "五金颜色": "金色"}},
            "images": [gold_url],
        },
        {
            "id": "cold-vis-gold",
            "datasetName": DS,
            "payload": {"category_name": "箱包", "title": "云星 双肩包", "properties_map": {"颜色": "黑色"}},
            "images": [gold_url],
        },
        {
            "id": "cold-txt-none",
            "datasetName": DS,
            "payload": {"category_name": "箱包", "title": "云星 托特包", "properties_map": {"颜色": "蓝色", "五金颜色": "无金属"}},
            "images": [none_url],
        },
        {
            "id": "cold-vis-none",
            "datasetName": DS,
            "payload": {"category_name": "箱包", "title": "云星 托特包", "properties_map": {"颜色": "蓝色"}},
            "images": [none_url],
        },
    ]
    bundle_db = tmp_path / "m4_bundle.db"
    base_rel = {"releaseId": "cold-base"}
    opts = dict(
        profile_bundle=legacy_15cell_bundle,
        m2_release_path=base_rel,
        include_images=True,
        chunk_size=32,
        default_model_name=SETTINGS["defaultModel"]["model"],
        advanced_model_name=SETTINGS["advancedModel"]["model"],
    )
    img_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, content=none_png if str(req.url) == none_url else gold_png)
    )
    recorded = await run_offline_eval_v4(
        **opts,
        records=records,
        mode="mock",
        record_db_path=bundle_db,
        transport=MockModelTransport(fault_injector=mock_visual),
        image_transport=img_transport,
        persist_result=False,
        export_predictions_path=tmp_path / "rec.jsonl",
    )
    assert recorded["summary"]["failedRecords"] == 0

    work = tmp_path / "replay_work"
    with patch("socket.socket.connect", side_effect=AssertionError("network")), patch.object(
        image_prep, "load_image_bytes", side_effect=AssertionError("image-io")
    ):
        replayed = await run_offline_eval_v4(
            **opts,
            mode="replay",
            replay_db_path=bundle_db,
            strict_manifest_records=True,
            visual_plan_release=base_rel,
            work_dir=work,
            keep_work_dir=True,
            persist_result=True,
            export_predictions_path=work / "pred.jsonl",
            export_group_index_path=work / "groups.json",
        )
    assert replayed["replayParity"]["matchedRecords"] == len(records)
    assert replayed["callStats"] == recorded["callStats"]
    assert (work / "pred.jsonl").read_bytes() == (tmp_path / "rec.jsonl").read_bytes()

    db_file = work / "product_intel.db"
    with closing(sqlite3.connect(db_file)) as conn:
        pid, = conn.execute("SELECT id FROM pi_profiles").fetchone()
    _assert_a10_pass(db_file, pid)

    export_v4_predictions_from_sqlite(db_file, profile_id=pid, out_path=work / "pred_sql.jsonl")
    export_v4_group_index_from_sqlite(db_file, profile_id=pid, out_json_path=work / "groups_sql.json")
    assert (work / "pred_sql.jsonl").read_bytes() == (work / "pred.jsonl").read_bytes()
    assert (work / "groups_sql.json").read_bytes() == (work / "groups.json").read_bytes()

    preds = {row["record_id"]: row for row in (json.loads(line) for line in (work / "pred.jsonl").read_text().splitlines())}
    assert preds["cold-txt-gold"]["groups"]["hardware_color"] == preds["cold-vis-gold"]["groups"]["hardware_color"]
    assert preds["cold-txt-none"]["groups"]["hardware_color"] == preds["cold-vis-none"]["groups"]["hardware_color"]
    assert preds["cold-txt-gold"]["groups"]["hardware_color"] != preds["cold-txt-none"]["groups"]["hardware_color"]


async def test_cpu_release_publish_reprojection_and_rollback_for_hardware_color(tmp_path, legacy_15cell_bundle, legacy_15cell_profile):
    """CPU publish & rollback with approved hardware_color rules stay unified with text & visual groups."""
    transport = _visual_override_transport(legacy_15cell_profile, {"*": {"hardware_color": ("箱包", "金色")}})
    svc = ProductIntelService(tmp_path, desktop_store=DesktopStore(tmp_path / "source"), transport=transport)
    store = svc.store
    try:
        prof_row, compiled = import_v4_bundle_to_store(store, legacy_15cell_bundle)
        pid = prof_row["id"]
        store.update_settings(SETTINGS)
        base_doc = {"releaseId": "hw-base"}
        commit_v4_chunk(
            store,
            profile_id=pid,
            profile_version=compiled.profile_version,
            items=[],
            m2_release=compile_m2_release(base_doc, profile=compiled),
            seed_declared_groups=True,
        )

        items = [
            # Text gold hardware_color
            {
                "recordId": "pub-txt-gold",
                "sourceDataset": DS,
                "images": [URL],
                "item": {"category_name": "箱包", "title": "云星 双肩包", "properties_map": {"颜色": "黑色", "五金颜色": "金色"}},
            },
            # Text silver hardware_color
            {
                "recordId": "pub-txt-silver",
                "sourceDataset": DS,
                "images": [URL],
                "item": {"category_name": "箱包", "title": "云星 双肩包", "properties_map": {"颜色": "黑色", "五金颜色": "银色"}},
            },
            # Visual gold hardware_color with fictional title token "星雾锁扣" that an approved rule will override
            {
                "recordId": "pub-vis-overridable",
                "sourceDataset": DS,
                "images": [URL],
                "item": {"category_name": "箱包", "title": "星雾锁扣 双肩包", "properties_map": {"颜色": "黑色"}},
            },
            # Text unmapped negative hardware_color = 无金属
            {
                "recordId": "pub-txt-none",
                "sourceDataset": DS,
                "images": [URL],
                "item": {"category_name": "箱包", "title": "云星 托特包", "properties_map": {"颜色": "黑色", "五金颜色": "无金属"}},
            },
        ]
        batch = await svc.process_batch(profile_id=pid, items=items)
        assert batch["succeededItems"] == 4
        _assert_a10_pass(store.db_path, pid)

        def fetch_item(rid: str):
            with store._borrow_readonly_conn() as conn:
                return conn.execute("SELECT * FROM pi_items WHERE source_record_id = ?", (rid,)).fetchone()

        gold_gc = json.loads(fetch_item("pub-txt-gold")["groups_json"])["hardware_color"]["groupCode"]
        silver_gc = json.loads(fetch_item("pub-txt-silver")["groups_json"])["hardware_color"]["groupCode"]
        vis_before = fetch_item("pub-vis-overridable")
        vis_trace_before = json.loads(vis_before["trace_json"])
        assert json.loads(vis_before["groups_json"])["hardware_color"]["groupCode"] == gold_gc
        assert vis_trace_before["visual"]["slots"]["hardware_color"]["conceptId"] == "hw_gold"
        assert vis_trace_before["visual"]["slots"]["hardware_color"]["applied"] is True

        state_base = _snapshot_ledger_state(store.db_path, pid)
        assert state_base["groups"][("hardware_color", "", gold_gc)]["hit_count"] == 2
        assert state_base["groups"][("hardware_color", "", silver_gc)]["hit_count"] == 1

        # Publish release 1: override "星雾锁扣" -> hw_silver (must merge into color_silver group!)
        calls_before = transport.call_count
        rel_silver = {
            "releaseId": "hw-to-silver",
            "approvedRules": [
                {"ruleId": "r-hw-silver", "attrCode": "hardware_color", "surface": "星雾锁扣", "targetConceptId": "hw_silver"}
            ],
        }
        prev_s = _preview_args(store, pid, release_snapshot=rel_silver)
        pub_s = review.publish_review_release(store, profile_id=pid, operator="test", release_snapshot=rel_silver, **prev_s)
        assert pub_s["equivalenceCheck"]["equivalent"] is True
        assert transport.call_count == calls_before

        vis_mid = fetch_item("pub-vis-overridable")
        mid_attrs = json.loads(vis_mid["attributes_json"])
        mid_groups = json.loads(vis_mid["groups_json"])
        mid_trace = json.loads(vis_mid["trace_json"])
        assert mid_attrs["hardware_color"]["m2RuleFilled"] is True
        assert mid_attrs["hardware_color"]["value"] == "银色"
        assert mid_groups["hardware_color"]["groupCode"] == silver_gc
        assert mid_groups["hardware_color"]["targetConceptId"] == "color_silver"
        assert mid_trace["visual"]["slots"]["hardware_color"]["projectionReason"] == "approved_alias"
        assert mid_trace["visual"]["slots"]["hardware_color"]["conceptId"] == "hw_gold"
        assert mid_trace["visualEvidenceDigest"] == vis_trace_before["visualEvidenceDigest"]

        state_mid = _snapshot_ledger_state(store.db_path, pid)
        assert state_mid["groups"][("hardware_color", "", gold_gc)]["hit_count"] == 1
        assert state_mid["groups"][("hardware_color", "", silver_gc)]["hit_count"] == 2
        _assert_a10_pass(store.db_path, pid)

        # Publish release 2: override "星雾锁扣" -> hw_gold (same color as text & visual -> single color_gold group!)
        rel_gold = {
            "releaseId": "hw-to-gold",
            "approvedRules": [
                {"ruleId": "r-hw-gold", "attrCode": "hardware_color", "surface": "星雾锁扣", "targetConceptId": "hw_gold"}
            ],
        }
        prev_g = _preview_args(store, pid, release_snapshot=rel_gold)
        pub_g = review.publish_review_release(store, profile_id=pid, operator="test", release_snapshot=rel_gold, **prev_g)
        assert pub_g["equivalenceCheck"]["equivalent"] is True
        assert transport.call_count == calls_before
        state_gold = _snapshot_ledger_state(store.db_path, pid)
        assert state_gold["groups"][("hardware_color", "", gold_gc)]["hit_count"] == 2
        assert state_gold["groups"][("hardware_color", "", silver_gc)]["hit_count"] == 1
        _assert_a10_pass(store.db_path, pid)

        # Rollback back to hw-base: visual gold restored, exact state parity, zero model calls!
        prev_rb = _preview_args(store, pid, target_release_id="hw-base")
        rb = review.rollback_review_release(store, profile_id=pid, operator="test", target_release_id="hw-base", **prev_rb)
        assert rb["equivalenceCheck"]["equivalent"] is True
        assert transport.call_count == calls_before

        vis_after = fetch_item("pub-vis-overridable")
        assert json.loads(vis_after["attributes_json"])["hardware_color"]["source"] == "image"
        assert json.loads(vis_after["groups_json"])["hardware_color"]["groupCode"] == gold_gc
        assert json.loads(vis_after["trace_json"])["visual"] == vis_trace_before["visual"]
        assert _snapshot_ledger_state(store.db_path, pid) == state_base
        _assert_a10_pass(store.db_path, pid)
    finally:
        await svc.close()
