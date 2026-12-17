"""Chromium E2E verification for the Product Hub Attribute Center '解析结果' workbench."""
from __future__ import annotations

import base64
from contextlib import closing, contextmanager
import json
from pathlib import Path
import socket
import threading
import time

from playwright.sync_api import expect
import uvicorn

from backend.server import create_desktop_app
from product_intel.v4_profile import import_v4_bundle_to_store, load_v4_bundle_from_dir

ROOT = Path(__file__).resolve().parents[2]
VISUAL_PROFILE_DIR = ROOT / "product_intel" / "profiles" / "v4" / "visual"


def _svg_data_url(svg: str) -> str:
    encoded = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


WATCH_STEEL_SVG = _svg_data_url(
    """<svg xmlns="http://www.w3.org/2000/svg" width="800" height="800" viewBox="0 0 1000 1000">
  <rect width="1000" height="1000" fill="#eef2f7"/>
  <rect x="380" y="55" width="240" height="260" rx="22" fill="#cbd5e1" stroke="#64748b" stroke-width="10"/>
  <line x1="380" y1="130" x2="620" y2="130" stroke="#94a3b8" stroke-width="6"/>
  <line x1="380" y1="205" x2="620" y2="205" stroke="#94a3b8" stroke-width="6"/>
  <rect x="380" y="685" width="240" height="260" rx="22" fill="#cbd5e1" stroke="#64748b" stroke-width="10"/>
  <line x1="380" y1="765" x2="620" y2="765" stroke="#94a3b8" stroke-width="6"/>
  <line x1="380" y1="845" x2="620" y2="845" stroke="#94a3b8" stroke-width="6"/>
  <rect x="315" y="295" width="370" height="410" rx="44" fill="#e2e8f0" stroke="#475569" stroke-width="14"/>
  <rect x="355" y="335" width="290" height="330" rx="24" fill="#f8fafc" stroke="#94a3b8" stroke-width="6"/>
  <line x1="500" y1="500" x2="500" y2="390" stroke="#1e293b" stroke-width="10" stroke-linecap="round"/>
  <line x1="500" y1="500" x2="585" y2="545" stroke="#1e293b" stroke-width="8" stroke-linecap="round"/>
  <circle cx="500" cy="500" r="12" fill="#1e293b"/>
</svg>"""
)

WATCH_SIDE_SVG = _svg_data_url(
    """<svg xmlns="http://www.w3.org/2000/svg" width="800" height="800" viewBox="0 0 1000 1000">
  <rect width="1000" height="1000" fill="#f1f5f9"/>
  <rect x="260" y="420" width="480" height="160" rx="48" fill="#cbd5e1" stroke="#475569" stroke-width="12"/>
  <circle cx="500" cy="500" r="36" fill="#94a3b8"/>
</svg>"""
)

WATCH_RUBBER_SVG = _svg_data_url(
    """<svg xmlns="http://www.w3.org/2000/svg" width="800" height="800" viewBox="0 0 1000 1000">
  <rect width="1000" height="1000" fill="#e9edf4"/>
  <rect x="355" y="70" width="290" height="250" rx="34" fill="#1f2937" stroke="#111827" stroke-width="10"/>
  <rect x="355" y="680" width="290" height="250" rx="34" fill="#1f2937" stroke="#111827" stroke-width="10"/>
  <circle cx="500" cy="500" r="205" fill="#7c2d12" stroke="#f59e0b" stroke-width="18"/>
  <circle cx="500" cy="500" r="155" fill="#111827" stroke="#9ca3af" stroke-width="8"/>
  <line x1="500" y1="500" x2="500" y2="395" stroke="#f8fafc" stroke-width="10" stroke-linecap="round"/>
  <line x1="500" y1="500" x2="590" y2="500" stroke="#f59e0b" stroke-width="8" stroke-linecap="round"/>
</svg>"""
)

BAG_ROUTE_SVG = _svg_data_url(
    """<svg xmlns="http://www.w3.org/2000/svg" width="800" height="800" viewBox="0 0 1000 1000">
  <rect width="1000" height="1000" fill="#f3f1ed"/>
  <path d="M360 350 C360 190 640 190 640 350" fill="none" stroke="#5c4033" stroke-width="26"/>
  <rect x="235" y="340" width="530" height="440" rx="36" fill="#6d4c3d" stroke="#3e2723" stroke-width="14"/>
  <rect x="445" y="455" width="110" height="80" rx="12" fill="#d4af37"/>
</svg>"""
)


@contextmanager
def parsed_items_server(work: Path):
    assert (ROOT / "dist-web/index.html").exists(), "Run pnpm --dir web build first"
    store_dir = work / "store"
    store_dir.mkdir(parents=True, exist_ok=True)

    app = create_desktop_app(
        store_dir,
        ROOT / "dist-web",
        listen_host="127.0.0.1",
        auth_mode="local_unauthenticated",
    )
    pi_store = app.state.product_intel_service.store
    bundle = load_v4_bundle_from_dir(VISUAL_PROFILE_DIR)
    profile, _ = import_v4_bundle_to_store(pi_store, bundle, import_bindings=True, import_vocab=False)
    pid = str(profile["id"])
    pi_store.update_settings({"engineMode": "v4"})

    # Newest timestamp first so deterministic list order is:
    # [0] item_vis_ok, [1] item_oov_abst, [2] item_4b_img
    ts1 = "2026-12-17T06:30:00+00:00"
    ts2 = "2026-12-17T06:20:00+00:00"
    ts3 = "2026-12-17T06:10:00+00:00"

    with pi_store._lock, closing(pi_store._connect()) as conn, conn:
        conn.executemany(
            """
            INSERT INTO pi_attr_groups (
                id, profile_id, attr_code, scope_key, group_code, canonical_name,
                status, hit_count, natural_key_json, value_type, target_concept_id,
                version, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            [
                (
                    "grp_brand_jlc",
                    pid,
                    "brand",
                    "",
                    "c41e9e2cb48b",
                    "Jaeger-LeCoultre/积家",
                    "active",
                    1,
                    '["brand",[],"concept","brand_jaeger_lecoultre"]',
                    "concept",
                    "brand_jaeger_lecoultre",
                    ts1,
                    ts1,
                ),
                (
                    "grp_series_reverso",
                    pid,
                    "series",
                    "brand:brand_jaeger_lecoultre",
                    "8a7712ee90aa",
                    "Reverso翻转腕表",
                    "active",
                    1,
                    '["series",[["brand","brand_jaeger_lecoultre"]],"concept","series_jlc_reverso"]',
                    "concept",
                    "series_jlc_reverso",
                    ts1,
                    ts1,
                ),
                (
                    "grp_strap_metal",
                    pid,
                    "strap_material",
                    "",
                    "77f01a2b3c4d",
                    "金属",
                    "active",
                    1,
                    '["strap_material",[],"concept","mat_metal"]',
                    "concept",
                    "mat_metal",
                    ts1,
                    ts1,
                ),
                (
                    "grp_diam_42",
                    pid,
                    "case_diameter_mm",
                    "",
                    "dd4200mm",
                    "42mm",
                    "active",
                    1,
                    '["case_diameter_mm",[],"open","42mm"]',
                    "open",
                    None,
                    ts1,
                    ts1,
                ),
                (
                    "grp_bezel_oov",
                    pid,
                    "bezel_material",
                    "",
                    "0227c9c0271f",
                    "镶嵌54颗长方型切割彩色宝石",
                    "pending",
                    1,
                    '["bezel_material",[],"pending_raw","镶嵌54颗长方型切割彩色宝石"]',
                    "pending_raw",
                    None,
                    ts2,
                    ts2,
                ),
                (
                    "grp_brand_lv",
                    pid,
                    "brand",
                    "",
                    "lv009911aa22",
                    "Louis Vuitton/路易威登",
                    "active",
                    1,
                    '["brand",[],"concept","brand_louis_vuitton"]',
                    "concept",
                    "brand_louis_vuitton",
                    ts3,
                    ts3,
                ),
            ],
        )

        conn.executemany(
            """
            INSERT INTO pi_attr_aliases (
                id, profile_id, attr_code, scope_key, group_id,
                raw_alias, normalized_alias, source, hit_count, last_hit_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'auto', 1, ?, ?)
            """,
            [
                ("als_jlc_short", pid, "brand", "", "grp_brand_jlc", "Jaeger/积家", "jaeger/积家", ts1, ts1),
                ("als_reverso", pid, "series", "brand:brand_jaeger_lecoultre", "grp_series_reverso", "翻转系列", "翻转系列", ts1, ts1),
                ("als_strap_metal", pid, "strap_material", "", "grp_strap_metal", "金属", "金属", ts1, ts1),
                ("als_diam_42", pid, "case_diameter_mm", "", "grp_diam_42", "42毫米", "42mm", ts1, ts1),
                ("als_bezel_oov", pid, "bezel_material", "", "grp_bezel_oov", "镶嵌54颗长方型切割彩色宝石", "镶嵌54颗长方型切割彩色宝石", ts2, ts2),
                ("als_lv_short", pid, "brand", "", "grp_brand_lv", "LV", "lv", ts3, ts3),
            ],
        )

        # Item 1: Visual adopted + visual abstained dual bboxes + raw->canonical rewrites
        item1_bound = {
            "title": "积家 翻转系列 男士自动机械腕表 Q3858520",
            "brand_name": "Jaeger/积家",
            "series_name": "翻转系列",
            "case_diameter_raw": "42毫米",
        }
        item1_attrs = {
            "brand": {
                "code": "brand",
                "status": "ok",
                "rawValue": "Jaeger/积家",
                "value": "积家",
                "values": ["积家"],
                "parsedValue": "积家",
                "source": "structured",
                "sourceField": "brand_name",
                "span": "Jaeger/积家",
                "conceptId": "brand_jaeger_lecoultre",
            },
            "series": {
                "code": "series",
                "status": "ok",
                "rawValue": "翻转系列",
                "value": "翻转",
                "values": ["翻转"],
                "parsedValue": "翻转",
                "source": "structured",
                "sourceField": "series_name",
                "span": "翻转系列",
                "conceptId": "series_jlc_reverso",
            },
            "case_diameter_mm": {
                "code": "case_diameter_mm",
                "status": "ok",
                "rawValue": "42毫米",
                "value": "42mm",
                "values": ["42mm"],
                "parsedValue": {"axes": ["42"], "unit": "mm"},
                "source": "structured",
                "sourceField": "case_diameter_raw",
                "span": "42毫米",
            },
            "strap_material": {
                "code": "strap_material",
                "status": "ok",
                "rawValue": "金属",
                "value": "金属",
                "values": ["金属"],
                "parsedValue": "金属",
                "source": "image",
                "sourceField": "",
                "span": "",
                "conceptId": "mat_metal",
            },
            "dial_color": {
                "code": "dial_color",
                "status": "missing",
                "rawValue": None,
                "value": None,
                "values": [],
                "source": "none",
                "sourceField": "",
                "span": "",
            },
            "dial_shape": {
                "code": "dial_shape",
                "status": "ok",
                "rawValue": "方形",
                "value": "方形",
                "values": ["方形"],
                "parsedValue": "方形",
                "source": "text",
                "sourceField": "title",
                "span": "翻转系列",
            },
        }
        item1_groups = {
            "brand": {
                "attrCode": "brand",
                "scopeKey": "",
                "groupCode": "c41e9e2cb48b",
                "groupId": "grp_brand_jlc",
                "aliasId": "als_jlc_short",
                "canonicalName": "Jaeger-LeCoultre/积家",
                "targetConceptId": "brand_jaeger_lecoultre",
                "status": "active",
                "isPendingOov": False,
                "rawAlias": "Jaeger/积家",
                "ruleKind": "official",
            },
            "series": {
                "attrCode": "series",
                "scopeKey": "brand:brand_jaeger_lecoultre",
                "groupCode": "8a7712ee90aa",
                "groupId": "grp_series_reverso",
                "aliasId": "als_reverso",
                "canonicalName": "Reverso翻转腕表",
                "targetConceptId": "series_jlc_reverso",
                "status": "active",
                "isPendingOov": False,
                "rawAlias": "翻转系列",
                "ruleKind": "synonym",
            },
            "case_diameter_mm": {
                "attrCode": "case_diameter_mm",
                "scopeKey": "",
                "groupCode": "dd4200mm",
                "groupId": "grp_diam_42",
                "aliasId": "als_diam_42",
                "canonicalName": "42mm",
                "targetConceptId": None,
                "status": "active",
                "isPendingOov": False,
                "rawAlias": "42毫米",
                "ruleKind": "open",
            },
            "strap_material": {
                "attrCode": "strap_material",
                "scopeKey": "",
                "groupCode": "77f01a2b3c4d",
                "groupId": "grp_strap_metal",
                "aliasId": "als_strap_metal",
                "canonicalName": "金属",
                "targetConceptId": "mat_metal",
                "status": "active",
                "isPendingOov": False,
                "rawAlias": "金属",
                "ruleKind": "official",
            },
        }
        item1_trace = {
            "engine": "v4",
            "routeMethod": "cpu",
            "category": "腕表",
            "calls": {"calls9bText": 1, "calls9bVisual": 1, "calls4b": 0, "calls4bText": 0, "calls4bImage": 0},
            "m2ReleaseId": "rel_m2_309_v1",
            "m2RuleFilledAttrs": [],
            "route": {"method": "cpu", "reason": "cpu_structural_signature", "category": "腕表"},
            "extract": {"structuredLocked": ["brand", "case_diameter_mm"]},
            "visual": {
                "version": 1,
                "stage": "completed",
                "subject": "unique",
                "image": {
                    "status": "attached",
                    "index": 0,
                    "originalSize": [800, 800],
                    "processedSize": [448, 448],
                    "sharpness": 1820.5,
                },
                "slots": {
                    "strap_material": {
                        "part": "strap",
                        "eligible": True,
                        "accepted": True,
                        "applied": True,
                        "visualReason": "supported",
                        "projectionReason": "image",
                        "supportedValue": "金属",
                        "conceptId": "mat_metal",
                        "answer": {
                            "part": "strap",
                            "bbox": [350, 50, 650, 950],
                            "visible": True,
                            "confused": False,
                            "observation": "双表耳相连金属链节与活动接合",
                            "risk": "clear",
                            "materialFamily": "金属",
                        },
                    },
                    "dial_color": {
                        "part": "dial",
                        "eligible": True,
                        "accepted": False,
                        "applied": False,
                        "visualReason": "risk",
                        "answer": {
                            "part": "dial",
                            "bbox": [330, 305, 670, 695],
                            "visible": True,
                            "confused": False,
                            "observation": "银白表盘镜面强反光偏色风险",
                            "risk": "glare",
                        },
                    },
                },
            },
        }

        # Item 2: Visual abstained only + Pending OOV fork
        item2_bound = {
            "title": "宇舶表 BIG BANG 灵魂 641.OX.0110.LR.0999",
            "bezel_material": "镶嵌54颗长方型切割彩色宝石",
        }
        item2_attrs = {
            "bezel_material": {
                "code": "bezel_material",
                "status": "missing",
                "rawValue": None,
                "value": None,
                "values": [],
                "source": "none",
                "sourceField": "",
                "span": "",
                "abstainReason": "lexicon_oov",
            },
            "strap_material": {
                "code": "strap_material",
                "status": "missing",
                "rawValue": None,
                "value": None,
                "values": [],
                "source": "none",
                "sourceField": "",
                "span": "",
            },
        }
        item2_oovs = [
            {
                "attrCode": "bezel_material",
                "rawValue": "镶嵌54颗长方型切割彩色宝石",
                "normalizedSurface": "镶嵌54颗长方型切割彩色宝石",
                "span": "镶嵌54颗长方型切割彩色宝石",
                "source": "structured",
                "sourceField": "bezel_material",
                "missReason": "lexicon_oov",
            }
        ]
        item2_groups = {
            "bezel_material": {
                "attrCode": "bezel_material",
                "scopeKey": "",
                "groupCode": "0227c9c0271f",
                "groupId": "grp_bezel_oov",
                "aliasId": "als_bezel_oov",
                "canonicalName": "镶嵌54颗长方型切割彩色宝石",
                "status": "pending",
                "isPendingOov": True,
                "rawAlias": "镶嵌54颗长方型切割彩色宝石",
                "ruleKind": "pending_oov",
            }
        }
        item2_trace = {
            "engine": "v4",
            "routeMethod": "cpu",
            "category": "腕表",
            "calls": {"calls9bText": 0, "calls9bVisual": 1, "calls4b": 0, "calls4bText": 0, "calls4bImage": 0},
            "m2ReleaseId": "rel_m2_309_v1",
            "visual": {
                "version": 1,
                "stage": "completed",
                "subject": "unique",
                "image": {"status": "attached", "index": 0, "originalSize": [800, 800], "processedSize": [448, 448]},
                "slots": {
                    "strap_material": {
                        "part": "strap",
                        "eligible": True,
                        "accepted": False,
                        "applied": False,
                        "visualReason": "negative_rule",
                        "answer": {
                            "part": "strap",
                            "bbox": [310, 65, 690, 935],
                            "visible": True,
                            "confused": False,
                            "observation": "一体成型弹性橡胶硅胶或模压胶带",
                            "risk": "clear",
                            "materialFamily": "橡胶或织物带纹理难辨",
                        },
                    }
                },
            },
        }

        # Item 3: 4B Image Route sample
        item3_bound = {
            "title": "LV 经典老花手提托特包 M45659",
            "brand_name": "LV",
        }
        item3_attrs = {
            "brand": {
                "code": "brand",
                "status": "ok",
                "rawValue": "LV",
                "value": "路易威登",
                "values": ["路易威登"],
                "parsedValue": "路易威登",
                "source": "structured",
                "sourceField": "brand_name",
                "span": "LV",
                "conceptId": "brand_louis_vuitton",
            }
        }
        item3_groups = {
            "brand": {
                "attrCode": "brand",
                "scopeKey": "",
                "groupCode": "lv009911aa22",
                "groupId": "grp_brand_lv",
                "aliasId": "als_lv_short",
                "canonicalName": "Louis Vuitton/路易威登",
                "targetConceptId": "brand_louis_vuitton",
                "status": "active",
                "isPendingOov": False,
                "rawAlias": "LV",
                "ruleKind": "official",
            }
        }
        item3_trace = {
            "engine": "v4",
            "routeMethod": "4b_image",
            "category": "箱包",
            "calls": {"calls9bText": 1, "calls9bVisual": 0, "calls4b": 1, "calls4bText": 0, "calls4bImage": 1},
            "m2ReleaseId": "rel_m2_309_v1",
            "route": {"method": "4b_image", "reason": "4b_whole_product", "category": "箱包"},
            "extract": {"structuredLocked": ["brand"]},
        }

        conn.executemany(
            """
            INSERT INTO pi_items (
                id, profile_id, profile_version, item_key, source_dataset, source_record_id,
                input_text, input_images_json, bound_fields_json, oov_evidences_json,
                routed_category, canonical_brand, attributes_json, groups_json,
                trace_json, content_hash, image_triggered, status, error_message,
                last_success_release_id, last_attempt_status, last_attempt_error,
                created_at, updated_at
            ) VALUES (?, ?, 1, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'completed', NULL, 'rel_m2_309_v1', 'completed', NULL, ?, ?)
            """,
            [
                (
                    "item_vis_ok",
                    pid,
                    "std_sku_products:rec_001",
                    "std_sku_products",
                    "rec_001",
                    json.dumps([WATCH_STEEL_SVG, WATCH_SIDE_SVG]),
                    json.dumps(item1_bound, ensure_ascii=False),
                    "[]",
                    "腕表",
                    "brand_jaeger_lecoultre",
                    json.dumps(item1_attrs, ensure_ascii=False),
                    json.dumps(item1_groups, ensure_ascii=False),
                    json.dumps(item1_trace, ensure_ascii=False),
                    "hash_vis_ok",
                    1,
                    ts1,
                    ts1,
                ),
                (
                    "item_oov_abst",
                    pid,
                    "xbiao_watch_products:rec_002",
                    "xbiao_watch_products",
                    "rec_002",
                    json.dumps([WATCH_RUBBER_SVG]),
                    json.dumps(item2_bound, ensure_ascii=False),
                    json.dumps(item2_oovs, ensure_ascii=False),
                    "腕表",
                    "brand_hublot",
                    json.dumps(item2_attrs, ensure_ascii=False),
                    json.dumps(item2_groups, ensure_ascii=False),
                    json.dumps(item2_trace, ensure_ascii=False),
                    "hash_oov_abst",
                    1,
                    ts2,
                    ts2,
                ),
                (
                    "item_4b_img",
                    pid,
                    "lxa_market_products:rec_003",
                    "lxa_market_products",
                    "rec_003",
                    json.dumps([BAG_ROUTE_SVG]),
                    json.dumps(item3_bound, ensure_ascii=False),
                    "[]",
                    "箱包",
                    "brand_louis_vuitton",
                    json.dumps(item3_attrs, ensure_ascii=False),
                    json.dumps(item3_groups, ensure_ascii=False),
                    json.dumps(item3_trace, ensure_ascii=False),
                    "hash_4b_img",
                    0,
                    ts3,
                    ts3,
                ),
            ],
        )

        conn.executemany(
            """
            INSERT INTO pi_item_observations (
                profile_id, item_key, attr_code, scope_key, alias_id, source, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (pid, "std_sku_products:rec_001", "brand", "", "als_jlc_short", "official", ts1),
                (pid, "std_sku_products:rec_001", "series", "brand:brand_jaeger_lecoultre", "als_reverso", "synonym", ts1),
                (pid, "std_sku_products:rec_001", "case_diameter_mm", "", "als_diam_42", "open", ts1),
                (pid, "std_sku_products:rec_001", "strap_material", "", "als_strap_metal", "image", ts1),
                (pid, "xbiao_watch_products:rec_002", "bezel_material", "", "als_bezel_oov", "pending_oov", ts2),
                (pid, "lxa_market_products:rec_003", "brand", "", "als_lv_short", "official", ts3),
            ],
        )

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]

    config = uvicorn.Config(
        app,
        proxy_headers=False,
        forwarded_allow_ips="",
        timeout_graceful_shutdown=1,
        access_log=False,
        log_level="warning",
    )
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not srv.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert srv.started, "parsed-items test server failed to start"
    try:
        yield f"http://127.0.0.1:{port}", pid, app.state.product_intel_service.store
    finally:
        srv.should_exit = True
        thread.join(timeout=5)
        sock.close()


def test_parsed_items_workbench_filters_bboxes_rewrites_and_decision_paths(browser, tmp_path):
    with parsed_items_server(tmp_path) as (url, pid, pi_store):
        context = browser.new_context(viewport={"width": 1440, "height": 900}, locale="zh-CN")
        errors: list[str] = []
        context.on("weberror", lambda err: errors.append(str(err.error)))
        page = context.new_page()
        page.set_default_timeout(10000)

        try:
            page.goto(url)
            page.locator('[aria-label="属性中心"],[title="属性中心"]').first.click()
            page.get_by_role("tab", name="方案与字段", exact=True).wait_for()

            # 1. Click top overview stat card '已解析商品' -> jumps directly into '解析结果' tab
            parsed_stat_btn = page.locator(".cf-summary-strip button").filter(has_text="已解析商品")
            expect(parsed_stat_btn).to_be_visible()
            expect(parsed_stat_btn).to_contain_text("3")
            parsed_stat_btn.click()

            items_tab = page.get_by_role("tab", name="解析结果", exact=True)
            expect(items_tab).to_have_attribute("aria-selected", "true")
            expect(parsed_stat_btn).to_have_attribute("aria-pressed", "true")

            root = page.get_by_test_id("pi-parsed-items-view")
            expect(root).to_be_visible()
            expect(root).not_to_contain_text("—")

            items_list = page.get_by_test_id("pi-parsed-items-list")
            expect(items_list.locator('[role="option"]')).to_have_count(3)
            expect(page.get_by_test_id("pi-detail-title")).to_contain_text("积家 翻转系列")

            # 2. Verify redundant 5-step engineering strip & 4B/9B jargon are removed, while Original Input Text panel is always visible
            expect(page.get_by_test_id("pi-pipeline-strip")).to_have_count(0)
            expect(items_list).not_to_contain_text("4B看图")
            source_panel = page.get_by_test_id("pi-source-text-panel")
            expect(source_panel).to_be_visible()
            expect(source_panel).to_contain_text("原文对照")
            expect(source_panel).not_to_contain_text("title")
            expect(source_panel.locator('mark.pi-src-span[data-attr-code="brand"]')).to_have_text("Jaeger/积家")

            # 3. Verify visual canvas bbox overlay renders with real >0 dimensions & bidirectional highlight
            strap_bbox = page.get_by_test_id("pi-visual-bbox-strap_material")
            dial_bbox = page.get_by_test_id("pi-visual-bbox-dial_color")
            expect(strap_bbox).to_be_visible()
            expect(dial_bbox).to_be_visible()

            strap_rect = strap_bbox.bounding_box()
            dial_rect = dial_bbox.bounding_box()
            assert strap_rect and strap_rect["width"] > 20 and strap_rect["height"] > 40, strap_rect
            assert dial_rect and dial_rect["width"] > 20 and dial_rect["height"] > 20, dial_rect

            # Recognition summary card below photo shows both adopted and abstained observations
            rec_summary = page.get_by_test_id("pi-visual-recognition-summary")
            expect(rec_summary).to_be_visible()
            expect(rec_summary).to_contain_text("表带材质")
            expect(rec_summary).to_contain_text("金属")
            expect(rec_summary).to_contain_text("双表耳相连金属链节与活动接合")
            expect(rec_summary).to_contain_text("表盘颜色")
            expect(rec_summary).to_contain_text("未采用")
            expect(rec_summary).to_contain_text("银白表盘镜面强反光偏色风险")

            # Hovering dial_color in recognition summary activates dial_color bbox on image
            page.get_by_test_id("pi-visual-slot-dial_color").hover()
            expect(dial_bbox).to_have_attribute("data-active", "true")

            # Clicking dial_color bbox switches decision path to visual abstention
            dial_bbox.click()
            decision = page.get_by_test_id("pi-decision-path")
            expect(decision).to_have_attribute("data-attr-code", "dial_color")
            expect(page.get_by_test_id("pi-decision-node-extract")).to_contain_text("看图未用")
            expect(page.get_by_test_id("pi-decision-node-extract")).to_contain_text("银白表盘镜面强反光偏色风险")

            # Clicking strap_material bbox upper exposed strap region switches back to visual adoption
            strap_bbox.click(position={"x": max(10, strap_rect["width"] * 0.5), "y": 24})
            expect(decision).to_have_attribute("data-attr-code", "strap_material")
            expect(page.get_by_test_id("pi-decision-node-extract")).to_contain_text("看图采用")
            expect(page.get_by_test_id("pi-decision-node-extract")).to_contain_text("双表耳相连金属链节与活动接合")

            # 4. Verify Attribute Matrix raw->canonical rewrites & 4-node paths (span mark + unit normalization)
            matrix = page.get_by_test_id("pi-attr-matrix")
            brand_row = page.get_by_test_id("pi-matrix-row-brand")
            expect(brand_row).to_have_attribute("data-rewritten", "true")
            expect(brand_row).to_contain_text("Jaeger/积家")
            expect(brand_row).to_contain_text("Jaeger-LeCoultre/积家")

            series_row = page.get_by_test_id("pi-matrix-row-series")
            expect(series_row).to_have_attribute("data-rewritten", "true")
            expect(series_row).to_contain_text("翻转系列")
            expect(series_row).to_contain_text("Reverso翻转腕表")

            diam_row = page.get_by_test_id("pi-matrix-row-case_diameter_mm")
            expect(diam_row).to_have_attribute("data-rewritten", "true")
            expect(diam_row).to_contain_text("42毫米")
            expect(diam_row).to_contain_text("42mm")

            # Click brand -> verify span <mark> highlight in source node & cross-highlight in Original Input Text
            brand_row.click()
            expect(decision).to_have_attribute("data-attr-code", "brand")
            snippet = page.get_by_test_id("pi-source-snippet")
            expect(snippet.locator("mark.pi-span-mark")).to_have_text("Jaeger/积家")
            expect(source_panel.locator('mark.pi-src-span.is-active[data-attr-code="brand"]')).to_be_visible()
            expect(page.get_by_test_id("pi-decision-node-extract")).to_contain_text("直接读源表")
            expect(page.get_by_test_id("pi-decision-node-projection")).to_contain_text("Jaeger-LeCoultre/积家")

            # Verify Raw DB JSON modal reuses Product Hub native JsonViewer + 字段视图/原始 JSON tabs
            page.get_by_test_id("pi-raw-json-btn").click()
            raw_modal = page.get_by_test_id("pi-raw-json-modal")
            expect(raw_modal).to_be_visible()
            expect(raw_modal).to_contain_text("字段视图")
            expect(raw_modal).to_contain_text("原始 JSON")
            expect(raw_modal).to_contain_text("Object ·")
            expect(page.get_by_test_id("pi-raw-json-content")).to_contain_text("Jaeger/积家")
            raw_modal.get_by_role("button", name="字段视图", exact=True).click()
            expect(page.get_by_test_id("pi-raw-json-content").locator("table.desktop-data-fields-table")).to_be_visible()
            raw_modal.get_by_role("button", name="原始 JSON", exact=True).click()
            page.keyboard.press("Escape")
            expect(raw_modal).to_have_count(0)

            # Click case_diameter_mm -> verify unit parse node
            diam_row.click()
            expect(decision).to_have_attribute("data-attr-code", "case_diameter_mm")
            expect(page.get_by_test_id("pi-parse-unit-info")).to_contain_text("数值 42")
            expect(page.get_by_test_id("pi-decision-node-parse")).to_contain_text("42毫米")
            expect(page.get_by_test_id("pi-decision-node-parse")).to_contain_text("42mm")

            # 5. Keyboard ArrowDown / ArrowUp inspection -> verify OOV fork & visual abstained item
            page.locator("body").click(position={"x": 10, "y": 10})
            page.keyboard.press("ArrowDown")
            expect(page.get_by_test_id("pi-detail-title")).to_contain_text("宇舶表 BIG BANG")
            expect(page.get_by_test_id("pi-parsed-item-row-item_oov_abst")).to_have_attribute("aria-selected", "true")

            bezel_row = page.get_by_test_id("pi-matrix-row-bezel_material")
            expect(bezel_row).to_have_attribute("data-status", "pending_oov")
            expect(bezel_row).to_contain_text("镶嵌54颗长方型切割彩色宝石")
            expect(bezel_row).to_contain_text("待审")
            bezel_row.click()
            oov_fork = page.get_by_test_id("pi-decision-oov-fork")
            expect(oov_fork).to_be_visible()
            expect(oov_fork).to_contain_text("未收录")
            expect(oov_fork).to_contain_text("镶嵌54颗长方型切割彩色宝石")
            expect(page.get_by_test_id("pi-source-snippet").locator("mark.pi-span-mark")).to_have_text(
                "镶嵌54颗长方型切割彩色宝石"
            )

            # ArrowUp returns to Item 1
            page.keyboard.press("ArrowUp")
            expect(page.get_by_test_id("pi-detail-title")).to_contain_text("积家 翻转系列")
            expect(page.get_by_test_id("pi-parsed-item-row-item_vis_ok")).to_have_attribute("aria-selected", "true")

            # 6. Searchable Attribute filter + Searchable Standard Value filter (alias & brand scope)
            page.get_by_test_id("pi-filter-attr-trigger").click()
            attr_pop = page.get_by_test_id("pi-filter-attr-popover")
            attr_pop.get_by_label("搜索属性", exact=True).fill("品牌")
            attr_pop.locator('[data-attr-code="brand"]').click()
            expect(page.get_by_test_id("pi-filter-attr-trigger")).to_contain_text("品牌")

            page.get_by_test_id("pi-filter-value-trigger").click()
            val_pop = page.get_by_test_id("pi-filter-value-popover")
            val_pop.get_by_label("搜索标准值", exact=True).fill("Jaeger/")
            jlc_opt = val_pop.locator('[data-group-id="grp_brand_jlc"]')
            expect(jlc_opt).to_be_visible()
            expect(jlc_opt).to_contain_text("Jaeger-LeCoultre/积家")
            expect(jlc_opt).to_contain_text("别名: Jaeger/积家")
            jlc_opt.click()
            expect(items_list.locator('[role="option"]')).to_have_count(1)
            expect(page.get_by_test_id("pi-parsed-item-row-item_vis_ok")).to_be_visible()

            # Pin brand filter via '+ 联筛' and combine with series filter (multi-attribute AND!)
            page.get_by_test_id("pi-add-attr-filter-btn").click()
            pinned_bar = page.get_by_test_id("pi-active-attr-filters")
            expect(pinned_bar).to_be_visible()
            expect(page.get_by_test_id("pi-pinned-filter-brand")).to_contain_text("Jaeger-LeCoultre/积家")

            page.get_by_test_id("pi-filter-attr-trigger").click()
            attr_pop = page.get_by_test_id("pi-filter-attr-popover")
            attr_pop.get_by_label("搜索属性", exact=True).fill("series")
            attr_pop.locator('[data-attr-code="series"]').click()

            page.get_by_test_id("pi-filter-value-trigger").click()
            val_pop = page.get_by_test_id("pi-filter-value-popover")
            val_pop.get_by_label("搜索标准值", exact=True).fill("翻转")
            rev_opt = val_pop.locator('[data-group-id="grp_series_reverso"]')
            expect(rev_opt).to_be_visible()
            expect(rev_opt).to_contain_text("Reverso翻转腕表")
            expect(rev_opt).to_contain_text("Jaeger-LeCoultre/积家")
            rev_opt.click()
            expect(items_list.locator('[role="option"]')).to_have_count(1)
            expect(page.get_by_test_id("pi-parsed-item-row-item_vis_ok")).to_be_visible()

            page.get_by_test_id("pi-filter-reset-btn").click()
            expect(items_list.locator('[role="option"]')).to_have_count(3)
            expect(page.get_by_test_id("pi-active-attr-filters")).to_have_count(0)

            # 6b. Multi-select dataset filter on main bar
            page.get_by_test_id("pi-filter-dataset-trigger").click()
            ds_pop = page.get_by_test_id("pi-filter-dataset-popover")
            expect(ds_pop).to_be_visible()
            ds_checks = ds_pop.locator('input[type="checkbox"]')
            if ds_checks.count() >= 2:
                ds_checks.nth(0).check()
                ds_checks.nth(1).check()
                expect(page.get_by_test_id("pi-filter-dataset-trigger")).to_contain_text("已选 2 个")
                page.get_by_test_id("pi-filter-reset-btn").click()
                expect(items_list.locator('[role="option"]')).to_have_count(3)
            else:
                page.keyboard.press("Escape")

            # 7. Visual quick filters (看图采用 / 看图未用) & Advanced filters (靠首图定品类 / 待审) + Reset
            vis_seg = page.get_by_test_id("pi-filter-visual-segment")
            vis_seg.get_by_role("button", name="看图采用", exact=True).click()
            expect(items_list.locator('[role="option"]')).to_have_count(1)
            expect(page.get_by_test_id("pi-parsed-item-row-item_vis_ok")).to_be_visible()

            vis_seg.get_by_role("button", name="看图未用", exact=True).click()
            expect(items_list.locator('[role="option"]')).to_have_count(1)
            expect(page.get_by_test_id("pi-parsed-item-row-item_oov_abst")).to_be_visible()

            page.get_by_test_id("pi-filter-reset-btn").click()
            expect(items_list.locator('[role="option"]')).to_have_count(3)

            page.get_by_test_id("pi-filter-advanced-trigger").click()
            adv_pop = page.get_by_test_id("pi-filter-advanced-popover")
            adv_pop.get_by_label("靠首图定品类").check()
            expect(items_list.locator('[role="option"]')).to_have_count(1)
            expect(page.get_by_test_id("pi-parsed-item-row-item_4b_img")).to_be_visible()

            page.get_by_test_id("pi-filter-reset-btn").click()
            expect(items_list.locator('[role="option"]')).to_have_count(3)

            page.get_by_test_id("pi-filter-advanced-trigger").click()
            adv_pop = page.get_by_test_id("pi-filter-advanced-popover")
            adv_pop.get_by_label("按待审词筛选", exact=True).select_option("has_oov")
            expect(page.get_by_test_id("pi-filter-advanced-count")).to_have_text("1")
            expect(items_list.locator('[role="option"]')).to_have_count(1)
            expect(page.get_by_test_id("pi-parsed-item-row-item_oov_abst")).to_be_visible()

            page.get_by_test_id("pi-filter-reset-btn").click()
            expect(items_list.locator('[role="option"]')).to_have_count(3)
            expect(page.get_by_test_id("pi-filter-advanced-count")).to_have_count(0)

            # 7b. Verify active-only Stepped Z-Cascade SVG (3 active edges, zero grayed-out nodes, zero footer bar)
            pause_btn = page.get_by_test_id("pi-dg-pause-btn")
            expect(pause_btn).to_be_visible()
            expect(page.locator("svg.pi-dg-svg path.pi-dg-line")).to_have_count(3)
            expect(page.locator(".pi-dg-node.is-idle")).to_have_count(0)
            expect(page.get_by_test_id("pi-dg-playback-bar")).to_have_count(0)
            pause_btn.click()
            expect(pause_btn).to_have_attribute("aria-pressed", "true")
            pause_btn.click()
            expect(pause_btn).to_have_attribute("aria-pressed", "false")

            # Insert a cross-dataset identical-style sibling of item_vis_ok and refresh to verify left-list 同款 UX
            with pi_store._lock, closing(pi_store._connect()) as conn:
                base_row = conn.execute("SELECT * FROM pi_items WHERE id = 'item_vis_ok'").fetchone()
                assert base_row is not None
                with conn:
                    conn.execute(
                        """
                        INSERT INTO pi_items (
                            id, profile_id, profile_version, item_key, source_dataset, source_record_id,
                            input_text, input_images_json, bound_fields_json, oov_evidences_json,
                            routed_category, canonical_brand, attributes_json, groups_json,
                            trace_json, content_hash, image_triggered, status, error_message,
                            last_success_release_id, last_attempt_status, last_attempt_error,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            "item_vis_ok_same",
                            pid,
                            1,
                            "lxa_market_products:rec_same_001",
                            "lxa_market_products",
                            "rec_same_001",
                            "积家 翻转 42mm 精钢",
                            base_row["input_images_json"],
                            json.dumps({"title": "积家 翻转系列 42mm 精钢表带", "brand_name": "积家"}, ensure_ascii=False),
                            "[]",
                            base_row["routed_category"],
                            base_row["canonical_brand"],
                            base_row["attributes_json"],
                            base_row["groups_json"],
                            base_row["trace_json"],
                            "hash_same_001",
                            1,
                            "completed",
                            None,
                            base_row["last_success_release_id"],
                            "completed",
                            None,
                            "2026-12-17T06:30:00Z",
                            "2026-12-17T06:30:00Z",
                        ),
                    )

            page.get_by_test_id("pi-list-same-style-tab").click()
            expect(items_list.locator('[role="option"]')).to_have_count(2)
            expect(page.get_by_test_id("pi-same-style-pill-item_vis_ok")).to_contain_text("同款 2")
            page.get_by_test_id("pi-same-style-pill-item_vis_ok").click()
            drill_banner = page.get_by_test_id("pi-same-style-drill-banner")
            expect(drill_banner).to_be_visible()
            expect(drill_banner).to_contain_text("同款 2 件")
            expect(drill_banner).to_contain_text("Jaeger-LeCoultre/积家")
            expect(items_list.locator('[role="option"]')).to_have_count(2)
            page.get_by_test_id("pi-same-style-back-btn").click()
            expect(page.get_by_test_id("pi-same-style-drill-banner")).to_have_count(0)

            # Final layout integrity & zero em-dash / zero console errors
            expect(root).not_to_contain_text("—")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "Horizontal overflow detected"
            assert not errors, f"Uncaught page errors: {errors}"
        finally:
            context.close()
