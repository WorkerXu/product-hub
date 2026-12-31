"""Unit and integration tests for the v3 hybrid 4-stage pipeline, Option-A 5-gate audit, and human review lock."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.parsed_items_inspector import get_parsed_item_detail, get_parsed_items_facets, list_parsed_items
from product_intel.store import ProductIntelStore
from product_intel.v3_hybrid_pipeline import (
    build_v3_audit_bundle,
    compute_s1_s2_diffs,
    is_banned_aggregator,
    is_junk_image_url,
    is_valid_model_code,
    normalize_cache_key,
    normalize_download_url,
)


def test_model_code_and_cache_key_normalization():
    assert is_valid_model_code("1BB846_NZV_F0009_V_XOO")
    assert is_valid_model_code("H211954Z H90")
    assert is_valid_model_code("G02819 B13973 94305")
    assert not is_valid_model_code("编码款")
    assert not is_valid_model_code("无货号")
    assert not is_valid_model_code("38码")
    assert normalize_cache_key("PRADA/普拉达", "1BB846_NZV_F0009_V_XOO") == normalize_cache_key("Prada", "1BB846-NZV-F0009-V-XOO")
    assert normalize_cache_key("LONGINES/浪琴", "L4.908.4.51.6") == normalize_cache_key("浪琴", "L49084516")


def test_url_filters_and_unwrapping():
    assert is_banned_aggregator("https://cards.keenable.ai/w/01a2cb79")
    assert not is_banned_aggregator("https://www.kream.co.kr/products/210835")
    assert is_junk_image_url("https://example.com/icons/brand.svg")
    assert is_junk_image_url("https://example.com/cdn/105x105/thumb.jpg")
    assert not is_junk_image_url("https://example.com/cdn/610x610/hero.jpg")
    assert (
        normalize_download_url("https://www.astrua.com/_next/image?url=https%3A%2F%2Fmedia.astrua.com%2F01.jpeg&w=3840&q=80")
        == "https://media.astrua.com/01.jpeg"
    )
    assert "width=800" in normalize_download_url("https://shop.test/img.png?v=1&width=100")
    assert "s_800" in normalize_download_url("https://cdn.test/img.jpg?x-oss-process=image/resize,s_96/format,webp")


def test_s1_s2_diff_distinguishes_red_size_mismatch_vs_yellow_axis_swap():
    # Dior #32 real size mismatch (18x11x6.5 vs 11.5x9.5x1.7) -> RED!
    diffs_red = compute_s1_s2_diffs(
        "箱包",
        {"series": "CD Signature", "length_cm": "18.00", "height_cm": "11.00", "depth_cm": "6.50"},
        "箱包",
        {"series": "CD Icon", "length_cm": "11.50", "height_cm": "9.50", "depth_cm": "1.70"},
        "B",
    )
    by_attr = {d["attr"]: d for d in diffs_red}
    assert by_attr["length_cm"]["severity"] == "red"
    assert by_attr["depth_cm"]["severity"] == "red"
    assert by_attr["series"]["severity"] == "yellow"

    # Prada #25 pure axis swap (11.5x11x20 vs 20x11x11.5) -> YELLOW (not red)!
    diffs_swap = compute_s1_s2_diffs(
        "箱包",
        {"length_cm": "11.5", "height_cm": "11.0", "depth_cm": "20.0"},
        "箱包",
        {"length_cm": "20.0", "height_cm": "11.0", "depth_cm": "11.5"},
        "B",
    )
    assert all(d["severity"] == "yellow" for d in diffs_swap)


def test_strict_option_a_5_gates_auto_approve_vs_pending_review():
    # Case 1: All 5 strict Option-A gates pass -> auto_approved
    s1_clean = {"category": "箱包", "search_query": "GUCCI 479197", "attributes": {"brand": "GUCCI", "model_code": "479197", "color": "米色"}}
    s2_clean = {
        "category": "箱包",
        "evidence_grade": "B",
        "attributes": {"brand": "GUCCI", "model_code": "479197", "color": "米色", "exterior_material": "GG Supreme帆布"},
        "sources": [{"title": "LN-CC", "url": "https://ln-cc.com/item"}],
        "validated_ref_images": [{"filename": "ref_abc.jpg", "domain": "ln-cc.com", "origDim": "800x800"}],
    }
    s3_clean = {
        "triggered": True,
        "mode": "dual_image_verify",
        "photo_match": "match",
        "ref_image_quality": "clean",
        "ref_comparison": "双图一致",
        "final_category": "箱包",
        "visual_supplements": {"pattern": "满版GG老花"},
        "adjudications": [],
    }
    bundle_ok = build_v3_audit_bundle(s1_clean, s2_clean, s3_clean)
    assert bundle_ok["reviewStatus"] == "auto_approved"
    assert bundle_ok["v3Audit"]["counts"]["red"] == 0
    assert bundle_ok["v3Audit"]["counts"]["yellow"] == 0

    # Case 2: Single YELLOW series discrepancy -> MUST hold as pending_review under Option A!
    s1_yel = {**s1_clean, "attributes": {"brand": "GUCCI", "model_code": "479197", "series": "WrongSeries"}}
    s2_yel = {**s2_clean, "attributes": {**s2_clean["attributes"], "series": "Padlock"}}
    bundle_yel = build_v3_audit_bundle(s1_yel, s2_yel, s3_clean)
    assert bundle_yel["reviewStatus"] == "pending_review"
    assert bundle_yel["reviewPriority"] == "medium"
    assert bundle_yel["v3Audit"]["counts"]["yellow"] == 1

    # Case 3: Missing ref image -> MUST hold as pending_review under Option A!
    s3_noref = {**s3_clean, "mode": "single_image_verify", "ref_image_quality": "none"}
    bundle_noref = build_v3_audit_bundle(s1_clean, s2_clean, s3_noref)
    assert bundle_noref["reviewStatus"] == "pending_review"


def test_store_upsert_human_review_lock_and_inspector_roundtrip(tmp_path: Path):
    store = ProductIntelStore(tmp_path)
    prof = store.create_profile(name="v3测试方案")
    pid = prof["id"]

    # Cache roundtrip
    store.upsert_model_search_cache(
        cache_key="dior::2ESBH027CDIH604",
        norm_brand="dior",
        norm_model="2ESBH027CDIH604",
        category="箱包",
        evidence_grade="B",
        verification_note="Kream + Poizon verified",
        attributes={"brand": "DIOR/迪奥", "series": "CD Icon"},
        sources=[{"title": "Kream", "url": "https://kream.co.kr/products/210835"}],
        ref_images=[{"filename": "ref_test1.jpg", "domain": "kream.co.kr", "origDim": "600x600"}],
    )
    cached = store.get_model_search_cache("dior::2ESBH027CDIH604")
    assert cached is not None
    assert cached["evidenceGrade"] == "B"
    assert cached["refImages"][0]["filename"] == "ref_test1.jpg"

    # Build a pending_review item with red + yellow conflicts
    s1 = {"category": "箱包", "search_query": "DIOR 2ESBH027CDI-H604", "attributes": {"brand": "DIOR", "series": "CD Signature", "length_cm": "18"}}
    s2 = {
        "category": "箱包",
        "evidence_grade": "B",
        "attributes": {"brand": "DIOR", "series": "CD Icon", "length_cm": "11.5"},
        "sources": [{"title": "Kream", "url": "https://kream.co.kr/products/210835"}],
        "validated_ref_images": [{"filename": "ref_test1.jpg", "domain": "kream.co.kr", "origDim": "600x600"}],
    }
    s3 = {
        "triggered": True,
        "mode": "dual_image_verify",
        "photo_match": "match",
        "ref_image_quality": "clean",
        "ref_comparison": "双图一致",
        "final_category": "箱包",
        "visual_supplements": {},
        "adjudications": [{"attr": "series", "stage1": "CD Signature", "stage2": "CD Icon", "image": "CD Icon标", "final": "CD Icon", "reason": "实拍为CD Icon"}],
    }
    bundle = build_v3_audit_bundle(s1, s2, s3)
    iid = store.upsert_v3_parsed_item(
        profile_id=pid,
        source_dataset="lxa_market_products",
        source_record_id="rec_test_32",
        item_key="lxa_market_products::rec_test_32",
        input_text="DIOR CD Signature 2ESBH027CDI-H604",
        input_images=["https://example.com/prod.jpg"],
        bound_fields={"title": "DIOR CD Signature 2ESBH027CDI-H604"},
        routed_category=bundle["finalCategory"],
        attributes=bundle["attributes"],
        v3_audit=bundle["v3Audit"],
        evidence_grade=bundle["evidenceGrade"],
        review_status=bundle["reviewStatus"],
        review_priority=bundle["reviewPriority"],
        image_triggered=True,
    )

    facets = get_parsed_items_facets(store, profile_id=pid)
    assert facets["totals"]["pendingReview"] == 1
    assert facets["totals"]["highPriorityPending"] == 1

    listed = list_parsed_items(store, profile_id=pid, review_status="pending_review")
    assert listed["total"] == 1
    assert listed["items"][0]["v3Summary"]["redCount"] == 1
    assert listed["items"][0]["v3Summary"]["yellowCount"] == 1

    # Human reviewer chooses stage1 length=18 and accepts series=CD Icon -> approve!
    store.apply_parsed_item_review(
        iid,
        decision="approve",
        overrides={"length_cm": {"value": "18", "choice": "stage1"}},
    )
    detail = get_parsed_item_detail(store, item_id=iid)
    assert detail["v3Audit"]["reviewStatus"] == "human_approved"
    f_len = next(f for f in detail["v3Audit"]["auditFields"] if f["code"] == "length_cm")
    assert f_len["finalValue"] == "18"
    assert f_len["humanLocked"] is True

    # Re-running pipeline upsert MUST preserve humanLocked length_cm="18" & human_approved status!
    store.upsert_v3_parsed_item(
        profile_id=pid,
        source_dataset="lxa_market_products",
        source_record_id="rec_test_32",
        item_key="lxa_market_products::rec_test_32",
        input_text="DIOR CD Signature 2ESBH027CDI-H604",
        input_images=["https://example.com/prod.jpg"],
        bound_fields={"title": "DIOR CD Signature 2ESBH027CDI-H604"},
        routed_category=bundle["finalCategory"],
        attributes=bundle["attributes"],
        v3_audit=bundle["v3Audit"],
        evidence_grade=bundle["evidenceGrade"],
        review_status=bundle["reviewStatus"],
        review_priority=bundle["reviewPriority"],
        image_triggered=True,
    )
    detail_after = get_parsed_item_detail(store, item_id=iid)
    assert detail_after["v3Audit"]["reviewStatus"] == "human_approved"
    f_len2 = next(f for f in detail_after["v3Audit"]["auditFields"] if f["code"] == "length_cm")
    assert f_len2["finalValue"] == "18"
    assert f_len2["humanLocked"] is True


def test_http_routes_v3_review_and_ref_images(tmp_path: Path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.product_intel_routes import create_product_intel_router
    from backend.review_auth import LOCAL, ReviewAuth
    from product_intel.service import ProductIntelService

    svc = ProductIntelService(tmp_path)
    store = svc.store
    prof = store.create_profile(name="http-test")
    pid = prof["id"]

    # Create a real cached ref jpg
    ref_file = store.ref_images_dir / "ref_demo1234.jpg"
    ref_file.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 32)

    s1 = {"category": "箱包", "search_query": "DIOR 2ESBH027CDI-H604", "attributes": {"brand": "DIOR", "series": "CD Signature"}}
    s2 = {
        "category": "箱包",
        "evidence_grade": "B",
        "attributes": {"brand": "DIOR", "series": "CD Icon"},
        "sources": [{"title": "Kream", "url": "https://kream.co.kr/products/210835"}],
        "validated_ref_images": [{"filename": "ref_demo1234.jpg", "domain": "kream.co.kr", "origDim": "600x600"}],
    }
    s3 = {"triggered": True, "mode": "dual_image_verify", "photo_match": "match", "ref_image_quality": "clean", "ref_comparison": "双图一致", "final_category": "箱包", "visual_supplements": {}, "adjudications": []}
    bundle = build_v3_audit_bundle(s1, s2, s3)
    iid = store.upsert_v3_parsed_item(
        profile_id=pid,
        source_dataset="lxa_market_products",
        source_record_id="rec_http_1",
        item_key="lxa_market_products::rec_http_1",
        input_text="DIOR CD Signature",
        input_images=["https://example.com/1.jpg"],
        bound_fields={"title": "DIOR CD Signature"},
        routed_category=bundle["finalCategory"],
        attributes=bundle["attributes"],
        v3_audit=bundle["v3Audit"],
        evidence_grade=bundle["evidenceGrade"],
        review_status=bundle["reviewStatus"],
        review_priority=bundle["reviewPriority"],
        image_triggered=True,
    )

    app = FastAPI()
    auth = ReviewAuth(tmp_path, mode=LOCAL, host="127.0.0.1")
    app.include_router(create_product_intel_router(svc, auth=auth))
    client = TestClient(app)

    # 1. Ref image endpoint serves cached image & blocks traversal
    r_img = client.get("/desktop/product-intel/ref-images/ref_demo1234.jpg")
    assert r_img.status_code == 200
    assert r_img.headers["content-type"].startswith("image/jpeg")
    assert client.get("/desktop/product-intel/ref-images/..%2Fsecret.jpg").status_code in (400, 404)

    # 2. List with reviewStatus=pending_review
    r_list = client.get(f"/desktop/product-intel/parsed-items?profileId={pid}&reviewStatus=pending_review")
    assert r_list.status_code == 200
    assert r_list.json()["total"] == 1

    # 3. Detail returns v3Audit with enriched imageUrl
    r_det = client.get(f"/desktop/product-intel/parsed-items/{iid}")
    assert r_det.status_code == 200
    v3a = r_det.json()["v3Audit"]
    assert v3a["refImages"][0]["imageUrl"] == "/desktop/product-intel/ref-images/ref_demo1234.jpg"

    # 4. POST review with CSRF token
    csrf = client.get("/desktop/product-intel/csrf-token").json()["csrfToken"]
    r_rev = client.post(
        f"/desktop/product-intel/parsed-items/{iid}/review",
        headers={"X-Product-Hub-CSRF": csrf, "Origin": "http://testserver"},
        json={"decision": "approve", "overrides": {"series": {"value": "CD Icon", "choice": "stage2"}}},
    )
    assert r_rev.status_code == 200
    assert r_rev.json()["v3Audit"]["reviewStatus"] == "human_approved"
    assert client.get(f"/desktop/product-intel/parsed-items?profileId={pid}&reviewStatus=human_approved").json()["total"] == 1

