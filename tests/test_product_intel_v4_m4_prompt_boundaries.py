"""Targeted fictional regressions for v4.2 visual prompt & contrastBoundary boundaries.

Uses only public configuration, fictional listings, synthetic PIL images, and
in-process transports. Never accesses real records, private directories, or network.
"""

from __future__ import annotations

from copy import deepcopy
from itertools import combinations
import json
from pathlib import Path
import re
from unittest.mock import patch

import httpx
import pytest

from product_intel.offline_eval import run_offline_eval_v4
from product_intel.replay_bundle import sha256_json
from product_intel.replay_errors import ReplayIntegrityError
from product_intel.store import ProductIntelStore
from product_intel.v4_jobs import extraction_config
from product_intel.v4_m2_release import compile_m2_release, load_m2_release
from product_intel.v4_profile import (
    V4_VISUAL_PROFILE_DIR,
    compile_v4_bundle,
    compute_bundle_digests,
    export_v4_snapshot_from_store,
    import_v4_bundle_to_store,
    load_v4_bundle_from_dir,
    load_v4_profile_from_store,
    validate_v4_bundle,
)
from product_intel.v4_visual_completion import USER_PROMPT, build_joint_request, visual_protocol
from product_intel.v4_visual_config import validate_visual_release
from test_product_intel_v4_m4_completion import SCHEMA_NAME, URL, listing, png, schema, trial

AFFECTED_SLOTS = {("腕表", "dial_color"), ("腕表", "dial_shape"), ("鞋靴", "color")}

# Frozen pre-change contrastBoundary / visualPrompt for the 3 modified slots.
FROZEN_PRIOR_TEXT = {
    ("腕表", "dial_color"): {
        "contrastBoundary": "排除圈口、指针、刻度、高光和贝母或铺镶本身。白银难分弃权。",
        "visualPrompt": (
            "判断表盘底色主色系（16个标准色或镂空/图案，不含贝母）：中央裸露机械齿轮/摆轮选「镂空」；"
            "明显花卉/动物微绘选「图案」；珍珠母贝盘或镶钻盘按实际可见底色归入对应颜色大类；"
            "白与银反光难分或遮挡偏色一律选「不确定」弃权。"
        ),
    },
    ("腕表", "dial_shape"): {
        "contrastBoundary": "只看正面完整内圈。外壳、透视变形与其他形状弃权。",
        "visualPrompt": "仅按表盘内圈开口几何形状在标准形状中选择，其余形状或斜拍不清一律选「不确定」弃权。",
    },
    ("鞋靴", "color"): {
        "contrastBoundary": "仅主鞋面，排除鞋底、饰条、鞋盒。左右同款可判，多配色不明弃权。",
        "visualPrompt": "依据主体底色与分布，清晰多色拼接才可判拼色。",
    },
}

FROZEN_PRIOR_DIGESTS = {
    "logicConfigDigest": "c5599de42ac7fc9da20f172dd13a2d9cc0ee52a9d67840d1ea3c4f7103064805",
    "extractionPolicyDigest": "0372dd6d41a153d044d714804aa645004ea60c79965cad3015513b97cf5b5033",
    "vocabDigest": "6c263b1ea5dfad486428e39dbafa82c8876d75e8019f818e1dc6f71d047149f4",
    "bundleDigest": "890dbcebb9f2963877637e2a518cdebe38a8ba98291fcb697ca3a5c10577f885",
    "visualContractDigest": "f48f6529aab970ab3d9ae4a69e6f2bb8a14f734b379b1791728c41d1a46dfa33",
}


def _frozen_prior_bundle(current_bundle: dict) -> dict:
    old = deepcopy(current_bundle)
    for branch in old["branches"]:
        cat = branch["routeCanonicalName"]
        for attr in branch["attributes"]:
            key = (cat, attr["code"])
            if key in FROZEN_PRIOR_TEXT:
                attr["imageConfig"].update(FROZEN_PRIOR_TEXT[key])
    for attr in old["rootAttributes"]:
        by_cat = (attr.get("imageConfig") or {}).get("byCategory")
        if by_cat:
            for cat, cfg in by_cat.items():
                key = (cat, attr["code"])
                if key in FROZEN_PRIOR_TEXT:
                    cfg.update(FROZEN_PRIOR_TEXT[key])
    old["digests"] = compute_bundle_digests(old)
    return old


@pytest.fixture(scope="module")
def current_bundle():
    bundle = load_v4_bundle_from_dir(V4_VISUAL_PROFILE_DIR)
    validate_v4_bundle(bundle)
    return bundle


@pytest.fixture(scope="module")
def prior_bundle(current_bundle):
    bundle = _frozen_prior_bundle(current_bundle)
    validate_v4_bundle(bundle)
    return bundle


@pytest.fixture(scope="module")
def current_profile(current_bundle):
    return compile_v4_bundle(current_bundle)


@pytest.fixture(scope="module")
def prior_profile(prior_bundle):
    return compile_v4_bundle(prior_bundle)


@pytest.fixture(scope="module")
def synthetic_release(current_profile):
    return compile_m2_release({"releaseId": "synthetic-boundary-check"}, profile=current_profile)


def _slot_of(profile, category: str, code: str):
    return next(s for s in profile.visual_contract.branches[category] if s.code == code)


def test_only_three_slots_affect_visual_requests_and_contracts(
    current_bundle, prior_bundle, current_profile, prior_profile
):
    # Sanity-check our frozen prior reconstruction matches the pre-change digests exactly.
    for key in ("logicConfigDigest", "extractionPolicyDigest", "vocabDigest", "bundleDigest"):
        assert prior_bundle["digests"][key] == FROZEN_PRIOR_DIGESTS[key]
    assert prior_profile.visual_contract.digest == FROZEN_PRIOR_DIGESTS["visualContractDigest"]

    # Non-visual and invariant digests stay identical.
    assert current_profile.digests["logicConfigDigest"] == prior_profile.digests["logicConfigDigest"]
    assert current_profile.digests["vocabDigest"] == prior_profile.digests["vocabDigest"]
    assert current_profile.digests["lexiconManifestSha256"] == prior_profile.digests["lexiconManifestSha256"]
    assert current_bundle["globalConfig"] == prior_bundle["globalConfig"]
    assert current_profile.pixel_params == prior_profile.pixel_params
    assert current_profile.visual_contract.risk_tokens == prior_profile.visual_contract.risk_tokens
    assert current_profile.visual_contract.manifest() == prior_profile.visual_contract.manifest()

    # Visual policy/contract/bundle digests must reflect the 3 updated slots.
    assert current_profile.digests["extractionPolicyDigest"] != prior_profile.digests["extractionPolicyDigest"]
    assert current_profile.digests["bundleDigest"] != prior_profile.digests["bundleDigest"]
    assert current_profile.visual_contract.digest != prior_profile.visual_contract.digest

    # Route, text templates, and field contracts remain byte-for-byte identical.
    cfg_args = dict(models={"default": "m9", "advanced": "m4"}, request={"temperature": 0}, images=True)
    new_cfg = extraction_config(current_profile, **cfg_args)
    old_cfg = extraction_config(prior_profile, **cfg_args)
    assert new_cfg["routeTemplateDigest"] == old_cfg["routeTemplateDigest"]
    assert new_cfg["textTemplateDigests"] == old_cfg["textTemplateDigests"]
    assert new_cfg["fieldContractsDigest"] == old_cfg["fieldContractsDigest"]

    # Full-category visual templates change only for 腕表 and 鞋靴.
    new_proto = visual_protocol(current_profile)
    old_proto = visual_protocol(prior_profile)
    changed_cats = {cat for cat in new_proto["templates"] if new_proto["templates"][cat] != old_proto["templates"][cat]}
    assert changed_cats == {"腕表", "鞋靴"}

    # Every non-empty visual slot subset across all 6 categories (30 total):
    # - JSON schema is 100% invariant across all 30 subsets.
    # - Prompt/hash changes iff the subset intersects AFFECTED_SLOTS (8 changed, 22 identical).
    changed_subsets = []
    unchanged_subsets = []
    min_px = current_profile.pixel_params["minTargetBoxShortEdgePx"]
    risks = current_profile.visual_contract.risk_tokens
    for category, new_slots in sorted(current_profile.visual_contract.branches.items()):
        old_slots = prior_profile.visual_contract.branches[category]
        for slot_new, slot_old in zip(new_slots, old_slots):
            assert slot_new.code == slot_old.code
            assert slot_new.part == slot_old.part
            assert slot_new.target_region == slot_old.target_region
            assert slot_new.region_description == slot_old.region_description
            assert slot_new.value_field == slot_old.value_field
            assert slot_new.concepts == slot_old.concepts
            assert slot_new.abstain_tokens == slot_old.abstain_tokens
            assert slot_new.observations == slot_old.observations
            assert slot_new.evidence == slot_old.evidence
            if (category, slot_new.code) in AFFECTED_SLOTS:
                assert slot_new.contrast_boundary != slot_old.contrast_boundary
                assert slot_new.visual_prompt != slot_old.visual_prompt
            else:
                assert slot_new.contrast_boundary == slot_old.contrast_boundary
                assert slot_new.visual_prompt == slot_old.visual_prompt

        for size in range(1, len(new_slots) + 1):
            for idxs in combinations(range(len(new_slots)), size):
                ns = tuple(new_slots[i] for i in idxs)
                os_ = tuple(old_slots[i] for i in idxs)
                np, nsc = build_joint_request(ns, risks, min_px)
                op, osc = build_joint_request(os_, risks, min_px)
                assert nsc == osc
                codes = tuple(s.code for s in ns)
                intersects = any((category, c) in AFFECTED_SLOTS for c in codes)
                nh = sha256_json([USER_PROMPT, np, nsc])
                oh = sha256_json([USER_PROMPT, op, osc])
                assert (np != op) is intersects
                assert (nh != oh) is intersects
                (changed_subsets if intersects else unchanged_subsets).append((category, codes))

    assert len(changed_subsets) == 8
    assert len(unchanged_subsets) == 22


def test_three_slot_prompts_and_boundaries_general_and_bounded(current_profile):
    dial_color = _slot_of(current_profile, "腕表", "dial_color")
    assert len(dial_color.contrast_boundary) <= 80
    assert len(dial_color.visual_prompt) <= 160
    combined_dc = dial_color.contrast_boundary + dial_color.visual_prompt
    for token in ("熊猫盘", "反差小盘", "拼色", "指针", "刻度", "阴影", "小面积反射", "虹彩", "偏色", "不确定", "镂空", "图案"):
        assert token in combined_dc
    assert "勿仅取最大块底色" in dial_color.visual_prompt

    dial_shape = _slot_of(current_profile, "腕表", "dial_shape")
    assert len(dial_shape.contrast_boundary) <= 60
    assert len(dial_shape.visual_prompt) <= 120
    combined_ds = dial_shape.contrast_boundary + dial_shape.visual_prompt
    for token in ("完整正视内缘", "外壳", "轻微透视", "长宽近似", "圆形", "酒桶形", "方形", "矩形", "不确定"):
        assert token in combined_ds
    # Strictly no numeric thresholds or invented shape labels.
    assert re.search(r"\d", combined_ds) is None
    assert "长方形" not in combined_ds

    shoe_color = _slot_of(current_profile, "鞋靴", "color")
    assert len(shoe_color.contrast_boundary) <= 70
    assert len(shoe_color.visual_prompt) <= 100
    combined_sc = shoe_color.contrast_boundary + shoe_color.visual_prompt
    for token in ("鞋面主体", "鞋底", "细滚边", "扣带附饰", "背景", "成片明确拼接", "拼色", "不确定"):
        assert token in combined_sc


def test_sqlite_roundtrip_and_public_candidate_release(current_bundle, current_profile, tmp_path):
    store = ProductIntelStore(tmp_path)
    try:
        prof, imported = import_v4_bundle_to_store(store, current_bundle, import_vocab=False)
        reloaded = load_v4_profile_from_store(store, prof["id"], verify_digest=True)
        assert reloaded.digests == imported.digests == current_profile.digests
        assert reloaded.visual_contract == imported.visual_contract == current_profile.visual_contract
        exported = export_v4_snapshot_from_store(store, prof["id"])
        assert exported["digests"] == current_profile.digests
    finally:
        store.close()

    candidate_path = Path("/tmp/m25perf/candidate.json")
    if candidate_path.is_file():
        cand = load_m2_release(candidate_path, profile=current_profile)
        validate_visual_release(current_profile.visual_contract, cand)


@pytest.mark.parametrize(
    "case_name,category,item_fields,slot_edits,expected_values,expected_missing",
    [
        (
            "watch_panda_dial_multicolor_and_frontal_square",
            "腕表",
            {},
            {
                "dial_color": {"observation": "主体多种清晰色块并列或拼接", "primaryHue": "拼色"},
                "dial_shape": {"observation": "完整正视内缘四直角等边", "innerContour": "方形"},
            },
            {"dial_color": ("拼色", "color_multicolor"), "dial_shape": ("方形", "shape_square")},
            (),
        ),
        (
            "watch_iridescent_tinted_dial_and_slight_perspective_abstain",
            "腕表",
            {},
            {
                "dial_color": {"risk": "偏色", "observation": "仅见镶嵌或贝母无法定底色", "primaryHue": "不确定"},
                "dial_shape": {"risk": "透视", "observation": "透视或仅外壳轮廓", "innerContour": "不确定"},
                "strap_material": {"observation": "皮质表面与分层切边同时可见", "materialFamily": "皮革"},
            },
            {"strap_material": ("皮革", "mat_leather")},
            ("dial_color", "dial_shape"),
        ),
        (
            "watch_slight_perspective_cannot_force_rectangular",
            "腕表",
            {},
            {
                "dial_shape": {"risk": "透视", "observation": "完整正视内缘四直角长宽有别", "innerContour": "矩形"},
            },
            {},
            ("dial_shape",),
        ),
        (
            "watch_frontal_clear_rectangular",
            "腕表",
            {},
            {
                "dial_shape": {"observation": "完整正视内缘四直角长宽有别", "innerContour": "矩形"},
            },
            {"dial_shape": ("矩形", "shape_rectangular")},
            (),
        ),
        (
            "shoe_single_upper_ignores_sole_piping_and_ornaments",
            "鞋靴",
            {"title": "虚构单品 白色鞋底"},
            {
                "color": {"observation": "主体连续低明度近黑底", "primaryColor": "黑色"},
                "shoe_style": {"observation": "运动缓震底及包覆支撑结构", "shoeStyle": "运动鞋"},
            },
            {"color": ("黑色", "color_black"), "shoe_style": ("运动鞋", "shoe_style_sneaker")},
            (),
        ),
        (
            "shoe_true_multi_panel_upper_multicolor",
            "鞋靴",
            {},
            {
                "color": {"observation": "主体多种清晰色块并列或拼接", "primaryColor": "拼色"},
            },
            {"color": ("拼色", "color_multicolor")},
            (),
        ),
        (
            "shoe_accessory_tint_only_abstains_while_style_kept",
            "鞋靴",
            {},
            {
                "color": {"observation": "仅见反光或配件着色", "primaryColor": "不确定"},
                "shoe_style": {"observation": "浅口或便鞋鞋面且无运动底", "shoeStyle": "单鞋"},
            },
            {"shoe_style": ("单鞋", "shoe_style_flat")},
            ("color",),
        ),
    ],
)
async def test_fictional_boundary_cases_end_to_end(
    current_profile,
    synthetic_release,
    case_name,
    category,
    item_fields,
    slot_edits,
    expected_values,
    expected_missing,
):
    rec = listing(category, **item_fields)

    def apply_edits(answer):
        for code, patch_map in slot_edits.items():
            answer[code].update(patch_map)

    result, bodies, _ = await trial(current_profile, synthetic_release, record=rec, edit=apply_edits)
    assert result["status"] == "ok", case_name
    assert result["calls"]["calls9bVisual"] == 1
    visual_req = bodies[-1]
    assert schema(visual_req)["name"] == SCHEMA_NAME

    for code, (label, concept_id) in expected_values.items():
        attr = result["attributes"][code]
        assert attr["status"] == "ok" and attr["source"] == "image", (case_name, code)
        assert attr["value"] == label and attr["conceptId"] == concept_id, (case_name, code)
        assert result["groups"][code]["groupCode"], (case_name, code)
    for code in expected_missing:
        assert result["attributes"][code]["status"] == "missing", (case_name, code)
        assert code not in result["groups"], (case_name, code)


async def test_unaffected_single_slot_requests_match_prior_wire_hash(
    current_profile, prior_profile, synthetic_release
):
    prior_release = compile_m2_release({"releaseId": "synthetic-boundary-check"}, profile=prior_profile)
    # Watch with dial_color + dial_shape locked by text -> only strap_material goes to V.
    watch_rec = listing("腕表", properties_map={"表盘颜色": "蓝色", "表盘形状": "圆形"})
    # Shoe with upper color locked by text -> only shoe_style goes to V.
    shoe_rec = listing("鞋靴", properties_map={"颜色": "黑色"})
    # Bag with all 3 slots missing -> unaffected category.
    bag_rec = listing("箱包")

    for rec, expected_slots in [
        (watch_rec, ["strap_material"]),
        (shoe_rec, ["shoe_style"]),
        (bag_rec, ["color", "bag_style", "hardware_color"]),
    ]:
        new_res, new_bodies, _ = await trial(current_profile, synthetic_release, record=rec)
        old_res, old_bodies, _ = await trial(prior_profile, prior_release, record=rec)
        assert new_res["trace"]["visual"]["eligibleCodes"] == expected_slots
        assert old_res["trace"]["visual"]["eligibleCodes"] == expected_slots
        assert new_bodies[-1] == old_bodies[-1]
        assert new_res["trace"]["visual"]["requestHash"] == old_res["trace"]["visual"]["requestHash"]


async def test_frozen_prior_profile_replays_old_bundle_offline(
    current_bundle, prior_bundle, tmp_path
):
    frozen_profile_path = tmp_path / "frozen_prior_profile.json"
    frozen_profile_path.write_text(json.dumps(prior_bundle, ensure_ascii=False), encoding="utf-8")
    release_snap = {"releaseId": "synthetic-replay-base"}
    rows = [
        dict(id="w1", datasetName="std_sku_products", payload=listing("腕表")["item"], images=[URL]),
        dict(id="s1", datasetName="std_sku_products", payload=listing("鞋靴")["item"], images=[URL]),
        dict(id="b1", datasetName="std_sku_products", payload=listing("箱包")["item"], images=[URL]),
    ]
    bundle_db = tmp_path / "old_record.db"

    def serve(_req):
        return httpx.Response(200, content=png())

    recorded = await run_offline_eval_v4(
        profile_bundle=prior_bundle,
        m2_release_path=release_snap,
        include_images=True,
        records=rows,
        mode="mock",
        record_db_path=bundle_db,
        image_transport=httpx.MockTransport(serve),
        persist_result=False,
        export_predictions_path=tmp_path / "recorded.jsonl",
    )
    assert recorded["summary"]["failedRecords"] == 0
    assert recorded["callStats"]["calls9bVisual"] == 3

    # Old bundle MUST replay cleanly offline when supplied with its frozen profile.json.
    loaded_frozen = json.loads(frozen_profile_path.read_text(encoding="utf-8"))
    with patch("socket.socket.connect", side_effect=AssertionError("network")):
        replayed = await run_offline_eval_v4(
            profile_bundle=loaded_frozen,
            m2_release_path=release_snap,
            visual_plan_release=release_snap,
            include_images=True,
            mode="replay",
            replay_db_path=bundle_db,
            strict_manifest_records=True,
            work_dir=tmp_path / "replay_old",
            keep_work_dir=True,
            export_predictions_path=tmp_path / "replayed.jsonl",
        )
    assert replayed["replayParity"]["matchedRecords"] == 3
    assert replayed["callStats"] == recorded["callStats"]
    assert (tmp_path / "replayed.jsonl").read_bytes() == (tmp_path / "recorded.jsonl").read_bytes()

    # Replaying the old bundle against the updated profile directory must reject cleanly.
    with patch("socket.socket.connect", side_effect=AssertionError("network")):
        with pytest.raises(ReplayIntegrityError, match="incompatible|mismatch"):
            await run_offline_eval_v4(
                v4_profile_dir=V4_VISUAL_PROFILE_DIR,
                m2_release_path=release_snap,
                visual_plan_release=release_snap,
                include_images=True,
                mode="replay",
                replay_db_path=bundle_db,
                strict_manifest_records=True,
                work_dir=tmp_path / "replay_mismatch",
            )

    # New bundle recorded with updated profile also replays cleanly offline.
    new_db = tmp_path / "new_record.db"
    recorded_new = await run_offline_eval_v4(
        v4_profile_dir=V4_VISUAL_PROFILE_DIR,
        m2_release_path=release_snap,
        include_images=True,
        records=rows,
        mode="mock",
        record_db_path=new_db,
        image_transport=httpx.MockTransport(serve),
        persist_result=False,
        export_predictions_path=tmp_path / "new_recorded.jsonl",
    )
    assert recorded_new["summary"]["failedRecords"] == 0
    with patch("socket.socket.connect", side_effect=AssertionError("network")):
        replayed_new = await run_offline_eval_v4(
            v4_profile_dir=V4_VISUAL_PROFILE_DIR,
            m2_release_path=release_snap,
            visual_plan_release=release_snap,
            include_images=True,
            mode="replay",
            replay_db_path=new_db,
            strict_manifest_records=True,
            work_dir=tmp_path / "replay_new",
            export_predictions_path=tmp_path / "new_replayed.jsonl",
        )
    assert replayed_new["replayParity"]["matchedRecords"] == 3
    assert replayed_new["callStats"] == recorded_new["callStats"]
    assert (tmp_path / "new_replayed.jsonl").read_bytes() == (tmp_path / "new_recorded.jsonl").read_bytes()
