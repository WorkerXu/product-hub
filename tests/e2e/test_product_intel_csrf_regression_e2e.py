"""All 28 legacy attribute writes and both settings writes, from the actual controls."""
from contextlib import contextmanager
import hashlib
import re
from urllib.parse import urlsplit

from playwright.sync_api import expect
import pytest

from review_ui import API, ReviewUI, WIDE
from backend.review_auth import ReviewAuth


DESKTOP_API = "/api/actuator/desktop"


@contextmanager
def write(ui, method, path, *, base=API):
    pattern = re.compile(base + path.replace("{}", "[^/]+"))
    with ui.page.expect_response(lambda r: r.request.method == method and
                                 pattern.fullmatch(urlsplit(r.url).path) is not None) as result:
        yield result
    response = result.value
    assert response.ok, (path, response.status, response.text()[:500])
    headers = response.request.all_headers()
    assert "ph_csrf_token=" + headers["x-product-hub-csrf"] in headers["cookie"]
    assert headers["x-requested-with"] == "fetch"


def test_profiles_attributes_nodes_and_renewal(ui):
    p = ui.page
    ui.tab("方案与字段").click()
    ui.btn("新建方案").click()
    title = p.get_by_placeholder("例如：跨境消费电子属性方案")
    title.fill("试验方案")
    p.context.clear_cookies(name="ph_csrf_token")
    with p.expect_response("**/desktop/csrf-token"), write(ui, "POST", "/profiles") as added:
        ui.btn("保存").click()
    profile = "/profiles/" + added.value.json()["id"]
    ui.btn("编辑方案 试验方案").click()
    title.fill("编辑后的方案")
    with write(ui, "PUT", profile):
        ui.btn("保存").click()
    ui.btn("删除方案 编辑后的方案").wait_for()
    with write(ui, "PUT", profile) as toggle:
        p.locator(".pi-switch-label").filter(has_text="新属性发现").locator(".arco-switch").click()
    assert "discoverUndiscovered" in toggle.value.request.post_data_json
    with write(ui, "DELETE", profile):
        ui.btn("删除方案 编辑后的方案").click()
    expect(ui.btn("删除方案 编辑后的方案")).to_have_count(0)
    ui.btn("新建方案").click()
    with write(ui, "POST", "/profiles/example-template") as example:
        ui.btn("载入示例").click()
    data = example.value.json()
    ui.btn("编辑方案 " + data["name"]).wait_for()
    profile = "/profiles/" + data["id"]
    ui.btn("新增属性").click()
    p.get_by_placeholder("例如：category / brand / case_diameter_mm").fill("stitch")
    label = p.get_by_placeholder("例如：品牌", exact=True)
    label.fill("缝线")
    with write(ui, "POST", profile + "/attributes") as new_attr:
        ui.btn("保存属性").click()
    ui.btn("编辑属性 缝线").click()
    label.fill("缝线颜色")
    with write(ui, "POST", profile + "/attributes") as edited:
        ui.btn("保存属性").click()
    assert edited.value.json()["attribute"]["id"] == new_attr.value.json()["attribute"]["id"]
    with write(ui, "DELETE", profile + "/attributes/{}"):
        ui.btn("删除属性 缝线颜色").click()
    ui.btn("新增下级分支").click()
    p.get_by_text("当场新建标准词", exact=True).click()
    p.get_by_placeholder("新标准词，例如：箱包 / 爱马仕").fill("织物")
    node_name = p.get_by_placeholder("默认使用标准词名称")
    node_name.fill("织物分支")
    with write(ui, "POST", profile + "/nodes") as node:
        ui.btn("创建分支").click()
    node_path = profile + "/nodes/" + node.value.json()["node"]["id"]
    ui.btn("编辑分支 织物分支").click()
    node_name.fill("测试分支")
    with write(ui, "PUT", node_path):
        ui.btn("保存修改").click()
    if not ui.btn("屏蔽").first.is_visible():
        p.locator(".pi-switch-label").filter(has_text="显示上级继承属性").locator(".arco-switch").click()
    with write(ui, "PUT", node_path) as inherited:
        ui.btn("屏蔽").first.click()
    assert inherited.value.request.post_data_json["disabledAttrCodes"]
    ui.btn("删除分支 测试分支").click()
    with write(ui, "DELETE", node_path):
        ui.btn("确认删除").click()


def test_group_alias_merge_and_delete(ui):
    p = ui.page
    ui.tab("属性组与别名").click()
    with write(ui, "POST", "/groups/{}/approve"):
        ui.btn("转正").click()
    for name in ("莓红", "石青", "明黄", "岩灰", "湖蓝"):
        ui.btn("新建属性组").click()
        p.get_by_placeholder("例如：深海蓝").fill(name)
        with write(ui, "POST", "/groups"):
            ui.btn("创建").click()
        ui.btn("编辑属性组 " + name).wait_for()
    ui.btn("编辑属性组 莓红").click()
    p.locator("#pi-edit-group-name").fill("梅红")
    with write(ui, "PUT", "/groups/{}"):
        ui.btn("保存修改").click()
    for alias in ("浅梅红", "红梅色"):
        ui.btn("为 梅红 添加别名").click()
        p.get_by_label("为 梅红 新增别名").fill(alias)
        with write(ui, "POST", "/groups/{}/aliases"):
            ui.btn("确认添加别名到 梅红").click()
    with write(ui, "DELETE", "/aliases/{}"):
        ui.btn("删除别名 浅梅红").click()
    ui.btn("将 红梅色 设为标准词").click()
    with write(ui, "POST", "/groups/{}/promote-alias/{}"):
        ui.btn("确认设为标准词").click()
    ui.btn("删除属性组 红梅色").click()
    with write(ui, "DELETE", "/groups/{}"):
        ui.btn("确认删除").click()
    for name in ("石青", "明黄"):
        p.get_by_label("选择属性组 " + name).check()
    ui.btn("合并重定向 (2)").click()
    with write(ui, "POST", "/groups/merge"):
        ui.btn("确认合并").click()
    for name in ("岩灰", "湖蓝"):
        p.get_by_label("选择属性组 " + name).check()
    ui.btn("批量删除 (2)").click()
    with write(ui, "POST", "/groups/batch-delete"):
        ui.btn("确认删除").click()


def test_discovery_adopt_and_ignore(ui):
    ui.page.get_by_role("tab", name="新属性发现").click()
    with write(ui, "POST", "/discoveries/{}/ignore"):
        ui.btn("忽略").first.click()
    expect(ui.btn("采纳并配置")).to_have_count(1)
    ui.btn("采纳并配置").click()
    with write(ui, "POST", "/discoveries/{}/adopt"):
        ui.btn("保存属性").click()
    expect(ui.btn("采纳并配置")).to_have_count(0)


def test_single_batch_bindings_and_settings(ui):
    p = ui.page
    ui.tab("试跑与批跑").click()
    p.get_by_placeholder("粘贴商品标题、规格或详情文本").fill("星辉手提包")
    with write(ui, "POST", "/run-single") as single:
        ui.btn("开始试跑").click()
    result = single.value.json()
    assert result["profileId"] == ui.pid and "attributes" in result
    ui.option("数据集名称", "fixture_bags").click()
    with write(ui, "POST", "/bindings"):
        ui.btn("绑定当前方案").click()
    ui.btn("编辑绑定 fixture_bags").click()
    with write(ui, "PUT", "/bindings/{}"):
        ui.btn("保存绑定修改").click()
    with write(ui, "PUT", "/bindings/{}"):
        p.get_by_label("入库自动触发 fixture_bags").click()
    with write(ui, "POST", "/jobs/run-dataset") as batch:
        p.get_by_role("row").filter(has_text="fixture_bags").get_by_role("button", name="批跑").click()
    job = batch.value.json()["job"]
    for _ in range(100):
        status = ui.sql("SELECT status,succeeded FROM pi_jobs WHERE id=?", job["id"])
        if status[0] in ("completed", "failed"):
            break
        p.wait_for_timeout(100)
    assert status == ("completed", 1)
    with write(ui, "DELETE", "/bindings/{}"):
        ui.btn("解除绑定 fixture_bags").click()
    ui.btn("前往设置配置模型").click()
    section = p.locator('section[aria-labelledby="settings-wemm-default"]')
    section.locator("input").nth(1).fill("fiction-updated")
    p.context.clear_cookies(name="ph_csrf_token")
    with p.expect_response("**/desktop/csrf-token"), write(ui, "PUT", "/settings"):
        ui.btn("保存配置").click()
    expect(p.get_by_text("模型配置已保存", exact=True)).to_be_visible()
    with write(ui, "POST", "/settings/test"):
        ui.btn("连通性测试").click()
    expect(p.get_by_text("模型连接正常", exact=False).first).to_be_visible()


def test_empty_cookie_single_renewal_across_tabs(ui):
    p = ui.page
    context = p.context
    other = ReviewUI(context.new_page(), ui.url, ui.work)
    other.open()
    ui.select("月桂别名")
    other.select("北辰写法1")
    held = []
    writes = []
    context.route("**/csrf-token", lambda route: held.append(route))
    context.on("response", lambda r: writes.append(r) if r.url.endswith("/review/decisions") else None)
    context.clear_cookies(name="ph_csrf_token")
    ui.btn("批准").click()
    other.btn("批准").click()
    # The second tab has to wait for the first tab's real GET.
    for _ in range(100):
        if held:
            break
        p.wait_for_timeout(20)
    assert len(held) == 1 and not writes
    held[0].continue_()
    expect(ui.tid("batch")).to_have_count(0)
    expect(other.tid("batch")).to_have_count(0)
    assert len(held) == 1 and len(writes) == 2
    assert all(r.status == 200 and not r.json()["idempotentReplay"] for r in writes)
    assert {r.json()["candidateIds"][0] for r in writes} == {"c0", "c1"}


@pytest.mark.parametrize("site", ["proxy"], indirect=True)
@pytest.mark.parametrize("expired", [True, False], ids=["expired", "switch-user"])
def test_authenticated_identity_switch_and_concurrent_tabs(ui, browser, expired):
    p = ui.page
    context = p.context
    other = ReviewUI(context.new_page(), ui.url, ui.work)
    other.open()
    expect(ui.tid("view").locator(".review-release")).to_contain_text("alice")
    expect(ui.tid("view").get_by_label("审核人")).to_have_count(0)
    # A previously signed token belongs to another real nginx user.
    bob = browser.new_context(viewport=WIDE, locale="zh-CN",
                              http_credentials={"username": "bob", "password": "fiction"})
    try:
        second = ReviewUI(bob.new_page(), ui.url, ui.work)
        second.open()
        expect(second.tid("view").locator(".review-release")).to_contain_text("bob")
        expect(second.btn("预览并发布")).to_be_disabled()
        stale = next(c for c in bob.cookies() if c["name"] == "ph_csrf_token")
    finally:
        bob.close()
    if expired:
        auth = ReviewAuth(ui.work / "store", mode="local_unauthenticated", host="127.0.0.1")
        stale["value"] = auth.issue(hashlib.sha256(b"proxy:alice").hexdigest()[:32], now=0)
    ui.select("月桂别名")
    other.select("北辰写法1")
    renewals = []
    context.on("response", lambda r: renewals.append(r) if r.url.endswith("/csrf-token") else None)
    # Hold delivery to React, not the network. Both initial 403s come from the real proxy chain.
    for view in (ui, other):
        view.page.evaluate("""() => {
            const fetch = window.fetch;
            window.fetch = async (...args) => {
                const response = await fetch(...args);
                if (response.url.endsWith('/decisions') && response.status === 403)
                    await new Promise(resolve => { window.deliver = resolve });
                return response;
            };
        }""")
    context.add_cookies([stale])
    denied = []
    for view in (ui, other):
        with view.page.expect_response("**/review/decisions") as result:
            view.btn("批准").click()
        response = result.value
        code = "csrf_token_invalid" if expired else "csrf_subject_mismatch"
        assert response.status == 403 and response.json()["detail"]["code"] == code
        view.page.wait_for_function("typeof window.deliver === 'function'")
        denied.append((view, response.request.post_data_json))
    for view, body in reversed(denied):
        with view.write("/review/decisions") as ok:
            view.page.evaluate("window.deliver()")
        assert ok.value.request.post_data_json == body
    assert len(renewals) == 1
    assert ui.sql("""SELECT count(*) FROM pi_v4_review_candidate WHERE id IN ('c0','c1')
                     AND row_version=2 AND decision_operator='alice'""") == (2,)
    expect(ui.tid("batch")).to_have_count(0)
    expect(other.tid("batch")).to_have_count(0)


@pytest.mark.parametrize("code,attempts,message", [
    ("csrf_token_invalid", 2, "会话令牌失效"),
    ("forbidden_review_permission", 1, "当前账号没有审核权限"),
])
def test_renewal_retry_failure_is_visible(ui, code, attempts, message):
    p = ui.page
    writes = []
    ui.select("月桂别名")

    def reject(route):
        writes.append(route.request.post_data_json)
        route.fulfill(status=403, json={"detail": {"code": code}})

    p.route("**/review/decisions", reject)
    renewals = []
    p.on("response", lambda r: renewals.append(r) if r.url.endswith("/csrf-token") else None)
    ui.btn("批准").click()
    expect(ui.tid("conflict")).to_contain_text(message)
    assert len(renewals) == attempts - 1
    assert len(writes) == attempts and writes[0] == writes[-1]
    expect(p.get_by_text("已处理 1 条候选")).to_have_count(0)
    assert ui.sql("SELECT row_version FROM pi_v4_review_candidate WHERE id='c0'") == (1,)


def test_non_product_intel_modules_csrf_and_renewal(ui):
    """Real Chromium E2E across non-attribute-center modules: Code Flow CRUD, Proxy CRUD, Storage test & cookie renewal."""
    p = ui.page

    # 1. Code Flow create (with empty CSRF cookie auto-renewal), edit/save, and delete
    p.locator('[aria-label="流程管理"]').first.click()
    create_btn = ui.btn("新建代码流")
    create_btn.wait_for()
    p.wait_for_load_state("networkidle")
    p.context.clear_cookies(name="ph_csrf_token")
    with p.expect_response("**/desktop/csrf-token"), write(ui, "POST", "/rules", base=DESKTOP_API) as created:
        create_btn.click()
    rule_id = created.value.json()["id"]

    name_input = p.get_by_label("代码流名称", exact=True)
    name_input.wait_for()
    name_input.fill("E2E CSRF 验收流")
    with write(ui, "PUT", f"/rules/{rule_id}", base=DESKTOP_API):
        ui.btn("保存").click()
    expect(p.get_by_text("已保存「E2E CSRF 验收流」", exact=False)).to_be_visible()

    ui.btn("返回").click()
    p.get_by_role("button", name="删除流程 E2E CSRF 验收流", exact=True).click()
    confirm_rule_delete = p.locator(".workflow-delete-confirm")
    confirm_rule_delete.wait_for()
    with write(ui, "DELETE", f"/rules/{rule_id}", base=DESKTOP_API):
        confirm_rule_delete.click()
    expect(p.get_by_role("button", name="删除流程 E2E CSRF 验收流", exact=True)).to_have_count(0)

    # 2. Proxy create (with empty CSRF cookie auto-renewal) and delete
    p.locator('[aria-label="代理网络"]').first.click()
    ui.btn("新建代理").click()
    p.locator("#proxy-name-input").fill("E2E 测试代理")
    p.locator("#proxy-host-input").fill("127.0.0.1")
    p.locator("#proxy-port-input").fill("18080")
    save_proxy_btn = p.locator(".desktop-proxy-modal-footer").get_by_role("button", name="保存", exact=True)
    save_proxy_btn.wait_for()
    p.wait_for_timeout(600)
    p.context.clear_cookies(name="ph_csrf_token")
    with p.expect_response("**/desktop/csrf-token"), write(ui, "POST", "/proxies", base=DESKTOP_API) as px:
        save_proxy_btn.click()
    proxy_id = px.value.json()["proxy"]["id"]
    expect(p.get_by_role("button", name="删除代理 E2E 测试代理", exact=True)).to_be_visible()

    p.get_by_role("button", name="删除代理 E2E 测试代理", exact=True).click()
    confirm_proxy_delete = p.locator(".arco-modal").get_by_role("button", name="确认删除", exact=True)
    confirm_proxy_delete.wait_for()
    with write(ui, "DELETE", f"/proxies/{proxy_id}", base=DESKTOP_API):
        confirm_proxy_delete.click()
    expect(p.get_by_role("button", name="删除代理 E2E 测试代理", exact=True)).to_have_count(0)

    # 3. Settings -> Storage test connection write endpoint with cookie renewal
    p.locator('[aria-label="设置"]').first.click()
    p.get_by_role("tab", name="数据存储", exact=True).click()
    test_storage_btn = p.get_by_role("button", name="测试连接", exact=True)
    test_storage_btn.wait_for()
    p.wait_for_timeout(600)
    p.context.clear_cookies(name="ph_csrf_token")
    with p.expect_response("**/desktop/csrf-token"), write(ui, "POST", "/storage/test", base=DESKTOP_API):
        test_storage_btn.click()

