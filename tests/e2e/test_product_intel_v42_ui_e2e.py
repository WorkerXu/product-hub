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
from product_intel.v4_profile import (
    import_v4_bundle_to_store,
    load_v4_bundle_from_dir,
    load_v4_profile_from_store,
)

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
        yield f"http://127.0.0.1:{port}", pid, pi_store
    finally:
        srv.should_exit = True
        thread.join(timeout=5)
        sock.close()


def test_v42_profile_readonly_visual_contract_jobs_and_trace(browser, tmp_path):
    with v42_server(tmp_path) as (url, pid, _pi_store):
        context = browser.new_context(viewport={"width": 1440, "height": 900}, locale="zh-CN")
        errors: list[str] = []
        context.on("weberror", lambda err: errors.append(str(err.error)))
        page = context.new_page()
        page.set_default_timeout(8000)

        try:
            page.goto(url)
            page.locator('[aria-label="属性中心"],[title="属性中心"]').first.click()
            page.get_by_role("tab", name="方案与字段", exact=True).wait_for()

            pi_page = page.locator(".pi-page")
            sidebar = page.locator(".pi-tree-sidebar")
            detail_panel = page.locator(".pi-profile-detail")
            table = detail_panel.locator(".pi-table")
            drawer = page.get_by_test_id("pi-attr-detail-drawer")

            def attr_row(code: str):
                return table.locator("tbody tr").filter(
                    has=page.locator(".pi-code-copy-btn", has_text=re.compile(rf"^{re.escape(code)}$"))
                )

            # 1. Top tabs: 4 core tabs kept, obsolete "新属性发现" hidden for v4.2
            for name in ("方案与字段", "属性组与别名", "批量审核与发布", "试跑与批跑"):
                expect(page.get_by_role("tab", name=name, exact=True)).to_be_visible()
            expect(page.get_by_role("tab", name="新属性发现", exact=True)).to_have_count(0)

            # 2. Anti-manual decluttering: no contract box, frozen badge, v50, tutorial subtitle, or tree route dupes
            expect(page.get_by_test_id("v4-contract-summary")).to_have_count(0)
            expect(page.get_by_test_id("v4-frozen-badge")).to_have_count(0)
            expect(pi_page).not_to_contain_text("方案契约摘要")
            expect(pi_page).not_to_contain_text("v4.2 冻结方案")
            expect(pi_page).not_to_contain_text("v50")
            expect(pi_page).not_to_contain_text("管理属性方案、归组与别名")
            expect(pi_page.locator(".cf-summary-strip")).not_to_contain_text("v4.2")
            expect(pi_page.locator(".cf-summary-strip")).not_to_contain_text("M2 已发布")
            expect(detail_panel.locator(".pi-node-meta-strip")).to_have_count(0)
            expect(sidebar.locator(".pi-tree-route-badge")).to_have_count(0)
            expect(sidebar).not_to_contain_text("品类 = 腕表")
            expect(sidebar).not_to_contain_text("品类 = 箱包")
            expect(sidebar.get_by_role("button", name="示例", exact=True)).to_have_count(0)

            # Node-level "+ 新增属性" enabled on non-terminal nodes, while branch creation & legacy switches remain hidden
            expect(page.get_by_role("button", name="新增下级分支", exact=True)).to_have_count(0)
            expect(page.get_by_role("button", name="新增属性", exact=True)).to_be_visible()
            expect(page.locator(".pi-switch-label").filter(has_text="新属性发现")).to_have_count(0)
            expect(page.locator(".pi-tree-add-btn")).to_have_count(0)

            # 3. Compact single-line table: zero legacy v3 copy, zero raw extractionHint, zero em-dash
            expect(table.locator("thead")).to_contain_text("归组与解析")
            expect(table.locator("thead")).to_contain_text("视觉策略")
            expect(table.locator("thead")).not_to_contain_text("操作")
            expect(table).not_to_contain_text("—")
            expect(table).not_to_contain_text("40组/批")
            expect(table).not_to_contain_text("标准词分批")
            expect(table).not_to_contain_text("自动沉淀")
            expect(table).not_to_contain_text("词典+M2归组")
            expect(table).not_to_contain_text("4B 歧义补判")
            expect(table).not_to_contain_text("提取商品品牌名称")
            expect(table).not_to_contain_text("brand_name_cn")

            expect(attr_row("category")).to_contain_text("路由分类")
            expect(attr_row("category")).to_contain_text("6 品类")
            expect(attr_row("category")).to_contain_text("不归组")
            expect(attr_row("category")).to_contain_text("2 个源字段")
            expect(attr_row("category")).to_contain_text("路由看图")

            expect(attr_row("brand")).to_contain_text("词典归组")
            expect(attr_row("brand")).to_contain_text("全局")
            expect(attr_row("brand")).to_contain_text("3 个源字段")
            expect(attr_row("brand")).to_contain_text("不看图")

            expect(attr_row("series")).to_contain_text("按品牌")
            expect(attr_row("series")).to_contain_text("2 个源字段")

            expect(attr_row("model_code")).to_contain_text("型号编码")
            expect(attr_row("model_code")).to_contain_text("model")
            assert attr_row("model_code").inner_text().count("型号编码") == 1

            expect(attr_row("color")).to_contain_text("视觉启用")
            expect(attr_row("color")).to_contain_text("4 品类")

            # Search still matches hidden sourceFieldHints
            search_box = page.get_by_label("搜索属性字段", exact=True)
            search_box.fill("brand_name_en")
            expect(table.locator("tbody tr")).to_have_count(1)
            expect(attr_row("brand")).to_be_visible()
            page.get_by_role("button", name="重置", exact=True).click()
            expect(table.locator("tbody tr")).to_have_count(6)

            # Clicking code copy button does not open the detail drawer
            attr_row("brand").locator(".pi-code-copy-btn").click()
            expect(drawer).to_have_count(0)

            # 4. Detail drawer on root `brand` (full hint, scope, source fields, collapsed visual)
            attr_row("brand").click()
            expect(drawer).to_be_visible()
            expect(attr_row("brand")).to_have_class(re.compile(r"\bis-detail-open\b"))
            expect(drawer).to_contain_text("品牌")
            expect(drawer).to_contain_text("根层")
            expect(drawer).to_contain_text("提取商品品牌名称")
            expect(drawer).to_contain_text("词典归组")
            expect(drawer).to_contain_text("全局")
            for field in ("brand_name", "brand_name_cn", "brand_name_en"):
                expect(drawer.get_by_test_id("pi-drawer-source-fields")).to_contain_text(field)
            expect(drawer.get_by_test_id("pi-drawer-visual-section")).to_contain_text("不看图")
            expect(drawer.get_by_test_id("pi-drawer-visual-details")).to_have_count(0)
            expect(drawer).not_to_contain_text("—")

            # Clicking another row switches drawer content seamlessly
            attr_row("series").click()
            expect(drawer).to_contain_text("系列")
            expect(drawer).to_contain_text("按品牌")

            # Close via Escape key
            page.keyboard.press("Escape")
            expect(drawer).to_have_count(0)

            # 5. Branch: 腕表 (strap_material visual enabled, dial_color abstained, water_resistance textOnly)
            page.locator(".pi-tree-select-btn").filter(has_text="腕表").click()
            expect(detail_panel.locator(".pi-node-meta-strip")).to_have_count(0)
            expect(table).not_to_contain_text("—")

            expect(attr_row("strap_material")).to_contain_text("视觉启用")
            expect(attr_row("strap_material")).to_contain_text("表带")
            expect(attr_row("dial_color")).to_contain_text("视觉弃权")
            expect(attr_row("dial_color")).to_contain_text("表盘")
            expect(attr_row("dial_shape")).to_contain_text("视觉弃权")
            expect(attr_row("case_diameter_mm")).to_contain_text("硬参数")
            expect(attr_row("case_diameter_mm")).to_contain_text("多轴 mm")
            expect(attr_row("case_diameter_mm")).to_contain_text("文本专取")
            expect(attr_row("water_resistance")).to_contain_text("硬参数")
            expect(attr_row("water_resistance")).to_contain_text("文本专取")

            # Drawer on strap_material: visual details expanded
            attr_row("strap_material").click()
            expect(drawer).to_be_visible()
            expect(drawer).to_contain_text("表带材质")
            expect(drawer).to_contain_text("腕表")
            vis_details = drawer.get_by_test_id("pi-drawer-visual-details")
            expect(vis_details).to_be_visible()
            expect(vis_details).to_contain_text("判读部位")
            expect(vis_details).to_contain_text("表带")
            expect(vis_details).to_contain_text("对比边界")
            expect(vis_details).to_contain_text("看图规则")
            expect(vis_details).to_contain_text("允许候选")
            expect(vis_details).to_contain_text("金属")
            expect(vis_details).to_contain_text("皮革")
            expect(vis_details).to_contain_text("弃权条件")

            # Drawer on dial_color: visual abstained, downstream block collapsed
            attr_row("dial_color").click()
            expect(drawer).to_contain_text("表盘颜色")
            expect(drawer.get_by_test_id("pi-drawer-visual-section")).to_contain_text("视觉弃权")
            expect(drawer.get_by_test_id("pi-drawer-visual-section")).to_contain_text("表盘 · 已弃权")
            expect(drawer.get_by_test_id("pi-drawer-visual-details")).to_have_count(0)

            # Drawer on water_resistance: textOnly, downstream block collapsed
            attr_row("water_resistance").click()
            expect(drawer).to_contain_text("防水深度")
            expect(drawer).to_contain_text("目标单位")
            expect(drawer.get_by_test_id("pi-drawer-visual-section")).to_contain_text("文本专取")
            expect(drawer.get_by_test_id("pi-drawer-visual-details")).to_have_count(0)

            # Close via close button
            drawer.get_by_role("button", name="关闭属性详情", exact=True).click()
            expect(drawer).to_have_count(0)

            # Visual filter works on 腕表: 视觉弃权 -> 2 rows
            page.get_by_role("combobox", name="按视觉策略筛选", exact=True).click()
            page.locator(".arco-select-option").get_by_text("视觉弃权", exact=True).last.click()
            expect(table.locator("tbody tr")).to_have_count(2)
            page.get_by_role("button", name="重置", exact=True).click()

            # 6. Branch: 箱包 (bag_style + inherited color enabled with 包身 visual detail)
            page.locator(".pi-tree-select-btn").filter(has_text="箱包").click()
            inh_switch = page.locator(".pi-switch-label").filter(has_text="显示上级继承属性").locator(".arco-switch")
            if inh_switch.get_attribute("aria-checked") != "true":
                inh_switch.click()
            expect(attr_row("bag_style")).to_contain_text("视觉启用")
            expect(attr_row("bag_style")).to_contain_text("包身")
            expect(attr_row("hardware_color")).to_contain_text("视觉弃权")
            expect(attr_row("hardware_color")).to_contain_text("五金")
            expect(attr_row("color")).to_contain_text("视觉启用")
            expect(attr_row("color")).to_contain_text("包身")
            expect(attr_row("dimensions_cm")).to_contain_text("文本专取")

            # Click inherited `color` in 箱包 -> drawer shows 包身 visual details
            attr_row("color").click()
            expect(drawer).to_be_visible()
            expect(drawer).to_contain_text("主颜色")
            expect(drawer).to_contain_text("根层 · 继承")
            bag_color_vis = drawer.get_by_test_id("pi-drawer-visual-details")
            expect(bag_color_vis).to_be_visible()
            expect(bag_color_vis).to_contain_text("包身")
            expect(bag_color_vis).to_contain_text("仅包身外层")
            expect(bag_color_vis).to_contain_text("允许候选")
            expect(bag_color_vis).to_contain_text("弃权条件")

            # bag_style has zero sourceFieldHints -> source fields section hidden
            attr_row("bag_style").click()
            expect(drawer).to_contain_text("箱包款式")
            expect(drawer.get_by_test_id("pi-drawer-source-fields")).to_have_count(0)
            page.keyboard.press("Escape")
            expect(drawer).to_have_count(0)

            # 7. Branch: 首饰/饰品 (color abstained, jewelry_style & gemstone enabled, material derived from metal)
            page.locator(".pi-tree-select-btn").filter(has_text="首饰/饰品").click()
            expect(attr_row("color")).to_contain_text("视觉弃权")
            expect(attr_row("jewelry_style")).to_contain_text("视觉启用")
            expect(attr_row("gemstone")).to_contain_text("视觉启用")
            expect(attr_row("material")).to_contain_text("派生字段")
            expect(attr_row("material")).to_contain_text("源自 metal")
            expect(attr_row("metal")).to_contain_text("文本专取")

            # 8. Terminal branch: 非主品类 (no "+ 新增属性" button)
            page.locator(".pi-tree-select-btn").filter(has_text="非主品类").click()
            expect(detail_panel).to_contain_text("终止分支")
            expect(page.get_by_role("button", name="新增属性", exact=True)).to_have_count(0)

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


def test_v42_attribute_crud_guardrails_visual_lossless_and_active_job_confirm(browser, tmp_path):
    with v42_server(tmp_path) as (url, pid, pi_store):
        context = browser.new_context(viewport={"width": 1440, "height": 900}, locale="zh-CN")
        errors: list[str] = []
        context.on("weberror", lambda err: errors.append(str(err.error)))
        page = context.new_page()
        page.set_default_timeout(8000)

        attr_posts: list[dict[str, str]] = []
        attr_puts: list[dict[str, str]] = []
        attr_deletes: list[dict[str, str]] = []
        node_puts: list[dict[str, str]] = []

        def track_request(req):
            if "/api/actuator/desktop/product-intel/" not in req.url:
                return
            if req.method == "POST" and req.url.endswith("/attributes"):
                attr_posts.append(dict(req.headers))
            elif req.method == "PUT" and "/attributes/" in req.url:
                attr_puts.append(dict(req.headers))
            elif req.method == "DELETE" and "/attributes/" in req.url:
                attr_deletes.append(dict(req.headers))
            elif req.method == "PUT" and "/nodes/" in req.url:
                node_puts.append(dict(req.headers))

        page.on("request", track_request)

        try:
            page.goto(url)
            page.locator('[aria-label="属性中心"],[title="属性中心"]').first.click()
            page.get_by_role("tab", name="方案与字段", exact=True).wait_for()

            detail_panel = page.locator(".pi-profile-detail")
            table = detail_panel.locator(".pi-table")
            drawer = page.get_by_test_id("pi-attr-detail-drawer")
            v4_modal = page.get_by_test_id("pi-v4-attr-modal")
            risk_modal = page.get_by_test_id("pi-active-job-confirm-modal")
            delete_modal = page.get_by_test_id("pi-delete-attr-confirm-modal")

            def attr_row(code: str):
                return table.locator("tbody tr").filter(
                    has=page.locator(".pi-code-copy-btn", has_text=re.compile(rf"^{re.escape(code)}$"))
                )

            # 1. Clean 5-column table check (no 操作 col, no per-row edit/delete buttons, no em-dash, no v3 copy)
            expect(table.locator("thead th")).to_have_count(5)
            expect(table.locator("thead")).not_to_contain_text("操作")
            expect(table.locator("tbody .cf-task-row-btn")).to_have_count(0)
            expect(table).not_to_contain_text("—")
            for legacy_txt in ("40组/批", "自动沉淀", "OCR", "最低置信度", "标准词分批"):
                expect(table).not_to_contain_text(legacy_txt)

            # Terminal branch hides "+ 新增属性"
            page.locator(".pi-tree-select-btn").filter(has_text="非主品类").click()
            expect(page.get_by_role("button", name="新增属性", exact=True)).to_have_count(0)

            # 2. Safety guardrails: root `category` (route attr)
            page.locator(".pi-tree-select-btn").filter(has_text="根层").click()
            attr_row("category").click()
            expect(drawer).to_be_visible()
            drawer_actions = drawer.get_by_test_id("pi-drawer-actions")
            expect(drawer_actions.get_by_role("button", name="编辑", exact=True)).to_be_visible()
            expect(drawer_actions.get_by_role("button", name="停用", exact=True)).to_have_count(0)
            expect(drawer_actions.get_by_role("button", name="删除", exact=True)).to_have_count(0)
            drawer_actions.get_by_role("button", name="编辑", exact=True).click()
            expect(v4_modal).to_be_visible()
            expect(v4_modal).to_contain_text("路由分类")
            assert "—" not in v4_modal.inner_text()
            expect(v4_modal.locator("#pi-v4-code")).to_be_disabled()
            enabled_switch = v4_modal.locator(".pi-switch-label").filter(has_text="启用").locator(".arco-switch")
            expect(enabled_switch).to_be_disabled()
            expect(enabled_switch).to_have_attribute("aria-checked", "true")
            page.locator(".arco-modal-footer").get_by_role("button", name="取消", exact=True).click()
            expect(v4_modal).to_have_count(0)

            # Safety guardrails: root `brand` blocked by `series` scope reference
            attr_row("brand").click()
            expect(drawer).to_contain_text("品牌")
            posts_before = len(attr_posts)
            puts_before = len(attr_puts)
            deletes_before = len(attr_deletes)
            drawer_actions.get_by_role("button", name="停用", exact=True).click()
            expect(page.locator(".run-feedback")).to_contain_text("series")
            expect(page.locator(".run-feedback")).to_contain_text("作用域")
            drawer_actions.get_by_role("button", name="删除", exact=True).click()
            expect(page.locator(".run-feedback")).to_contain_text("series")
            assert len(attr_puts) == puts_before and len(attr_deletes) == deletes_before

            # Safety guardrails: 首饰/饰品 `metal` blocked by `material` deriveFromAttr reference
            page.locator(".pi-tree-select-btn").filter(has_text="首饰/饰品").click()
            attr_row("metal").click()
            expect(drawer).to_contain_text("贵金属材质")
            drawer_actions.get_by_role("button", name="停用", exact=True).click()
            expect(page.locator(".run-feedback")).to_contain_text("material")
            expect(page.locator(".run-feedback")).to_contain_text("派生")
            drawer_actions.get_by_role("button", name="删除", exact=True).click()
            expect(page.locator(".run-feedback")).to_contain_text("material")
            assert len(attr_puts) == puts_before and len(attr_deletes) == deletes_before
            page.keyboard.press("Escape")
            expect(drawer).to_have_count(0)

            # 3. Active running job strong confirmation + create new hard-param attribute `lug_width_mm`
            with closing(pi_store._connect()) as conn, conn:
                conn.execute(
                    """
                    INSERT INTO pi_jobs (
                        id, profile_id, dataset_name, rule_id, binding_id, trigger_source,
                        v4_kind, status, total, processed, succeeded, failed, cache_hit_count,
                        image_triggered_count, dict_hit_count, llm_group_calls,
                        new_groups_created, discoveries_found, resume_cursor_json, job_params_json,
                        error_message, created_at
                    ) VALUES (?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, 0, 0, NULL, ?, NULL, ?)
                    """,
                    (
                        "pijob_v4_running_test",
                        pid,
                        "xbiao_watch_products",
                        "v4_backfill",
                        "backfill",
                        "running",
                        500,
                        120,
                        120,
                        0,
                        json.dumps({"kind": "backfill"}),
                        "2026-12-17T03:00:00Z",
                    ),
                )

            page.locator(".pi-tree-select-btn").filter(has_text="腕表").click()
            page.get_by_role("button", name="新增属性", exact=True).click()
            expect(v4_modal).to_be_visible()
            expect(v4_modal).not_to_contain_text("—")
            for legacy_txt in ("40组/批", "标准词分批", "自动沉淀", "OCR", "最低置信度", "新组默认状态"):
                expect(v4_modal).not_to_contain_text(legacy_txt)
            # Non-visual new attr locks imagePolicy to 不看图
            expect(v4_modal.get_by_test_id("pi-v4-visual-section")).to_contain_text("不看图")
            expect(v4_modal.get_by_test_id("pi-v4-visual-slot-fields")).to_have_count(0)

            # Switch to 硬参数 -> 归组作用域 hides
            v4_modal.get_by_role("radio", name="硬参数", exact=True).click()
            expect(v4_modal.get_by_test_id("pi-v4-scope-field")).to_have_count(0)

            # Fill lug_width_mm
            v4_modal.locator("#pi-v4-code").fill("lug_width_mm")
            v4_modal.locator("#pi-v4-label").fill("表耳宽度")
            v4_modal.locator("#pi-v4-hint").fill("提取腕表表耳内宽，统一换算为毫米")
            v4_modal.locator("#pi-v4-target-unit").fill("mm")
            v4_modal.locator("#pi-v4-min-val").fill("8")
            v4_modal.locator("#pi-v4-max-val").fill("30")
            v4_modal.get_by_role("button", name="添加换算", exact=True).click()
            v4_modal.get_by_label("换算单位 1", exact=True).fill("mm")
            v4_modal.get_by_label("换算系数 1", exact=True).fill("1")
            v4_modal.get_by_role("button", name="添加换算", exact=True).click()
            v4_modal.get_by_label("换算单位 2", exact=True).fill("cm")
            v4_modal.get_by_label("换算系数 2", exact=True).fill("10")

            # Source field hint via chip input
            src_input = v4_modal.locator("#pi-v4-source-hints")
            src_input.fill("raw_specs")
            src_input.press("Enter")

            # Enable 文本专取
            v4_modal.get_by_test_id("pi-v4-visual-section").locator(".arco-switch").click()

            # Expand Layer 2 Advanced Rules and verify visual-limit guard before setting valid JSON
            adv = v4_modal.get_by_test_id("pi-v4-advanced-rules")
            adv.locator("summary").click()
            adv.get_by_label("嵌套键别名", exact=True).fill("表耳宽")
            adv.get_by_label("嵌套键别名", exact=True).press("Enter")
            adv.locator("#pi-v4-extra-json").fill('{"minContrast": 10}')
            page.locator(".pi-v4-attr-modal .arco-modal-footer").get_by_role("button", name="保存属性", exact=True).click()
            expect(v4_modal).to_contain_text("禁止的视觉阈值键")
            assert len(attr_posts) == posts_before

            # Fix JSON to valid parseConfig key
            adv.locator("#pi-v4-extra-json").fill('{"maxDecimals": 1}')

            # Click save -> must trigger active-job strong confirmation WITHOUT sending POST yet
            page.locator(".pi-v4-attr-modal .arco-modal-footer").get_by_role("button", name="保存属性", exact=True).click()
            expect(risk_modal).to_be_visible()
            expect(risk_modal).to_contain_text("xbiao_watch_products")
            expect(risk_modal).to_contain_text("提交此变更会升级方案版本，并中断当前正在运行或排队的批跑任务")
            expect(risk_modal).not_to_contain_text("—")
            assert len(attr_posts) == posts_before

            # Click Cancel on risk modal -> no POST sent, form still open with data intact
            page.locator(".pi-active-job-confirm-dialog .arco-modal-footer").get_by_role("button", name="取消", exact=True).click()
            expect(risk_modal).to_have_count(0)
            expect(v4_modal).to_be_visible()
            expect(v4_modal.locator("#pi-v4-code")).to_have_value("lug_width_mm")
            assert len(attr_posts) == posts_before

            # Click save again -> confirm interrupt -> POST /attributes sent with CSRF
            page.locator(".pi-v4-attr-modal .arco-modal-footer").get_by_role("button", name="保存属性", exact=True).click()
            expect(risk_modal).to_be_visible()
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/attributes") and r.ok
            ):
                page.locator(".pi-active-job-confirm-dialog .arco-modal-footer").get_by_role(
                    "button", name="确认变更并中断", exact=True
                ).click()
            expect(risk_modal).to_have_count(0)
            expect(v4_modal).to_have_count(0)
            assert len(attr_posts) == posts_before + 1
            assert attr_posts[-1].get("x-product-hub-csrf")
            expect(attr_row("lug_width_mm")).to_be_visible()
            expect(attr_row("lug_width_mm")).to_contain_text("硬参数")
            expect(attr_row("lug_width_mm")).to_contain_text("单位 mm")
            expect(attr_row("lug_width_mm")).to_contain_text("文本专取")

            # Real backend compile verification!
            compiled = load_v4_profile_from_store(pi_store, pid)
            lug_attr = compiled.branches_by_category["腕表"].effective_attrs_by_code.get("lug_width_mm")
            assert lug_attr is not None
            assert lug_attr["parseConfig"]["targetUnit"] == "mm"
            assert lug_attr["parseConfig"]["unitConversions"] == {"mm": 1, "cm": 10}
            assert lug_attr["parseConfig"]["minValue"] == 8
            assert lug_attr["parseConfig"]["maxValue"] == 30
            assert lug_attr["parseConfig"]["textOnly"] is True
            assert lug_attr["parseConfig"]["maxDecimals"] == 1

            # Mark the running job completed so remaining edits test normal (non-interrupted) flow
            with closing(pi_store._connect()) as conn, conn:
                conn.execute("UPDATE pi_jobs SET status = 'completed' WHERE id = 'pijob_v4_running_test'")

            # 4. Lossless edit of visual slot `strap_material` on 腕表
            attr_row("strap_material").click()
            expect(drawer).to_be_visible()
            drawer_actions.get_by_role("button", name="编辑", exact=True).click()
            expect(v4_modal).to_be_visible()
            expect(v4_modal.get_by_test_id("pi-v4-visual-slot-fields")).to_be_visible()
            expect(v4_modal.get_by_test_id("pi-v4-visual-section")).to_contain_text("部位 表带")
            cb_box = v4_modal.locator("#pi-v4-contrast-boundary")
            orig_cb = cb_box.input_value()
            cb_box.fill(orig_cb + "（复核边界）")
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/attributes") and r.ok
            ):
                page.locator(".pi-v4-attr-modal .arco-modal-footer").get_by_role(
                    "button", name="保存属性", exact=True
                ).click()
            expect(v4_modal).to_have_count(0)
            compiled = load_v4_profile_from_store(pi_store, pid)
            watch_slots = {s.code: s for s in compiled.visual_contract.branches["腕表"]}
            assert "strap_material" in watch_slots
            assert watch_slots["strap_material"].contrast_boundary.endswith("（复核边界）")
            page.keyboard.press("Escape")

            # Lossless edit of root `color` with `byCategory` visual config
            page.locator(".pi-tree-select-btn").filter(has_text="根层").click()
            attr_row("color").click()
            expect(drawer).to_be_visible()
            drawer_actions.get_by_role("button", name="编辑", exact=True).click()
            expect(v4_modal).to_be_visible()
            expect(v4_modal.get_by_test_id("pi-v4-visual-bycat-fields")).to_be_visible()
            v4_modal.get_by_role("tab", name="配饰", exact=True).click()
            vp_box = v4_modal.locator("#pi-v4-bycat-prompt")
            orig_vp = vp_box.input_value()
            vp_box.fill(orig_vp + "（复核规则）")
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/attributes") and r.ok
            ):
                page.locator(".pi-v4-attr-modal .arco-modal-footer").get_by_role(
                    "button", name="保存属性", exact=True
                ).click()
            expect(v4_modal).to_have_count(0)
            compiled = load_v4_profile_from_store(pi_store, pid)
            for cat in ("箱包", "服装", "鞋靴", "配饰"):
                cat_slot_codes = {s.code for s in compiled.visual_contract.branches[cat]}
                assert "color" in cat_slot_codes, f"color visual slot lost in {cat}"
            acc_color_slot = next(s for s in compiled.visual_contract.branches["配饰"] if s.code == "color")
            assert acc_color_slot.visual_prompt.endswith("（复核规则）")
            page.keyboard.press("Escape")

            # 5. Inherited attribute mask/restore, branch override + delete override fallback, jump to root
            page.locator(".pi-tree-select-btn").filter(has_text="箱包").click()
            inh_switch = page.locator(".pi-switch-label").filter(has_text="显示上级继承属性").locator(".arco-switch")
            if inh_switch.get_attribute("aria-checked") != "true":
                inh_switch.click()

            # Mask & restore inherited `material`
            attr_row("material").click()
            expect(drawer).to_be_visible()
            with page.expect_response(
                lambda r: r.request.method == "PUT" and "/nodes/" in r.url and r.ok
            ):
                drawer_actions.get_by_role("button", name="屏蔽", exact=True).click()
            expect(drawer).to_contain_text("已屏蔽")
            compiled = load_v4_profile_from_store(pi_store, pid)
            assert "material" not in compiled.branches_by_category["箱包"].effective_attrs_by_code

            with page.expect_response(
                lambda r: r.request.method == "PUT" and "/nodes/" in r.url and r.ok
            ):
                drawer_actions.get_by_role("button", name="恢复继承", exact=True).click()
            compiled = load_v4_profile_from_store(pi_store, pid)
            assert "material" in compiled.branches_by_category["箱包"].effective_attrs_by_code

            # Override inherited `color` (byCategory -> single slot extraction for 箱包) then delete override
            attr_row("color").click()
            expect(drawer).to_contain_text("根层 · 继承")
            drawer_actions.get_by_role("button", name="本层覆写", exact=True).click()
            expect(v4_modal).to_be_visible()
            expect(v4_modal.locator("#pi-v4-code")).to_be_disabled()
            expect(v4_modal.get_by_test_id("pi-v4-visual-slot-fields")).to_be_visible()
            expect(v4_modal.get_by_test_id("pi-v4-visual-section")).to_contain_text("部位 包身")
            hint_box = v4_modal.locator("#pi-v4-hint")
            hint_box.fill(hint_box.input_value() + "（箱包覆写）")
            with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/attributes") and r.ok
            ):
                page.locator(".pi-v4-attr-modal .arco-modal-footer").get_by_role(
                    "button", name="保存属性", exact=True
                ).click()
            expect(v4_modal).to_have_count(0)
            expect(drawer).to_contain_text("覆写上级")
            expect(drawer_actions.get_by_role("button", name="删除覆写", exact=True)).to_be_visible()
            compiled = load_v4_profile_from_store(pi_store, pid)
            bag_slots = {s.code for s in compiled.visual_contract.branches["箱包"]}
            assert "color" in bag_slots

            # Delete override -> falls back to inherited root `color`
            drawer_actions.get_by_role("button", name="删除覆写", exact=True).click()
            expect(delete_modal).to_be_visible()
            with page.expect_response(
                lambda r: r.request.method == "DELETE" and "/attributes/" in r.url and r.ok
            ):
                page.locator(".workflow-delete-dialog .arco-modal-footer").get_by_role(
                    "button", name="确认删除", exact=True
                ).click()
            expect(delete_modal).to_have_count(0)
            expect(drawer).to_have_count(0)
            compiled = load_v4_profile_from_store(pi_store, pid)
            assert "color" in {s.code for s in compiled.visual_contract.branches["箱包"]}

            # Jump to root from inherited `brand`
            attr_row("brand").click()
            drawer_actions.get_by_role("button", name="跳至根层", exact=True).click()
            expect(detail_panel.locator(".pi-breadcrumb")).to_contain_text("根层")
            expect(drawer).to_contain_text("品牌")
            expect(drawer).not_to_contain_text("根层 · 继承")
            page.keyboard.press("Escape")

            # 6. Enable/Disable -> Re-enable -> Delete lifecycle on `lug_width_mm` in 腕表
            page.locator(".pi-tree-select-btn").filter(has_text="腕表").click()
            attr_row("lug_width_mm").click()
            expect(drawer).to_be_visible()

            # Disable
            with page.expect_response(
                lambda r: r.request.method == "PUT" and "/attributes/" in r.url and r.ok
            ):
                drawer_actions.get_by_role("button", name="停用", exact=True).click()
            expect(drawer).to_contain_text("停用")
            compiled = load_v4_profile_from_store(pi_store, pid)
            assert "lug_width_mm" not in compiled.branches_by_category["腕表"].effective_attrs_by_code

            # Re-enable
            with page.expect_response(
                lambda r: r.request.method == "PUT" and "/attributes/" in r.url and r.ok
            ):
                drawer_actions.get_by_role("button", name="启用", exact=True).click()
            expect(drawer).to_contain_text("启用")
            compiled = load_v4_profile_from_store(pi_store, pid)
            assert "lug_width_mm" in compiled.branches_by_category["腕表"].effective_attrs_by_code

            # Delete with lightweight confirmation
            drawer_actions.get_by_role("button", name="删除", exact=True).click()
            expect(delete_modal).to_be_visible()
            with page.expect_response(
                lambda r: r.request.method == "DELETE" and "/attributes/" in r.url and r.ok
            ):
                page.locator(".workflow-delete-dialog .arco-modal-footer").get_by_role(
                    "button", name="确认删除", exact=True
                ).click()
            expect(delete_modal).to_have_count(0)
            expect(drawer).to_have_count(0)
            expect(attr_row("lug_width_mm")).to_have_count(0)
            compiled = load_v4_profile_from_store(pi_store, pid)
            assert "lug_width_mm" not in compiled.branches_by_category["腕表"].effective_attrs_by_code

            # Every write carried CSRF
            assert len(node_puts) >= 2 and all(h.get("x-product-hub-csrf") for h in node_puts)
            assert len(attr_puts) >= 2 and all(h.get("x-product-hub-csrf") for h in attr_puts)
            assert len(attr_deletes) >= 2 and all(h.get("x-product-hub-csrf") for h in attr_deletes)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert not errors, errors
        finally:
            context.close()
