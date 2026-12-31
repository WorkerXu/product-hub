"""Tests for read-only `/desktop/product-intel/parsed-items*` inspector endpoints."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path

from fastapi.testclient import TestClient

from backend.server import create_desktop_app
from product_intel.v4_profile import import_v4_bundle_to_store, load_v4_bundle_from_dir

ROOT = Path(__file__).resolve().parents[1]
VISUAL_PROFILE_DIR = ROOT / "product_intel" / "profiles" / "v4" / "visual"


def _seed_v42_parsed_items(store_dir: Path) -> tuple[TestClient, str]:
    dist_dir = ROOT / "dist-web"
    dist_dir.mkdir(parents=True, exist_ok=True)
    if not (dist_dir / "index.html").exists():
        (dist_dir / "index.html").write_text("<!doctype html><html><body>ok</body></html>", encoding="utf-8")

    app = create_desktop_app(
        store_dir,
        dist_dir,
        listen_host="127.0.0.1",
        auth_mode="local_unauthenticated",
    )
    pi_store = app.state.product_intel_service.store
    bundle = load_v4_bundle_from_dir(VISUAL_PROFILE_DIR)
    profile, _ = import_v4_bundle_to_store(pi_store, bundle, import_bindings=True, import_vocab=False)
    pid = str(profile["id"])
    pi_store.update_settings({"engineMode": "v4"})

    now1 = "2026-12-17T05:00:00+00:00"
    now2 = "2026-12-17T05:05:00+00:00"
    now3 = "2026-12-17T05:10:00+00:00"

    with pi_store._lock, closing(pi_store._connect()) as conn, conn:
        # Groups & aliases + item_observations matching real v4 ledger structure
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
                    now1,
                    now1,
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
                    now1,
                    now1,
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
                    now1,
                    now1,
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
                    now1,
                    now1,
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
                    now2,
                    now2,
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
                ("als_jlc_short", pid, "brand", "", "grp_brand_jlc", "Jaeger/积家", "jaeger/积家", now1, now1),
                ("als_reverso", pid, "series", "brand:brand_jaeger_lecoultre", "grp_series_reverso", "翻转系列", "翻转系列", now1, now1),
                ("als_strap_metal", pid, "strap_material", "", "grp_strap_metal", "金属", "金属", now1, now1),
                ("als_diam_42", pid, "case_diameter_mm", "", "grp_diam_42", "42毫米", "42mm", now1, now1),
                ("als_bezel_oov", pid, "bezel_material", "", "grp_bezel_oov", "镶嵌54颗长方型切割彩色宝石", "镶嵌54颗长方型切割彩色宝石", now2, now2),
            ],
        )

        # Item 1: Visual adopted + raw->canonical rewrite (`Jaeger/积家` -> `Jaeger-LeCoultre/积家`, `42毫米` -> `42mm`)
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
                "image": {"status": "attached", "index": 0, "originalSize": [1000, 1000], "processedSize": [448, 448], "sharpness": 1820.5},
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
                            "bbox": [340, 40, 620, 955],
                            "visible": True,
                            "confused": False,
                            "observation": "双表耳相连金属链节与活动接合",
                            "risk": "clear",
                            "materialFamily": "金属",
                        },
                    }
                },
            },
        }

        # Item 2: OOV fork + Visual abstained bbox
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
                "image": {"status": "attached", "index": 0, "originalSize": [900, 900], "processedSize": [448, 448]},
                "slots": {
                    "strap_material": {
                        "part": "strap",
                        "eligible": True,
                        "accepted": False,
                        "applied": False,
                        "visualReason": "negative_rule",
                        "answer": {
                            "part": "strap",
                            "bbox": [310, 60, 680, 940],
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

        # Item 3: Failed item
        item3_trace = {
            "engine": "v4",
            "category": "FAILED",
            "calls": {"calls9bText": 1, "calls9bVisual": 0, "calls4b": 0},
            "failedStep": "text_extract",
            "errorType": "truncation",
            "errorMessage": "truncation",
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
            ) VALUES (?, ?, 1, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "item_vis_ok",
                    pid,
                    "std_sku_products:rec_001",
                    "std_sku_products",
                    "rec_001",
                    json.dumps(["https://example.com/watch1.png"]),
                    json.dumps(item1_bound, ensure_ascii=False),
                    "[]",
                    "腕表",
                    "brand_jaeger_lecoultre",
                    json.dumps(item1_attrs, ensure_ascii=False),
                    json.dumps(item1_groups, ensure_ascii=False),
                    json.dumps(item1_trace, ensure_ascii=False),
                    "hash1",
                    1,
                    "completed",
                    None,
                    "rel_m2_309_v1",
                    "completed",
                    None,
                    now1,
                    now1,
                ),
                (
                    "item_oov_abst",
                    pid,
                    "xbiao_watch_products:rec_002",
                    "xbiao_watch_products",
                    "rec_002",
                    json.dumps(["https://example.com/watch2.png"]),
                    json.dumps(item2_bound, ensure_ascii=False),
                    json.dumps(item2_oovs, ensure_ascii=False),
                    "腕表",
                    "brand_hublot",
                    json.dumps(item2_attrs, ensure_ascii=False),
                    json.dumps(item2_groups, ensure_ascii=False),
                    json.dumps(item2_trace, ensure_ascii=False),
                    "hash2",
                    1,
                    "completed",
                    None,
                    "rel_m2_309_v1",
                    "completed",
                    None,
                    now2,
                    now2,
                ),
                (
                    "item_failed_03",
                    pid,
                    "lxa_market_products:rec_003",
                    "lxa_market_products",
                    "rec_003",
                    "[]",
                    json.dumps({"title": "超长截断异常样本"}, ensure_ascii=False),
                    "[]",
                    "FAILED",
                    None,
                    "{}",
                    "{}",
                    json.dumps(item3_trace, ensure_ascii=False),
                    "hash3",
                    0,
                    "failed",
                    "[text_extract:truncation] truncation",
                    None,
                    "failed",
                    "[text_extract:truncation] truncation",
                    now3,
                    now3,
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
                (pid, "std_sku_products:rec_001", "brand", "", "als_jlc_short", "official", now1),
                (pid, "std_sku_products:rec_001", "series", "brand:brand_jaeger_lecoultre", "als_reverso", "synonym", now1),
                (pid, "std_sku_products:rec_001", "case_diameter_mm", "", "als_diam_42", "open", now1),
                (pid, "std_sku_products:rec_001", "strap_material", "", "als_strap_metal", "image", now1),
                (pid, "xbiao_watch_products:rec_002", "bezel_material", "", "als_bezel_oov", "pending_oov", now2),
            ],
        )

    return TestClient(app), pid


def test_parsed_items_facets_search_filters_and_decision_paths(tmp_path: Path):
    client, pid = _seed_v42_parsed_items(tmp_path / "store")

    # 1. Facets endpoint
    f_res = client.get(f"/desktop/product-intel/parsed-items/facets?profileId={pid}")
    assert f_res.status_code == 200, f_res.text
    facets = f_res.json()
    assert facets["totals"] == {
        "total": 3,
        "completed": 2,
        "failed": 1,
        "visualTriggered": 2,
        "visualAdopted": 1,
        "hasOov": 1,
        "sameStyleGroupCount": 0,
        "sameStyleItemCount": 0,
        "v3Total": 0,
        "autoApproved": 0,
        "pendingReview": 0,
        "humanApproved": 0,
        "flagged": 0,
        "highPriorityPending": 0,
    }
    attr_codes = [a["code"] for a in facets["attributes"]]
    assert "brand" in attr_codes and "strap_material" in attr_codes and "category" in attr_codes

    # 2. Searchable standard values endpoint (both canonicalName and rawAlias matching + brand scope label)
    av_brand = client.get(f"/desktop/product-intel/parsed-items/attr-values?profileId={pid}&attrCode=brand&q=Jaeger/")
    assert av_brand.status_code == 200
    b_vals = av_brand.json()["values"]
    assert len(b_vals) == 1
    assert b_vals[0]["canonicalName"] == "Jaeger-LeCoultre/积家"
    assert b_vals[0]["matchedAlias"] == "Jaeger/积家"

    av_series = client.get(f"/desktop/product-intel/parsed-items/attr-values?profileId={pid}&attrCode=series&q=翻转")
    assert av_series.status_code == 200
    s_vals = av_series.json()["values"]
    assert len(s_vals) == 1
    assert s_vals[0]["canonicalName"] == "Reverso翻转腕表"
    assert "Jaeger-LeCoultre/积家" in s_vals[0]["scopeLabel"]

    # 3. List filtering: all, visual adopted, visual abstained, OOV, failed, attribute + groupId
    all_list = client.get(f"/desktop/product-intel/parsed-items?profileId={pid}").json()
    assert all_list["total"] == 3
    assert [it["id"] for it in all_list["items"]] == ["item_failed_03", "item_oov_abst", "item_vis_ok"]

    vis_adopted = client.get(f"/desktop/product-intel/parsed-items?profileId={pid}&visualFilter=adopted").json()
    assert [it["id"] for it in vis_adopted["items"]] == ["item_vis_ok"]

    vis_abstained = client.get(f"/desktop/product-intel/parsed-items?profileId={pid}&visualFilter=abstained").json()
    assert [it["id"] for it in vis_abstained["items"]] == ["item_oov_abst"]

    oov_only = client.get(f"/desktop/product-intel/parsed-items?profileId={pid}&oovFilter=has_oov").json()
    assert [it["id"] for it in oov_only["items"]] == ["item_oov_abst"]

    by_group = client.get(
        f"/desktop/product-intel/parsed-items?profileId={pid}&attrCode=series&groupId=grp_series_reverso"
    ).json()
    assert [it["id"] for it in by_group["items"]] == ["item_vis_ok"]

    by_attr_only = client.get(f"/desktop/product-intel/parsed-items?profileId={pid}&attrCode=case_diameter_mm").json()
    assert [it["id"] for it in by_attr_only["items"]] == ["item_vis_ok"]

    # 3b. Multi-attribute combined AND search via `attrFilters`
    multi_match = client.get(
        f"/desktop/product-intel/parsed-items?profileId={pid}",
        params={
            "attrFilters": json.dumps(
                [
                    {"attrCode": "brand", "groupId": "grp_brand_jlc"},
                    {"attrCode": "series", "groupId": "grp_series_reverso"},
                    {"attrCode": "strap_material", "groupId": "grp_strap_metal"},
                ]
            )
        },
    ).json()
    assert multi_match["total"] == 1
    assert [it["id"] for it in multi_match["items"]] == ["item_vis_ok"]

    multi_conflict = client.get(
        f"/desktop/product-intel/parsed-items?profileId={pid}",
        params={
            "attrFilters": json.dumps(
                [
                    {"attrCode": "brand", "groupId": "grp_brand_jlc"},
                    {"attrCode": "bezel_material", "groupId": "grp_bezel_oov"},
                ]
            )
        },
    ).json()
    assert multi_conflict["total"] == 0
    assert multi_conflict["items"] == []

    # 3c. Multi-dataset OR filter via `datasetNames`
    multi_ds = client.get(
        f"/desktop/product-intel/parsed-items?profileId={pid}&datasetNames=xbiao_watch_products,lxa_market_products"
    ).json()
    assert multi_ds["total"] >= 2
    assert all(it["sourceDataset"] in ("xbiao_watch_products", "lxa_market_products") for it in multi_ds["items"])

    # 4. Detail endpoint: visual bbox overlay, raw->canonical rewrite, span highlight, and OOV fork path
    d1 = client.get("/desktop/product-intel/parsed-items/item_vis_ok").json()
    assert d1["visualCanvas"]["hasVisualEvaluation"] is True
    strap_vis = next(s for s in d1["visualCanvas"]["slots"] if s["attrCode"] == "strap_material")
    assert strap_vis["outcome"] == "adopted"
    assert strap_vis["bbox"] == [340, 40, 620, 955]
    assert strap_vis["observation"] == "双表耳相连金属链节与活动接合"

    brand_m = next(a for a in d1["attributeMatrix"] if a["code"] == "brand")
    assert brand_m["isRewritten"] is True
    assert brand_m["rawValue"] == "Jaeger/积家"
    assert brand_m["canonicalValue"] == "Jaeger-LeCoultre/积家"
    assert brand_m["decisionPath"]["sourceNode"]["highlightRanges"] == [[0, 9]]

    diam_m = next(a for a in d1["attributeMatrix"] if a["code"] == "case_diameter_mm")
    assert diam_m["isRewritten"] is True
    assert diam_m["rawValue"] == "42毫米"
    assert diam_m["canonicalValue"] == "42mm"
    assert "42" in (diam_m["decisionPath"]["parseNode"]["unitInfo"] or "")

    d2 = client.get("/desktop/product-intel/parsed-items/item_oov_abst").json()
    bezel_m = next(a for a in d2["attributeMatrix"] if a["code"] == "bezel_material")
    assert bezel_m["finalStatus"] == "pending_oov"
    assert bezel_m["displayValue"] == "镶嵌54颗长方型切割彩色宝石"
    assert bezel_m["decisionPath"]["projectionNode"]["outcome"] == "pending_oov"

    strap_abst = next(s for s in d2["visualCanvas"]["slots"] if s["attrCode"] == "strap_material")
    assert strap_abst["outcome"] == "abstained"
    assert strap_abst["bbox"] == [310, 60, 680, 940]


def test_attribute_center_perf_endpoints_attr_counts_compact_jobs_and_gzip(tmp_path: Path) -> None:
    client, pid = _seed_v42_parsed_items(tmp_path)
    pi_store = client.app.state.product_intel_service.store

    # 1. Fast attr-counts endpoint returns per-attr counts without scanning all groups on frontend
    counts_res = client.get(f"/desktop/product-intel/groups/attr-counts?profileId={pid}")
    assert counts_res.status_code == 200
    counts = counts_res.json()["counts"]
    assert counts["brand"] >= 1
    assert counts["bezel_material"] >= 1

    # 2. GET /jobs strips heavy attempts/redo/redoInputs/config by default, preserving lightweight fields
    heavy_job = pi_store.create_job(
        profile_id=pid,
        dataset_name="xbiao_watch_products",
        total=100,
        job_params={
            "kind": "backfill",
            "concurrency": 16,
            "attempts": {"big": "x" * 2048},
            "redo": {"big": "y" * 2048},
            "redoInputs": {"big": "z" * 2048},
            "config": {"big": "w" * 2048},
        },
    )
    compact_jobs = client.get(f"/desktop/product-intel/jobs?profileId={pid}").json()["jobs"]
    compact_target = next(j for j in compact_jobs if j["id"] == heavy_job["id"])
    assert compact_target["jobParams"]["kind"] == "backfill"
    assert compact_target["jobParams"]["concurrency"] == 16
    for heavy_key in ("attempts", "redo", "redoInputs", "config"):
        assert heavy_key not in compact_target["jobParams"]

    full_jobs = client.get(f"/desktop/product-intel/jobs?profileId={pid}&includeHeavy=true").json()["jobs"]
    full_target = next(j for j in full_jobs if j["id"] == heavy_job["id"])
    assert "attempts" in full_target["jobParams"]

    # 3. GZipMiddleware compresses large JSON responses (like /profiles/{pid}/tree)
    tree_res = client.get(
        f"/desktop/product-intel/profiles/{pid}/tree",
        headers={"Accept-Encoding": "gzip"},
    )
    assert tree_res.status_code == 200
    assert tree_res.headers.get("content-encoding") == "gzip"
    assert tree_res.json()["profileId"] == pid


def test_parsed_items_same_style_clusters_and_drilldown(tmp_path: Path) -> None:
    client, pid = _seed_v42_parsed_items(tmp_path)
    pi_store = client.app.state.product_intel_service.store

    # Clone item_vis_ok's canonical groups into a second cross-dataset record with different raw wording
    with pi_store._lock, closing(pi_store._connect()) as conn:
        base = conn.execute("SELECT * FROM pi_items WHERE id = 'item_vis_ok'").fetchone()
        assert base is not None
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
                    "item_vis_ok_dup",
                    pid,
                    1,
                    "lxa_market_products:rec_dup_1",
                    "lxa_market_products",
                    "rec_dup_1",
                    "积家 翻转 42mm 精钢",
                    base["input_images_json"],
                    json.dumps({"title": "积家 翻转系列 42mm 精钢链带", "brand_name": "积家"}, ensure_ascii=False),
                    "[]",
                    base["routed_category"],
                    base["canonical_brand"],
                    base["attributes_json"],
                    base["groups_json"],
                    base["trace_json"],
                    "hash_dup_1",
                    1,
                    "completed",
                    None,
                    base["last_success_release_id"],
                    "completed",
                    None,
                    "2026-12-17T06:10:00Z",
                    "2026-12-17T06:10:00Z",
                ),
            )

    facets = client.get(f"/desktop/product-intel/parsed-items/facets?profileId={pid}").json()
    assert facets["totals"]["sameStyleGroupCount"] == 1
    assert facets["totals"]["sameStyleItemCount"] == 2

    only_same = client.get(f"/desktop/product-intel/parsed-items?profileId={pid}&onlySameStyle=true").json()
    assert only_same["total"] == 2
    assert {it["id"] for it in only_same["items"]} == {"item_vis_ok", "item_vis_ok_dup"}
    assert only_same["items"][0]["sameStyleKey"] == only_same["items"][1]["sameStyleKey"]
    assert all(it["sameStyleCount"] == 2 for it in only_same["items"])

    drill = client.get(f"/desktop/product-intel/parsed-items?profileId={pid}&sameStyleOf=item_vis_ok").json()
    assert drill["total"] == 2
    assert drill["items"][0]["id"] == "item_vis_ok"
    assert drill["items"][1]["id"] == "item_vis_ok_dup"
    assert drill["sameStyleMeta"]["groupSize"] == 2
    assert drill["sameStyleMeta"]["anchorItemId"] == "item_vis_ok"
    attr_vals = {a["code"]: a["value"] for a in drill["sameStyleMeta"]["attributes"]}
    assert attr_vals["brand"] == "Jaeger-LeCoultre/积家"
    assert attr_vals["series"] == "Reverso翻转腕表"

    # Incremental update test: insert a 3rd identical-style item and verify cache picks it up immediately
    with pi_store._lock, closing(pi_store._connect()) as conn:
        base = conn.execute("SELECT * FROM pi_items WHERE id = 'item_vis_ok'").fetchone()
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
                    "item_vis_ok_dup2",
                    pid,
                    1,
                    "xbiao_watch_products:rec_dup_2",
                    "xbiao_watch_products",
                    "rec_dup_2",
                    "JLC Reverso 42mm",
                    base["input_images_json"],
                    json.dumps({"title": "JLC Reverso 42mm 金属链带"}, ensure_ascii=False),
                    "[]",
                    base["routed_category"],
                    base["canonical_brand"],
                    base["attributes_json"],
                    base["groups_json"],
                    base["trace_json"],
                    "hash_dup_2",
                    1,
                    "completed",
                    None,
                    base["last_success_release_id"],
                    "completed",
                    None,
                    "2026-12-17T06:20:00Z",
                    "2026-12-17T06:20:00Z",
                ),
            )

    detail_after = client.get("/desktop/product-intel/parsed-items/item_vis_ok").json()
    assert detail_after["sameStyleCount"] == 3
    only_same_after = client.get(f"/desktop/product-intel/parsed-items?profileId={pid}&onlySameStyle=true").json()
    assert only_same_after["total"] == 3

