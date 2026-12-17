"""E2E verification of Product Hub Attribute Center alignment with the real v4.2 profile."""
from __future__ import annotations

from contextlib import closing, contextmanager
import json
import re
import socket
import threading
import time
from pathlib import Path

from playwright.sync_api import expect
import uvicorn

from backend.server import create_desktop_app
from product_intel.v4_profile import import_v4_bundle_to_store, load_v4_bundle_from_dir

ROOT = Path(__file__).resolve().parents[2]
VISUAL_PROFILE_DIR = ROOT / "product_intel" / "profiles" / "v4" / "visual"


@contextmanager
def v42_server(work: Path):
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
    pid = profile["id"]
    pi_store.update_settings({"engineMode": "v4"})

    # Seed realistic v4 jobs: one paused backfill job (resumable) and one completed catchup job.
    with closing(pi_store._connect()) as conn, conn:
        conn.execute(
            """
            INSERT INTO pi_jobs (
                id, profile_id, dataset_name, rule_id, binding_id, trigger_source,
                v4_kind, status, total, processed, succeeded, failed, cache_hit_count,
                image_triggered_count, dict_hit_count, llm_group_calls,
                new_groups_created, discoveries_found, resume_cursor_json, job_params_json,
                error_message, created_at
            ) VALUES (?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, ?, ?, ?, ?)
            """,
            (
                "pijob_v4_paused",
                pid,
                "xbiao_watch_products",
                "v4_backfill",
                "backfill",
                "paused",
                1200,
                480,
                475,
                5,
                120,
                18,
                json.dumps({"after": 480, "eof": False}),
                json.dumps({"kind": "backfill"}),
                "Upstream 9B endpoint timeout",
                "2026-12-17T01:00:00Z",
            ),
        )
        conn.execute(
            """
            INSERT INTO pi_jobs (
                id, profile_id, dataset_name, rule_id, binding_id, trigger_source,
                v4_kind, status, total, processed, succeeded, failed, cache_hit_count,
                image_triggered_count, dict_hit_count, llm_group_calls,
                new_groups_created, discoveries_found, resume_cursor_json, job_params_json,
                error_message, created_at
            ) VALUES (?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, ?, ?, NULL, ?)
            """,
            (
                "pijob_v4_done",
                pid,
                "std_sku_products",
                "v4_catchup",
                "catchup",
                "completed",
                300,
                300,
                298,
                2,
                64,
                9,
                json.dumps({"after": 300, "eof": True}),
                json.dumps({"kind": "catchup"}),
                "2026-12-17T01:05:00Z",
            ),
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
    assert srv.started, "v4.2 test server failed to start"
    try:
        yield f"http://127.0.0.1:{port}", pid
    finally:
        srv.should_exit = True
        thread.join(timeout=5)
        sock.close()


def test_v42_profile_readonly_visual_contract_jobs_and_trace(browser, tmp_path):
    with v42_server(tmp_path) as (url, pid):
        context = browser.new_context(viewport={"width": 1440, "height": 900}, locale="zh-CN")
        errors: list[str] = []
        context.on("weberror", lambda err: errors.append(str(err.error)))
        page = context.new_page()
        page.set_default_timeout(8000)

        try:
            page.goto(url)
            page.locator('[aria-label="属性中心"],[title="属性中心"]').first.click()
            page.get_by_role("tab", name="方案与字段", exact=True).wait_for()

            # 1. Top tabs: 4 core tabs kept, obsolete "新属性发现" hidden for v4.2
            for name in ("方案与字段", "属性组与别名", "批量审核与发布", "试跑与批跑"):
                expect(page.get_by_role("tab", name=name, exact=True)).to_be_visible()
            expect(page.get_by_role("tab", name="新属性发现", exact=True)).to_have_count(0)

            # 2. Frozen badge & read-only guard on Tab 1
            expect(page.get_by_test_id("v4-frozen-badge")).to_contain_text("v4.2 冻结方案")
            for forbidden in ("新增下级分支", "新增属性"):
                expect(page.get_by_role("button", name=forbidden, exact=True)).to_have_count(0)
            expect(page.locator(".pi-switch-label").filter(has_text="新属性发现")).to_have_count(0)
            expect(page.locator(".pi-tree-add-btn")).to_have_count(0)

            # 3. Collapsible contract summary (collapsed by default, shows 11 enabled / 4 abstained)
            toggle = page.get_by_test_id("v4-contract-toggle")
            expect(toggle).to_have_attribute("aria-expanded", "false")
            expect(toggle).to_contain_text("视觉 11 启用 · 4 弃权")
            expect(toggle).to_contain_text("词表 3.0.9")
            expect(page.get_by_test_id("v4-contract-body")).to_have_count(0)
            toggle.click()
            body = page.get_by_test_id("v4-contract-body")
            expect(body).to_be_visible()
            expect(body).to_contain_text("原图短边 ≥ 100px")
            expect(body).to_contain_text("框短边 ≥ 96px")
            expect(body).to_contain_text("xbiao_watch_products")
            toggle.click()
            expect(body).to_have_count(0)

            # 4. Root table headers & zero legacy v3 copy
            table = page.locator(".pi-profile-detail .pi-table")

            def attr_row(code: str):
                return table.locator("tbody tr").filter(
                    has=page.locator(".pi-code-copy-btn", has_text=re.compile(rf"^{re.escape(code)}$"))
                )

            expect(table.locator("thead")).to_contain_text("归组与解析")
            expect(table.locator("thead")).to_contain_text("视觉策略")
            expect(table.locator("thead")).not_to_contain_text("操作")
            expect(table).not_to_contain_text("40组/批")
            expect(table).not_to_contain_text("标准词分批")
            expect(table).not_to_contain_text("自动沉淀")

            expect(attr_row("category")).to_contain_text("路由锚点")
            expect(attr_row("category")).to_contain_text("路由看图")
            expect(attr_row("brand")).to_contain_text("词典+M2归组")
            expect(attr_row("brand")).to_contain_text("品牌")
            expect(attr_row("model_code")).to_contain_text("型号编码")
            expect(attr_row("color")).to_contain_text("视觉启用")
            expect(attr_row("color")).to_contain_text("4 品类")

            # 5. Branch: 腕表 (1 enabled: strap_material, 2 abstained: dial_color/dial_shape, textOnly measures)
            page.locator(".pi-tree-select-btn").filter(has_text="腕表").click()
            expect(attr_row("strap_material")).to_contain_text("视觉启用")
            expect(attr_row("strap_material")).to_contain_text("表带")
            expect(attr_row("dial_color")).to_contain_text("视觉弃权")
            expect(attr_row("dial_color")).to_contain_text("表盘")
            expect(attr_row("dial_shape")).to_contain_text("视觉弃权")
            expect(attr_row("case_diameter_mm")).to_contain_text("硬参数解析")
            expect(attr_row("case_diameter_mm")).to_contain_text("多轴 mm")
            expect(attr_row("case_diameter_mm")).to_contain_text("文本专取")

            # Visual filter works on 腕表: 视觉弃权 -> 2 rows
            page.get_by_role("combobox", name="按视觉策略筛选", exact=True).click()
            page.locator(".arco-select-option").get_by_text("视觉弃权", exact=True).last.click()
            expect(table.locator("tbody tr")).to_have_count(2)
            page.get_by_role("button", name="重置", exact=True).click()

            # 6. Branch: 箱包 (bag_style + inherited color enabled, hardware_color abstained, dimensions_cm textOnly)
            page.locator(".pi-tree-select-btn").filter(has_text="箱包").click()
            expect(attr_row("bag_style")).to_contain_text("视觉启用")
            expect(attr_row("bag_style")).to_contain_text("包身")
            expect(attr_row("hardware_color")).to_contain_text("视觉弃权")
            expect(attr_row("hardware_color")).to_contain_text("五金")
            expect(attr_row("color")).to_contain_text("视觉启用")
            expect(attr_row("color")).to_contain_text("包身")
            expect(attr_row("dimensions_cm")).to_contain_text("文本专取")

            # 7. Branch: 首饰/饰品 (color abstained, jewelry_style & gemstone enabled, material derived from metal)
            page.locator(".pi-tree-select-btn").filter(has_text="首饰/饰品").click()
            expect(attr_row("color")).to_contain_text("视觉弃权")
            expect(attr_row("jewelry_style")).to_contain_text("视觉启用")
            expect(attr_row("gemstone")).to_contain_text("视觉启用")
            expect(attr_row("material")).to_contain_text("派生字段")
            expect(attr_row("material")).to_contain_text("源自 metal")
            expect(attr_row("metal")).to_contain_text("文本专取")

            # 8. Terminal branch: 非主品类
            page.locator(".pi-tree-select-btn").filter(has_text="非主品类").click()
            expect(page.locator(".pi-profile-detail")).to_contain_text("终止分支")

            # 9. Tab 4: jobs (paused + v4Kind + resume via csrfFetch) & v4 single-run trace
            page.get_by_role("tab", name="试跑与批跑", exact=True).click()
            paused_row = page.get_by_role("row").filter(has_text="pijob_v4_paused")
            expect(paused_row).to_contain_text("基线回填")
            expect(paused_row).to_contain_text("已暂停")
            expect(paused_row).to_contain_text("480 / 1,200")
            expect(paused_row).to_contain_text("成功 475")
            expect(paused_row).to_contain_text("缓存 120")
            expect(paused_row).to_contain_text("失败 5")

            done_row = page.get_by_role("row").filter(has_text="pijob_v4_done")
            expect(done_row).to_contain_text("增量追平")
            expect(done_row).to_contain_text("已完成")

            resume_headers: list[dict[str, str]] = []

            def fake_resume(route):
                resume_headers.append(dict(route.request.headers))
                route.fulfill(
                    status=200,
                    json={"job": {"id": "pijob_v4_resumed", "status": "queued", "datasetName": "xbiao_watch_products"}},
                )

            page.route("**/jobs/pijob_v4_paused/resume", fake_resume, times=1)
            paused_row.get_by_role("button", name="恢复任务 pijob_v4_paused", exact=True).click()
            expect(page.get_by_text("已恢复任务「xbiao_watch_products」", exact=False)).to_be_visible()
            assert len(resume_headers) == 1 and resume_headers[0].get("x-product-hub-csrf")

            # V4 single-run trace rendering (zero runtime error, no legacy "2B 分批命中")
            mock_v4_single = {
                "recordId": "rec_1",
                "profileId": pid,
                "status": "ok",
                "category": "腕表",
                "m2ReleaseId": "rel_v42_20261217",
                "latencyMs": 412.5,
                "matchedNodePath": [
                    {"nodeId": "root", "name": "根层", "depth": 0},
                    {"nodeId": "watch", "name": "腕表", "depth": 1, "routeAttrCode": "category", "routeGroupName": "腕表"},
                ],
                "calls": {"calls9bText": 1, "calls9bVisual": 1, "calls4b": 1, "calls4bText": 0, "calls4bImage": 1},
                "attributes": {
                    "brand": {"code": "brand", "status": "ok", "rawValue": "劳力士", "value": "劳力士", "source": "text", "sourceField": "title", "span": "劳力士", "conceptId": "brand_rolex"},
                    "strap_material": {"code": "strap_material", "status": "ok", "rawValue": "金属", "value": "金属", "source": "image", "conceptId": "mat_metal"},
                },
                "groups": {
                    "brand": {"groupCode": "grp_rolex_001", "canonicalName": "劳力士"},
                    "strap_material": {"groupCode": "grp_metal_001", "canonicalName": "金属"},
                },
                "oovEvidences": [
                    {"attrCode": "series", "rawValue": "水鬼绿盘", "sourceField": "title", "missReason": "oov_unmatched"},
                ],
                "trace": {
                    "engine": "v4",
                    "route": {"method": "4b_image", "category": "腕表", "calls4b": 1, "calls4bImage": 1},
                    "extract": {"terminal": False},
                    "visual": {
                        "stage": "completed",
                        "subject": "unique",
                        "eligibleCodes": ["strap_material"],
                        "slots": {
                            "strap_material": {
                                "part": "strap",
                                "eligible": True,
                                "accepted": True,
                                "applied": True,
                                "visualReason": "supported",
                                "projectionReason": "image",
                            }
                        },
                    },
                },
            }
            page.route("**/run-single", lambda r: r.fulfill(status=200, json=mock_v4_single), times=1)
            page.get_by_placeholder("粘贴商品标题、规格或详情文本").fill("劳力士 潜航者 腕表")
            page.get_by_role("button", name="开始试跑", exact=True).click()

            trace_stack = page.locator(".pi-trace-stack")
            expect(trace_stack).to_be_visible()
            expect(trace_stack).to_contain_text("4B 选图路由")
            expect(trace_stack).to_contain_text("9B 文本 1 次")
            expect(trace_stack).to_contain_text("9B 联合视觉 · 补全 1 槽")
            expect(trace_stack).to_contain_text("M2 投影")
            expect(trace_stack).to_contain_text("OOV 候选证据 (1)")
            expect(trace_stack).not_to_contain_text("2B 分批命中")

            # Expand per-attr trace detail on strap_material
            trace_stack.locator("tbody tr").filter(has_text="strap_material").get_by_role("button", name="轨迹").click()
            expect(trace_stack.locator(".pi-trace-detail-row")).to_contain_text("视觉：表带 · 视觉补全")
            expect(trace_stack.locator(".pi-trace-detail-row")).not_to_contain_text("分批数")

            # No horizontal overflow
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert not errors, errors
        finally:
            context.close()
