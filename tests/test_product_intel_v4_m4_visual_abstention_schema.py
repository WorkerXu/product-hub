"""Regressions for 2026-12-15 M4 v4.2 visual slot abstention & color schema tightening.

Uses only public configuration, completely fictional listings, synthetic PIL images,
and in-process transports. Never accesses real records, private directories, or network.
"""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
import httpx
import pytest

from backend.product_intel_routes import create_product_intel_router
from product_intel.mock_model import MockModelTransport
from product_intel.offline_eval import run_offline_eval_v4
from product_intel.schemas import AttributeUpsertRequest
from product_intel.service import ProductIntelService
from product_intel.store import ProductIntelStore
from product_intel.v4_export import result_to_prediction_record
from product_intel.v4_m2_release import compile_m2_release
from product_intel.v4_profile import (
    DEFAULT_V4_PROFILE_DIR,
    V4_VISUAL_PROFILE_DIR,
    V4ProfileValidationError,
    _canonical_digest,
    compile_v4_bundle,
    compute_bundle_digests,
    export_v4_snapshot_from_store,
    import_v4_bundle_to_store,
    load_v4_bundle_from_dir,
    load_v4_profile_from_store,
    validate_v4_bundle,
)
from product_intel.v4_visual_config import apply_image_configs
from test_product_intel_v4_m4_completion import URL, listing, png, trial
from tools.attr_eval.lexicon import load_lexicon
from tools.attr_eval.schema import GoldRecord, GoldSlot, PredictionRecord
from tools.attr_eval.score import score_a2_a3_a5


V41_EXTRACTION_POLICY_DIGEST = "a6b2e04dd5345d26c37009c66497c81cca17f4baa40617da84a226311a71945d"
V41_BUNDLE_DIGEST = "29da500796bdf6ceb87a4f10da1a050f59119140443628b799780e43289a3c78"
DOMAINS_DIGEST = "71043eb7d185a8bf343caed8491402964aeb0cc168c708bac7a1aee8643f1a6f"

LEGACY_15CELL_F48F_DIGESTS = {
    "logicConfigDigest": "c5599de42ac7fc9da20f172dd13a2d9cc0ee52a9d67840d1ea3c4f7103064805",
    "extractionPolicyDigest": "0372dd6d41a153d044d714804aa645004ea60c79965cad3015513b97cf5b5033",
    "vocabDigest": "6c263b1ea5dfad486428e39dbafa82c8876d75e8019f818e1dc6f71d047149f4",
    "bundleDigest": "890dbcebb9f2963877637e2a518cdebe38a8ba98291fcb697ca3a5c10577f885",
    "visualContractDigest": "f48f6529aab970ab3d9ae4a69e6f2bb8a14f734b379b1791728c41d1a46dfa33",
}

LEGACY_15CELL_AD4B_DIGESTS = {
    "logicConfigDigest": "c5599de42ac7fc9da20f172dd13a2d9cc0ee52a9d67840d1ea3c4f7103064805",
    "extractionPolicyDigest": "9a821bb27fd21c6dd6e74402fdcfc087f2eccfc3561042fe3208c4cffd00aa2b",
    "vocabDigest": "6c263b1ea5dfad486428e39dbafa82c8876d75e8019f818e1dc6f71d047149f4",
    "bundleDigest": "6e13e6258eca2eba92accf2e4b02029b9d6223fb7ba2dbdecbe61938acfe7394",
    "visualContractDigest": "ad4b5efd3c3c81e33d25276f50c37e3d057a791e3257452495dda248f1860241",
}

_LEGACY_3_IMAGE_CONFIGS = {
    "dial_color": {
        "valueField": "primaryHue",
        "visualSchema": {
            "type": "object",
            "properties": {
                "primaryHue": {
                    "type": "string",
                    "enum": [
                        "黑色", "白色", "灰色", "蓝色", "红色", "粉色", "紫色", "绿色",
                        "黄色", "橙色", "棕色", "米色", "金色", "玫瑰金色", "银色", "拼色",
                        "镂空", "图案", "不确定",
                    ],
                }
            },
        },
        "abstainToken": "不确定",
        "abstainTokens": ["不确定"],
        "observationValueRules": [
            {"when": {"observation": "unknown"}, "abstain": True},
            {"when": {"observation": "仅见镶嵌或贝母无法定底色"}, "abstain": True},
            {"when": {"observation": "主体连续低明度近黑底"}, "value": "黑色"},
            {"when": {"observation": "主体稳定高明度白底无金属反射"}, "value": "白色"},
            {"when": {"observation": "主体中性灰阶底"}, "value": "灰色"},
            {"when": {"observation": "主体蓝系底色连续"}, "value": "蓝色"},
            {"when": {"observation": "主体红系底色连续"}, "value": "红色"},
            {"when": {"observation": "主体浅粉调底色连续"}, "value": "粉色"},
            {"when": {"observation": "主体紫系底色连续"}, "value": "紫色"},
            {"when": {"observation": "主体绿系底色连续"}, "value": "绿色"},
            {"when": {"observation": "主体黄系底色连续"}, "value": "黄色"},
            {"when": {"observation": "主体橙系底色连续"}, "value": "橙色"},
            {"when": {"observation": "主体棕褐底色连续"}, "value": "棕色"},
            {"when": {"observation": "主体浅米暖中性底连续"}, "value": "米色"},
            {"when": {"observation": "主体稳定黄金调金属底"}, "value": "金色"},
            {"when": {"observation": "主体稳定粉金调金属底"}, "value": "玫瑰金色"},
            {"when": {"observation": "主体冷银金属底且反光外仍可辨"}, "value": "银色"},
            {"when": {"observation": "主体多种清晰色块并列或拼接"}, "value": "拼色"},
            {"when": {"observation": "内圈盘面开孔可见机芯"}, "value": "镂空"},
            {"when": {"observation": "内圈盘面以具象绘图为主"}, "value": "图案"},
        ],
    },
    "dial_shape": {
        "valueField": "innerContour",
        "visualSchema": {
            "type": "object",
            "properties": {"innerContour": {"type": "string", "enum": ["圆形", "方形", "矩形", "酒桶形", "不确定"]}},
        },
        "abstainToken": "不确定",
        "abstainTokens": ["不确定"],
        "observationValueRules": [
            {"when": {"observation": "unknown"}, "abstain": True},
            {"when": {"observation": "透视或仅外壳轮廓"}, "abstain": True},
            {"when": {"observation": "完整正视内缘等径圆弧"}, "value": "圆形"},
            {"when": {"observation": "完整正视内缘四直角等边"}, "value": "方形"},
            {"when": {"observation": "完整正视内缘四直角长宽有别"}, "value": "矩形"},
            {"when": {"observation": "完整正视内缘上下平直两侧外弧"}, "value": "酒桶形"},
        ],
    },
    "hardware_color": {
        "valueField": "hardwareColor",
        "visualSchema": {
            "type": "object",
            "properties": {
                "hardwareColor": {
                    "type": "string",
                    "enum": ["金色", "银色", "玫瑰金色", "黑色", "灰色", "拼色", "无金属", "不确定"],
                }
            },
        },
        "abstainToken": "不确定",
        "abstainTokens": ["不确定"],
        "observationValueRules": [
            {"when": {"observation": "unknown"}, "abstain": True},
            {"when": {"observation": "装配区局部或投色"}, "abstain": True},
            {"when": {"observation": "扣件稳定黄金调"}, "value": "金色"},
            {"when": {"observation": "扣件稳定冷银调"}, "value": "银色"},
            {"when": {"observation": "扣件稳定粉金调"}, "value": "玫瑰金色"},
            {"when": {"observation": "扣件稳定黑调"}, "value": "黑色"},
            {"when": {"observation": "扣件稳定枪灰调"}, "value": "灰色"},
            {"when": {"observation": "多种金属色分别位于独立装配处"}, "value": "拼色"},
            {"when": {"observation": "完整装配区全为皮或织物且无外露金属"}, "value": "无金属"},
        ],
    },
}

_LEGACY_COLOR_IMAGE_CONFIG = {
    "valueField": "primaryColor",
    "visualSchema": {
        "type": "object",
        "properties": {
            "primaryColor": {
                "type": "string",
                "enum": [
                    "黑色", "白色", "灰色", "银色", "金色", "玫瑰金色", "蓝色", "绿色",
                    "红色", "粉色", "紫色", "黄色", "橙色", "棕色", "米色", "拼色", "不确定",
                ],
            }
        },
    },
    "abstainToken": "不确定",
    "abstainTokens": ["不确定"],
    "observationValueRules": [
        {"when": {"observation": "unknown"}, "abstain": True},
        {"when": {"observation": "仅见反光或配件着色"}, "abstain": True},
        {"when": {"observation": "主体连续低明度近黑底"}, "value": "黑色"},
        {"when": {"observation": "主体稳定高明度白底无金属反射"}, "value": "白色"},
        {"when": {"observation": "主体中性灰阶底"}, "value": "灰色"},
        {"when": {"observation": "主体冷银金属底且反光外仍可辨"}, "value": "银色"},
        {"when": {"observation": "主体稳定黄金调金属底"}, "value": "金色"},
        {"when": {"observation": "主体稳定粉金调金属底"}, "value": "玫瑰金色"},
        {"when": {"observation": "主体蓝系底色连续"}, "value": "蓝色"},
        {"when": {"observation": "主体绿系底色连续"}, "value": "绿色"},
        {"when": {"observation": "主体红系底色连续"}, "value": "红色"},
        {"when": {"observation": "主体浅粉调底色连续"}, "value": "粉色"},
        {"when": {"observation": "主体紫系底色连续"}, "value": "紫色"},
        {"when": {"observation": "主体黄系底色连续"}, "value": "黄色"},
        {"when": {"observation": "主体橙系底色连续"}, "value": "橙色"},
        {"when": {"observation": "主体棕褐底色连续"}, "value": "棕色"},
        {"when": {"observation": "主体浅米暖中性底连续"}, "value": "米色"},
        {"when": {"observation": "主体多种清晰色块并列或拼接"}, "value": "拼色"},
    ],
}

_LEGACY_3_BRANCH_CONFIGS = {
    ("腕表", "dial_color"): {
        "part": "dial",
        "targetRegion": "dial",
        "regionDescription": "inner watch dial face inside the bezel",
        "contrastBoundary": "排除圈口、指针、刻度、阴影、高光和贝母或铺镶本身；多个稳定反差小盘属盘面拼色，小面积反射或虹彩受周边材质偏色难定底色及白银难分弃权。",
        "visualPrompt": "判断表盘底色（16标准色或镂空/图案，不含贝母）：裸露齿轮/摆轮选「镂空」；明显具象微绘选「图案」；主底配多个稳定反差小盘（熊猫盘）或明确多色拼接选「拼色」，勿仅取最大块底色，指针/刻度/阴影不算拼色；贝母或镶钻盘按真实底色判，小面积反射、虹彩受周边材质偏色或白银难分选「不确定」弃权。",
        "textEvidence": {
            "labels": ["盘面底色", "表盘底色", "盘面色", "盘色"],
            "patterns": [
                "(?:表盘|盘面)(?:底色|颜色)?[:： ]*((?:[\\u4e00-\\u9fffA-Za-z]{1,8}色|[红橙黄绿青蓝紫黑白灰金银粉棕]|拼色))",
                "([\\w]{1,8}色|[红蓝绿灰黑白金银粉棕紫])(?:表盘|盘面|盘)",
            ],
            "ignoreValues": [
                "(?:天然)?(?:珍珠母贝|珍珠贝母|贝母|母贝|满钻|密镶钻石?|钻石|镶钻|带钻|钻)(?:表盘|盘面|盘)?",
                "(?:表盘|盘面)(?:满钻|镶钻|贝母|密镶钻石?)",
                "(?:圆形|矩形|方形|长方形|酒桶形|枕形|椭圆形|八角形)(?:表盘|盘面|盘)?",
            ],
            "otherParts": ["表壳|表圈|表带|表链|表扣|指针|时标|刻度|表冠|外圈|表镜|表底|圈口"],
        },
    },
    ("腕表", "dial_shape"): {
        "part": "dial",
        "targetRegion": "dial",
        "regionDescription": "inner watch dial glass contour",
        "contrastBoundary": "只看完整正视内缘，排除外壳与表圈；轻微透视变形、长宽近似难辨方矩与其他外形一律弃权。",
        "visualPrompt": "仅看完整正视的表盘内缘。等径圆弧选「圆形」，上下平直两侧外弧选「酒桶形」，四直角且四边明确等长选「方形」，四直角且长宽明显有别选「矩形」。轻微透视、斜拍、长宽近似难辨方矩、轮廓模糊或其余形状选「不确定」。",
        "textEvidence": {
            "labels": ["盘面形状", "内圈形状", "盘形"],
            "patterns": [
                "([\\w]{1,6}形|圆|方|酒桶|椭圆|枕|八角)(?:表盘|盘面|盘)",
                "(?:表盘|内圈|盘面)[:： ]*(?:呈|为)?([\\w]{1,6}形|圆|方|酒桶|椭圆|枕|八角)",
            ],
            "otherParts": ["表壳|表圈|外壳"],
        },
    },
    ("箱包", "hardware_color"): {
        "part": "hardware",
        "targetRegion": "hardware",
        "regionDescription": "bag metal clasps, buckles, zipper pulls, or chain hardware connectors",
        "contrastBoundary": "看扣件、拉链头、链条连接件本体。排除包身投色与反光。仅完整装配区可判无金属。",
        "visualPrompt": "仅依据可见结构与观察枚举判定，区分线索不足须弃权。",
        "textEvidence": {
            "labels": ["五金色", "扣件颜色", "金属配件颜色"],
            "patterns": [
                "(?:五金|包扣|锁扣|扣件|拉链头|链条|金属件)(?:颜色|为|是|呈|[:： ])*((?:[\\u4e00-\\u9fffA-Za-z]{1,8}色|[红橙黄绿青蓝紫黑白灰金银粉棕]|拼色)|钯金|枪灰|浅金|淡金|香槟金)",
                "((?:[\\u4e00-\\u9fffA-Za-z]{1,8}色|[红橙黄绿青蓝紫黑白灰金银粉棕]|拼色)|枪灰|钯金)(?:五金|包扣|锁扣|扣件|扣|拉链头|金属件|链条)",
            ],
            "otherParts": ["包身|外层|内衬"],
            "negative": ["无五金|无金属|没有五金|不含五金|无外露金属"],
        },
    },
}

_LEGACY_AD4B_COLOR_TEXT = {
    "箱包": {
        "contrastBoundary": "仅包身外层，排除链扣、内衬、吊牌、包挂和背景。",
        "visualPrompt": "依据主体底色与分布，清晰多色拼接才可判拼色。",
    },
    "首饰/饰品": {
        "contrastBoundary": "仅主体表面，排除光斑、底座投影、皮肤。多金属色并列选拼色，禁推材质。",
        "visualPrompt": "依据主体底色与分布，清晰多色拼接才可判拼色。",
    },
    "服装": {
        "contrastBoundary": "仅所售衣物主体，排除肌肤、内搭、其他衣物和背景。",
        "visualPrompt": "依据主体底色与分布，清晰多色拼接才可判拼色。",
    },
    "鞋靴": {
        "contrastBoundary": "仅看鞋面主体，排除鞋底、细滚边、饰条、扣带附饰、鞋盒与背景，勿混算成拼色；左右同款可判，多配色不明弃权。",
        "visualPrompt": "仅依鞋面主体底色在16标准色中判定：只按鞋面主体成片明确拼接多色选「拼色」，鞋底、细滚边、扣带附饰或背景异色均不算拼色；遮挡偏色或配色不明选「不确定」弃权。",
    },
    "配饰": {
        "contrastBoundary": "仅所售配饰，眼镜只看镜框，排除镜片、搭配衣物与宿主物。",
        "visualPrompt": "依据主体底色与分布，清晰多色拼接才可判拼色。",
    },
}

_LEGACY_F48F_PATCH_TEXT = {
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


def build_frozen_15cell_v42_bundle(variant: str = "ad4b5efd") -> dict:
    """Reconstruct a historical frozen 15-cell v4.2 expanded bundle JSON offline."""
    assert variant in ("ad4b5efd", "f48f6529")
    overlay = json.loads((V4_VISUAL_PROFILE_DIR / "profile.json").read_text(encoding="utf-8"))
    overlay.pop("disabledVisualSlots", None)
    overlay["imageConfigs"].update(deepcopy(_LEGACY_3_IMAGE_CONFIGS))
    overlay["imageConfigs"]["color"] = deepcopy(_LEGACY_COLOR_IMAGE_CONFIG)
    for (cat, code), cfg in _LEGACY_3_BRANCH_CONFIGS.items():
        overlay["branchImageConfigs"][cat][code] = deepcopy(cfg)
    for cat, text_patch in _LEGACY_AD4B_COLOR_TEXT.items():
        color_cfg = overlay["branchImageConfigs"][cat]["color"]
        for k in ("visualSchema", "abstainTokens", "observationValueRules"):
            color_cfg.pop(k, None)
        color_cfg.update(text_patch)
    if variant == "f48f6529":
        for (cat, code), text_patch in _LEGACY_F48F_PATCH_TEXT.items():
            overlay["branchImageConfigs"][cat][code].update(text_patch)

    base = load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR, lexicon_dir="docs/attr-vocab/v3.0.9")
    base["schemaVersion"] = overlay["schemaVersion"]
    base["globalConfig"].update(deepcopy(overlay["globalConfig"]))
    base["globalConfig"]["publicLexiconPath"] = overlay["globalConfig"]["publicLexiconPath"]
    apply_image_configs(overlay, base["rootAttributes"], base["branches"])
    base["digests"] = compute_bundle_digests(base)
    return base


@pytest.fixture(scope="module")
def current_bundle():
    b = load_v4_bundle_from_dir(V4_VISUAL_PROFILE_DIR)
    validate_v4_bundle(b)
    return b


@pytest.fixture(scope="module")
def current_profile(current_bundle):
    return compile_v4_bundle(current_bundle)


@pytest.fixture(scope="module")
def release(current_profile):
    return compile_m2_release({"releaseId": "synthetic-v42-12cell"}, profile=current_profile)


# (a) v4.1 invariance + domains.json invariance + legacy 15-cell extractionPolicyDigest invariance
def test_a_v41_domains_and_legacy_digests_unchanged():
    v41 = load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR)
    assert v41["digests"]["extractionPolicyDigest"] == V41_EXTRACTION_POLICY_DIGEST
    assert v41["digests"]["bundleDigest"] == V41_BUNDLE_DIGEST

    domains = json.loads((V4_VISUAL_PROFILE_DIR / "domains.json").read_text(encoding="utf-8"))
    assert _canonical_digest(domains) == DOMAINS_DIGEST

    for variant, expected in (("f48f6529", LEGACY_15CELL_F48F_DIGESTS), ("ad4b5efd", LEGACY_15CELL_AD4B_DIGESTS)):
        frozen = build_frozen_15cell_v42_bundle(variant)
        compiled = compile_v4_bundle(frozen)
        for key in ("logicConfigDigest", "extractionPolicyDigest", "vocabDigest", "bundleDigest"):
            assert frozen["digests"][key] == expected[key]
        assert compiled.visual_contract.digest == expected["visualContractDigest"]
        assert len(compiled.visual_contract.manifest()) == 15


# (b) Legacy frozen 15-cell v4.2 bundle JSON compiles and replays 100% offline
@pytest.mark.parametrize("variant", ["f48f6529", "ad4b5efd"])
async def test_b_legacy_15cell_frozen_bundle_compiles_and_replays_offline(variant, tmp_path):
    frozen = build_frozen_15cell_v42_bundle(variant)
    expected = LEGACY_15CELL_F48F_DIGESTS if variant == "f48f6529" else LEGACY_15CELL_AD4B_DIGESTS
    frozen_path = tmp_path / f"frozen_{variant}.json"
    frozen_path.write_text(json.dumps(frozen, ensure_ascii=False), encoding="utf-8")

    reloaded_json = json.loads(frozen_path.read_text(encoding="utf-8"))
    compiled = compile_v4_bundle(reloaded_json)
    assert compiled.visual_contract.digest == expected["visualContractDigest"]
    assert len(compiled.visual_contract.manifest()) == 15
    watch_codes = {s.code for s in compiled.visual_contract.branches["腕表"]}
    bag_codes = {s.code for s in compiled.visual_contract.branches["箱包"]}
    assert watch_codes == {"dial_color", "dial_shape", "strap_material"}
    assert bag_codes == {"color", "bag_style", "hardware_color"}
    color_slot = next(s for s in compiled.visual_contract.branches["箱包"] if s.code == "color")
    assert "玫瑰金色" in color_slot.concepts

    rows = [
        dict(id="w-legacy", datasetName="std_sku_products", payload=listing("腕表")["item"], images=[URL]),
        dict(id="b-legacy", datasetName="std_sku_products", payload=listing("箱包")["item"], images=[URL]),
        dict(id="s-legacy", datasetName="std_sku_products", payload=listing("鞋靴")["item"], images=[URL]),
    ]
    rel_snap = {"releaseId": f"legacy-replay-{variant}"}
    db = tmp_path / f"{variant}.db"
    recorded = await run_offline_eval_v4(
        profile_bundle=reloaded_json,
        m2_release_path=rel_snap,
        include_images=True,
        records=rows,
        mode="mock",
        record_db_path=db,
        image_transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=png())),
        persist_result=False,
        export_predictions_path=tmp_path / f"{variant}_rec.jsonl",
    )
    assert recorded["summary"]["failedRecords"] == 0
    assert recorded["callStats"]["calls9bVisual"] == 3

    with patch("socket.socket.connect", side_effect=AssertionError("network")):
        replayed = await run_offline_eval_v4(
            profile_bundle=reloaded_json,
            m2_release_path=rel_snap,
            visual_plan_release=rel_snap,
            include_images=True,
            mode="replay",
            replay_db_path=db,
            strict_manifest_records=True,
            work_dir=tmp_path / f"work_{variant}",
            export_predictions_path=tmp_path / f"{variant}_rep.jsonl",
        )
    assert replayed["replayParity"]["matchedRecords"] == 3
    assert replayed["callStats"] == recorded["callStats"]
    assert (tmp_path / f"{variant}_rep.jsonl").read_bytes() == (tmp_path / f"{variant}_rec.jsonl").read_bytes()


# (c) New v4.2 compiles 12 slots; 3 disabled slots skip image & V when only missing, yet extract/group from text
async def test_c_new_v42_12_slots_skip_image_and_v_for_disabled_slots_but_keep_text(current_profile, release):
    assert len(current_profile.visual_contract.manifest()) == 12
    assert [s.code for s in current_profile.visual_contract.branches["腕表"]] == ["strap_material"]
    assert [s.code for s in current_profile.visual_contract.branches["箱包"]] == ["color", "bag_style"]

    # 1. Watch missing ONLY dial_color & dial_shape (strap_material locked by structured/text): zero image fetch, zero V
    watch_only_disabled_missing = dict(
        recordId="watch-no-v",
        sourceDataset="xbiao_watch_products",
        images=[URL],
        item=dict(bracelet_material="精钢", movement_type="自动机械"),
    )
    res_w, bodies_w, reqs_w = await trial(current_profile, release, record=watch_only_disabled_missing)
    assert res_w["status"] == "ok" and res_w["category"] == "腕表"
    assert res_w["trace"]["visual"]["eligibleCodes"] == []
    assert res_w["calls"]["calls9bVisual"] == 0
    assert reqs_w == []
    pred_w = result_to_prediction_record(res_w)
    assert pred_w["attributes"]["dial_color"] == "MISSING"
    assert pred_w["attributes"]["dial_shape"] == "MISSING"
    assert res_w["attributes"]["strap_material"]["value"] == "精钢"

    # 2. Bag missing ONLY hardware_color (color & bag_style present): zero image fetch, zero V
    bag_only_hw_missing = listing("箱包", title="星雾 双肩包", properties_map={"颜色": "黑色"})
    res_b, bodies_b, reqs_b = await trial(
        current_profile, release, record=bag_only_hw_missing, allow_visual_routing=False, allow_visual_completion=True
    )
    assert res_b["status"] == "ok" and res_b["category"] == "箱包"
    assert res_b["trace"]["visual"]["eligibleCodes"] == []
    assert res_b["calls"]["calls9bVisual"] == 0
    assert reqs_b == []
    pred_b = result_to_prediction_record(res_b)
    assert pred_b["attributes"]["hardware_color"] == "MISSING"

    # 3. Text/structured evidence for all 3 disabled slots still extracts and groups normally
    watch_text_evidenced = dict(
        recordId="watch-text-ok",
        sourceDataset="xbiao_watch_products",
        images=[URL],
        item=dict(dial_color="蓝色", dial_shape="圆形", bracelet_material="精钢"),
    )
    res_wt, _, reqs_wt = await trial(current_profile, release, record=watch_text_evidenced)
    assert reqs_wt == [] and res_wt["calls"]["calls9bVisual"] == 0
    assert res_wt["attributes"]["dial_color"]["status"] == "ok"
    assert res_wt["attributes"]["dial_color"]["value"] == "蓝色"
    assert res_wt["groups"]["dial_color"]["groupCode"]
    assert res_wt["attributes"]["dial_shape"]["status"] == "ok"
    assert res_wt["attributes"]["dial_shape"]["value"] == "圆形"
    assert res_wt["groups"]["dial_shape"]["groupCode"]

    bag_text_evidenced = listing("箱包", title="星雾 双肩包", properties_map={"颜色": "黑色", "五金颜色": "金扣"})
    res_bt, _, reqs_bt = await trial(
        current_profile, release, record=bag_text_evidenced, allow_visual_routing=False, allow_visual_completion=True
    )
    assert reqs_bt == [] and res_bt["calls"]["calls9bVisual"] == 0
    assert res_bt["attributes"]["hardware_color"]["status"] == "ok"
    assert res_bt["attributes"]["hardware_color"]["value"] == "金色"
    assert res_bt["groups"]["hardware_color"]["groupCode"]


# (d) Main color removes 玫瑰金色; warm-reflection & shoe sole/trim abstention tokens & rules export MISSING
@pytest.mark.parametrize(
    "category,sibling_code,patch_color,expected_reason",
    [
        ("箱包", "bag_style", {"observation": "粉金或暖光金属反光致金红粉铜色温难辨", "primaryColor": "暖反光色温难辨"}, "abstain_token"),
        ("箱包", "bag_style", {"observation": "粉金或暖光金属反光致金红粉铜色温难辨", "primaryColor": "金色"}, "negative_rule"),
        ("首饰/饰品", "jewelry_style", {"observation": "粉金或暖光金属反光致金红粉铜色温难辨", "primaryColor": "暖反光色温难辨"}, "abstain_token"),
        ("服装", "apparel_style", {"observation": "粉金或暖光金属反光致金红粉铜色温难辨", "primaryColor": "暖反光色温难辨"}, "abstain_token"),
        ("配饰", "accessory_style", {"observation": "粉金或暖光金属反光致金红粉铜色温难辨", "primaryColor": "暖反光色温难辨"}, "abstain_token"),
        ("鞋靴", "shoe_style", {"observation": "粉金或暖光金属反光致金红粉铜色温难辨", "primaryColor": "暖反光色温难辨"}, "abstain_token"),
        ("鞋靴", "shoe_style", {"observation": "单色鞋面配异色鞋底或细饰边易混拼色", "primaryColor": "鞋底或细饰边异色"}, "abstain_token"),
        ("鞋靴", "shoe_style", {"observation": "单色鞋面配异色鞋底或细饰边易混拼色", "primaryColor": "拼色"}, "negative_rule"),
    ],
)
async def test_d_color_schema_tightening_and_explicit_abstention_tokens(
    current_profile, release, category, sibling_code, patch_color, expected_reason
):
    cslot = next(s for s in current_profile.visual_contract.branches[category] if s.code == "color")
    assert "玫瑰金色" not in cslot.concepts
    assert "玫瑰金色" not in cslot.abstain_tokens
    assert "暖反光色温难辨" in cslot.abstain_tokens
    if category == "鞋靴":
        assert "鞋底或细饰边异色" in cslot.abstain_tokens
    else:
        assert "鞋底或细饰边异色" not in cslot.abstain_tokens

    res, _, _ = await trial(
        current_profile,
        release,
        record=listing(category),
        edit=lambda ans: ans["color"].update(patch_color),
    )
    assert res["status"] == "ok"
    assert res["trace"]["visual"]["slots"]["color"]["accepted"] is False
    assert res["trace"]["visual"]["slots"]["color"]["visualReason"] == expected_reason
    assert res["attributes"]["color"]["status"] == "missing"
    assert "color" not in res["groups"]
    pred = result_to_prediction_record(res)
    assert pred["attributes"]["color"] == "MISSING"
    assert pred["groups"]["color"] is None
    # Sibling slot on the same image remains accepted!
    assert res["attributes"][sibling_code]["status"] == "ok"
    assert res["attributes"][sibling_code]["source"] == "image"


async def test_d_rose_gold_rejected_at_schema_boundary(current_profile, release):
    res, _, _ = await trial(
        current_profile,
        release,
        record=listing("箱包"),
        edit=lambda ans: ans["color"].update(primaryColor="玫瑰金色"),
    )
    assert res["status"] == "failed"
    assert res["failedStep"] == "visual"
    assert res["errorType"] == "schema_error"


# (e) API / SQLite roundtrip + generic overlay validation (root attr branch disable & invalid configs)
async def test_e_api_sqlite_roundtrip_and_generic_overlay_validation(current_bundle, current_profile, tmp_path):
    svc = ProductIntelService(tmp_path, transport=MockModelTransport())
    store = svc.store
    try:
        prof, imported = import_v4_bundle_to_store(store, current_bundle)
        pid = prof["id"]
        app = FastAPI()
        app.include_router(create_product_intel_router(svc))
        api = "/desktop/product-intel"
        url = f"{api}/profiles/{pid}/attributes"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            client.headers["X-Product-Hub-CSRF"] = (await client.get(api + "/csrf-token")).json()["csrfToken"]
            for node in store.get_profile_tree(pid)["nodes"]:
                for definition in node["attributes"]:
                    payload = {k: v for k, v in definition.items() if k in AttributeUpsertRequest.model_fields}
                    resp = await client.post(url, json=payload)
                    assert resp.status_code == 200, resp.text
        snapshot = export_v4_snapshot_from_store(store, pid)
        reloaded = load_v4_profile_from_store(store, pid, verify_digest=True)
        assert snapshot["digests"] == imported.digests == reloaded.digests == current_profile.digests
        assert reloaded.visual_contract == imported.visual_contract == current_profile.visual_contract
        shoe_color = next(s for s in reloaded.visual_contract.branches["鞋靴"] if s.code == "color")
        assert shoe_color.abstain_tokens == ("不确定", "暖反光色温难辨", "鞋底或细饰边异色")
    finally:
        await svc.close()

    # Generic overlay: disabling an inherited root attribute's visual slot on ONLY one branch (箱包.color)
    overlay_root_disable = json.loads((V4_VISUAL_PROFILE_DIR / "profile.json").read_text(encoding="utf-8"))
    overlay_root_disable["disabledVisualSlots"]["箱包"].append("color")
    del overlay_root_disable["branchImageConfigs"]["箱包"]["color"]
    base = load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR, lexicon_dir="docs/attr-vocab/v3.0.9")
    base["schemaVersion"] = overlay_root_disable["schemaVersion"]
    base["globalConfig"].update(overlay_root_disable["globalConfig"])
    apply_image_configs(overlay_root_disable, base["rootAttributes"], base["branches"])
    base["digests"] = compute_bundle_digests(base)
    compiled_root_dis = compile_v4_bundle(base)
    assert [s.code for s in compiled_root_dis.visual_contract.branches["箱包"]] == ["bag_style"]
    assert "color" in {s.code for s in compiled_root_dis.visual_contract.branches["配饰"]}
    assert compiled_root_dis.branches_by_category["箱包"].effective_attrs_by_code["color"]["imagePolicy"] == "never"
    store2 = ProductIntelStore(tmp_path / "root_dis")
    try:
        p2, imp2 = import_v4_bundle_to_store(store2, base, import_vocab=False)
        rel2 = load_v4_profile_from_store(store2, p2["id"], verify_digest=True)
        assert rel2.visual_contract == imp2.visual_contract == compiled_root_dis.visual_contract
    finally:
        store2.close()

    # Invalid overlay cases must raise V4ProfileValidationError
    def run_bad_overlay(mutate_overlay):
        ov = json.loads((V4_VISUAL_PROFILE_DIR / "profile.json").read_text(encoding="utf-8"))
        mutate_overlay(ov)
        b = load_v4_bundle_from_dir(DEFAULT_V4_PROFILE_DIR, lexicon_dir="docs/attr-vocab/v3.0.9")
        with pytest.raises(V4ProfileValidationError):
            apply_image_configs(ov, b["rootAttributes"], b["branches"])

    run_bad_overlay(lambda ov: ov.update(disabledVisualSlots=["bad"]))
    run_bad_overlay(lambda ov: ov["disabledVisualSlots"].update({"不存在品类": ["color"]}))
    run_bad_overlay(lambda ov: ov["disabledVisualSlots"]["腕表"].append("unknown_attr"))
    run_bad_overlay(lambda ov: ov["disabledVisualSlots"]["腕表"].append("category"))
    run_bad_overlay(lambda ov: ov["disabledVisualSlots"]["腕表"].append("color"))  # already in disabledAttrCodes
    run_bad_overlay(lambda ov: ov["disabledVisualSlots"].update({"非主品类": ["brand"]}))
    run_bad_overlay(lambda ov: ov["disabledVisualSlots"]["腕表"].append("strap_material"))  # conflicts w/ branchImageConfigs
    run_bad_overlay(lambda ov: ov["branchImageConfigs"]["鞋靴"]["color"].update(valueField="otherColor"))
    run_bad_overlay(lambda ov: ov["branchImageConfigs"]["鞋靴"]["color"].update(abstainToken="不确定"))


# (f) R2.2 full 15-cell A5 scoring: 3 never slots report no_prediction / coverage 0.0 / failed_cells == []
def test_f_score_a2_a3_a5_all_15_cells_reports_no_prediction_for_3_never_slots():
    lex = load_lexicon(Path("docs/attr-vocab/v3.0.9"))
    disabled_cells = {("腕表", "dial_color"), ("腕表", "dial_shape"), ("箱包", "hardware_color")}
    cat_specs = [
        ("cat_watch", "腕表", {
            "dial_color": ("color_blue", "蓝色"),
            "dial_shape": ("shape_round", "圆形"),
            "strap_material": ("mat_leather", "皮革"),
        }),
        ("cat_bag", "箱包", {
            "color": ("color_black", "黑色"),
            "bag_style": ("bag_style_backpack", "双肩包"),
            "hardware_color": ("hw_gold", "金色"),
        }),
        ("cat_jewelry", "首饰/饰品", {
            "color": ("color_silver", "银色"),
            "jewelry_style": ("jewelry_style_ring", "戒指"),
            "gemstone": ("gem_none", "无"),
        }),
        ("cat_apparel", "服装", {
            "color": ("color_white", "白色"),
            "apparel_style": ("apparel_style_shirt", "衬衫"),
        }),
        ("cat_shoes", "鞋靴", {
            "color": ("color_gray", "灰色"),
            "shoe_style": ("shoe_style_sneaker", "运动鞋"),
        }),
        ("cat_accessory", "配饰", {
            "color": ("color_brown", "棕色"),
            "accessory_style": ("accessory_style_belt", "腰带"),
        }),
    ]
    golds: list[GoldRecord] = []
    preds: dict[str, PredictionRecord] = {}
    for cat_cid, cat_label, slot_map in cat_specs:
        for i in range(12):
            rid = f"syn-{cat_cid}-{i}"
            g_attrs: dict[str, GoldSlot] = {}
            p_attrs: dict[str, str] = {}
            for code, (cid, label) in slot_map.items():
                g_attrs[code] = GoldSlot(status="value", concept_id=cid, evidence_type="visual")
                if (cat_label, code) in disabled_cells:
                    p_attrs[code] = "MISSING"
                else:
                    p_attrs[code] = label
            golds.append(
                GoldRecord(
                    record_id=rid,
                    role="positive",
                    stratum=cat_label,
                    category_concept_id=cat_cid,
                    attributes=g_attrs,
                )
            )
            preds[rid] = PredictionRecord(
                record_id=rid, item_status="ok", category=cat_label, attributes=p_attrs, groups={}
            )

    _a2, _a3, a5 = score_a2_a3_a5(golds, preds, lex, min_support=10)
    assert len(a5["cells"]) == 15
    assert a5["failed_cells"] == []
    assert set(a5["no_prediction_cells"]) == {"腕表.dial_color", "腕表.dial_shape", "箱包.hardware_color"}
    assert a5["status"] == "pass"
    for cell_key, cell in a5["cells"].items():
        cat_label, code = cell_key.split(".", 1)
        assert cell["support"] == 12
        if (cat_label, code) in disabled_cells:
            assert cell["status"] == "no_prediction"
            assert cell["answered"] == 0
            assert cell["coverage_rate"] == 0.0
            assert cell["passed"] is None
        else:
            assert cell["status"] == "pass"
            assert cell["answered"] == 12
            assert cell["correct"] == 12
            assert cell["coverage_rate"] == 1.0
            assert cell["passed"] is True
