"""Unit & HTTP API tests for v5 Entity-First Standard Product Catalog & Dynamic Attribute Library."""

from __future__ import annotations

from pathlib import Path
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.product_intel_routes import create_product_intel_router
from product_intel.service import ProductIntelService
from product_intel.store import ProductIntelStore


def test_v5_multi_value_multi_source_and_vision_referee(tmp_path: Path) -> None:
    store = ProductIntelStore(tmp_path)
    pid = "prof_v5_test"

    # Create 3 source records under ROLEX 126334 -> split visually into 2 Standard Products (Blue Dial vs Silver Dial)
    r1 = store.v5.upsert_source_record(
        profile_id=pid,
        source_dataset="xbiao_watch_products",
        source_record_id="rec_1",
        raw_title="劳力士日志型 126334 蓝盘五珠链",
        image_url="https://example.com/126334-blue-1.jpg",
        category="腕表",
        brand="ROLEX/劳力士",
        norm_brand="rolex",
        raw_model_code="126334",
        resolved_model_code="126334",
        model_resolution_source="source_text",
        sku_fields={"公价": "84900"},
    )
    r2 = store.v5.upsert_source_record(
        profile_id=pid,
        source_dataset="std_sku_products",
        source_record_id="rec_2",
        raw_title="ROLEX 126334 蓝色表盘 41mm",
        image_url="https://example.com/126334-blue-2.jpg",
        category="腕表",
        brand="ROLEX/劳力士",
        norm_brand="rolex",
        raw_model_code="126334",
        resolved_model_code="126334",
        model_resolution_source="source_text",
    )
    r3 = store.v5.upsert_source_record(
        profile_id=pid,
        source_dataset="lxa_market_products",
        source_record_id="rec_3",
        raw_title="劳力士 126334 银盘罗马字",
        image_url="https://example.com/126334-silver.jpg",
        category="腕表",
        brand="ROLEX/劳力士",
        norm_brand="rolex",
        raw_model_code="",
        resolved_model_code="126334",
        model_resolution_source="vision_search_recovered",
    )

    e_blue = store.v5.create_entity(
        profile_id=pid,
        category="腕表",
        brand="ROLEX/劳力士",
        norm_brand="rolex",
        model_code="126334",
        variant_label="蓝盘条钉 · 五珠链",
        rep_record_id=r1,
        rep_image_url="https://example.com/126334-blue-1.jpg",
        source_record_ids=[r1, r2],
    )
    e_silver = store.v5.create_entity(
        profile_id=pid,
        category="腕表",
        brand="ROLEX/劳力士",
        norm_brand="rolex",
        model_code="126334",
        variant_label="银盘罗马 · 蚝式带",
        rep_record_id=r3,
        rep_image_url="https://example.com/126334-silver.jpg",
        source_record_ids=[r3],
    )

    # Same value from multiple sources should merge into 1 value row with 2 sources (and synonym attr name 表壳直径 -> 表径!)
    store.v5.upsert_entity_attr_value(
        profile_id=pid, entity_id=e_blue, category="腕表",
        attr_name="表壳直径", value="41 mm",
        sources=[{"type": "source_db", "label": "腕表之家", "grade": "S", "count": 1}],
    )
    store.v5.upsert_entity_attr_value(
        profile_id=pid, entity_id=e_blue, category="腕表",
        attr_name="表径", value="41mm",
        sources=[{"type": "official_web", "label": "劳力士官网", "grade": "A", "url": "https://rolex.com/126334"}],
    )
    # Multi-value conflict on 表盘颜色: 黑色 (source_db) vs 亮蓝色 (official_web)
    store.v5.upsert_entity_attr_value(
        profile_id=pid, entity_id=e_blue, category="腕表",
        attr_name="表盘颜色", value="黑色",
        sources=[{"type": "source_db", "label": "标准商品库", "grade": "S", "count": 1}],
    )
    store.v5.upsert_entity_attr_value(
        profile_id=pid, entity_id=e_blue, category="腕表",
        attr_name="表盘颜色", value="亮蓝色",
        sources=[{"type": "official_web", "label": "劳力士官网", "grade": "A", "url": "https://rolex.com/126334"}],
    )
    # Single-value attribute that contradicts photo (source says 光面表圈, photo clearly shows 三角坑纹狗牙圈!)
    store.v5.upsert_entity_attr_value(
        profile_id=pid, entity_id=e_blue, category="腕表",
        attr_name="表圈款式", value="光面表圈",
        sources=[{"type": "source_db", "label": "标准商品库", "grade": "S", "count": 1}],
    )

    # Silver entity shares 41mm, diverges on 表盘颜色 (银色)
    store.v5.upsert_entity_attr_value(
        profile_id=pid, entity_id=e_silver, category="腕表",
        attr_name="表径", value="41mm",
        sources=[{"type": "official_web", "label": "劳力士官网", "grade": "A"}],
    )
    store.v5.upsert_entity_attr_value(
        profile_id=pid, entity_id=e_silver, category="腕表",
        attr_name="表盘颜色", value="银色",
        sources=[{"type": "official_web", "label": "劳力士官网", "grade": "A"}],
    )

    # Step 5 Independent Vision Referee on e_blue:
    # 1. Recommends 亮蓝色 on multi-value 表盘颜色 (appends 看图 to sources)
    # 2. Adds new contradicting value 三角坑纹圈 on single-value 表圈款式 (is_vision_new=1)
    # 3. Adds missing visible attribute 表带款式 = 五珠链 (is_vision_supplement=1)
    store.v5.apply_vision_referee(
        profile_id=pid,
        entity_id=e_blue,
        category="腕表",
        vision_summary="蓝色放射纹表盘配三角坑纹表圈和五珠链钢带",
        vision_audit_note="确认亮蓝盘并发现表圈矛盾",
        multi_value_recommendations=[
            {"attr_name": "表盘颜色", "visually_observable": True, "recommended_value": "亮蓝色", "reason": "图1清晰为深蓝/亮蓝色放射纹盘面"},
        ],
        contradiction_additions=[
            {"attr_name": "表圈款式", "vision_value": "三角坑纹圈（狗牙圈）", "reason": "实拍表圈为经典锯齿状三角坑纹，并非光面"},
        ],
        missing_supplements=[
            {"attr_name": "表带款式", "value": "五珠链（纪念型表带）", "reason": "图1表带为五节链节结构"},
        ],
    )

    detail = store.v5.get_entity_detail(e_blue)
    assert detail is not None
    assert detail["sourceRecordCount"] == 2
    assert len(detail["siblingEntities"]) == 1
    assert detail["hasMultiValueConflict"] is True
    assert detail["hasVisionAlert"] is True

    by_attr = {a["attrName"]: a for a in detail["attributes"]}
    # 表径 merged both sources into 1 value!
    assert by_attr["表径"]["valueCount"] == 1
    assert by_attr["表径"]["values"][0]["sourceCount"] == 2
    # 表盘颜色 has 2 values, 亮蓝色 recommended by vision with 2 sources (官网 + 看图)!
    assert by_attr["表盘颜色"]["valueCount"] == 2
    assert by_attr["表盘颜色"]["recommendedValue"] == "亮蓝色"
    assert by_attr["表盘颜色"]["recommendedBy"] == "vision"
    blue_val = [v for v in by_attr["表盘颜色"]["values"] if v["value"] == "亮蓝色"][0]
    assert {s["type"] for s in blue_val["sources"]} == {"official_web", "vision"}
    # 表圈款式 now has 2 values, new vision value flagged as vision alert!
    assert by_attr["表圈款式"]["hasVisionAlert"] is True
    assert by_attr["表圈款式"]["recommendedValue"] == "三角坑纹圈（狗牙圈）"
    # 表带款式 supplemented by vision!
    assert by_attr["表带款式"]["hasVisionSupplement"] is True

    # Dynamic Attribute Library at model scope splits sharedSpecs vs variantDiffs!
    lib = store.v5.get_attr_library(pid, category="腕表", norm_brand="rolex", norm_model="126334")
    assert lib["scope"]["entityCount"] == 2
    shared_names = {x["attrName"] for x in lib["sharedSpecs"]}
    diff_names = {x["attrName"] for x in lib["variantDiffs"]}
    assert "表径" in shared_names
    assert "表盘颜色" in diff_names

    # Merge attribute names & human split/merge entities
    split_res = store.v5.split_entity(e_blue, [r2], variant_label="人工拆出测试")
    assert split_res["movedRecords"] == 1
    merge_res = store.v5.merge_entities(e_blue, [split_res["newEntityId"]])
    assert merge_res["sourceRecordCount"] == 2


def test_v5_http_routes_end_to_end(tmp_path: Path) -> None:
    svc = ProductIntelService(tmp_path)
    app = FastAPI()
    app.include_router(create_product_intel_router(svc))
    client = TestClient(app)

    pid = "prof_api"
    r1 = svc.store.v5.upsert_source_record(
        profile_id=pid,
        source_dataset="std_sku_products",
        source_record_id="s1",
        raw_title="PRADA 1BH222 黑色尼龙包",
        image_url="https://example.com/p.jpg",
        category="箱包",
        brand="PRADA/普拉达",
        norm_brand="prada",
        raw_model_code="1BH222",
        resolved_model_code="1BH222",
        model_resolution_source="source_text",
    )
    eid = svc.store.v5.create_entity(
        profile_id=pid,
        category="箱包",
        brand="PRADA/普拉达",
        norm_brand="prada",
        model_code="1BH222",
        variant_label="黑色尼龙月牙包",
        rep_record_id=r1,
        rep_image_url="https://example.com/p.jpg",
        source_record_ids=[r1],
    )
    svc.store.v5.upsert_entity_attr_value(
        profile_id=pid, entity_id=eid, category="箱包",
        attr_name="外部面料名称", value="Re-Nylon 再生尼龙",
        sources=[{"type": "official_web", "label": "Prada官网", "grade": "A"}],
    )

    # 1. Tree & entities list & detail
    tree = client.get(f"/desktop/product-intel/v5/catalog/tree?profileId={pid}").json()
    assert tree["summary"]["totalEntities"] == 1
    ents = client.get(f"/desktop/product-intel/v5/catalog/entities?profileId={pid}&category=箱包").json()
    assert ents["total"] == 1
    det = client.get(f"/desktop/product-intel/v5/catalog/entities/{eid}").json()
    assert det["modelCode"] == "1BH222"

    # 2. Human custom locked value (with CSRF token)
    csrf = client.get("/desktop/product-intel/csrf-token").json()["csrfToken"]
    csrf_hdrs = {"X-Product-Hub-CSRF": csrf, "Origin": "http://testserver"}
    resp = client.post(
        f"/desktop/product-intel/v5/catalog/entities/{eid}/select-value",
        headers=csrf_hdrs,
        json={"attrName": "外部面料名称", "customValue": "再生尼龙（Re-Nylon）", "note": "人工定稿"},
    )
    assert resp.status_code == 200

    # 3. Attribute library & merge attribute name
    lib = client.get(f"/desktop/product-intel/v5/attr-library?profileId={pid}&category=箱包").json()
    assert lib["totalAttributes"] == 1
    mresp = client.post(
        "/desktop/product-intel/v5/attr-library/merge-names",
        headers=csrf_hdrs,
        json={"profileId": pid, "category": "箱包", "sourceName": "外部面料名称", "targetName": "外部材质"},
    )
    assert mresp.status_code == 200
    assert mresp.json()["mergedInto"] == "外部材质"

    lib2 = client.get(f"/desktop/product-intel/v5/attr-library?profileId={pid}&category=箱包").json()
    assert [a["attrName"] for a in lib2["attributes"]] == ["外部材质"]
