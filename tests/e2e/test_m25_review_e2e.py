"""Review, publication and recovery through the production Web bundle and SQLite."""
import hashlib
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from product_intel.store import ProductIntelStore
from product_intel.v4_review_decisions import ReviewForbiddenError, submit_review_decisions
from review_ui import WIDE

SECTIONS = {
    "agree_approve": 504, "agree_reject": 1, "disagree": 1,
    "cross_brand_or_multi": 2, "screened_out": 1, "abstain": 1,
}


def theme(ui, name):
    body = ui.page.locator("body")
    if body.get_attribute("data-theme") != name:
        ui.page.locator(".theme-switch").click()
    expect(body).to_have_attribute("data-theme", name)


def test_queue_filters_and_order(ui):
    p = ui.page
    expect(ui.tid("view")).to_contain_text("本机未认证")
    assert ui.rows.first.locator(".review-row > *").all_inner_texts() == [
        "月桂别名", "星辉", "系列", "600 件", "9B · 星耀\n4B · 星耀", "星耀", "待审"]
    for section, count in SECTIONS.items():
        tab = ui.tid("section-" + section)
        expect(tab.locator("span")).to_have_text(str(count))
        tab.click()
        ui.ready()
        expected = ui.sql("""SELECT group_concat(id) FROM (SELECT id FROM pi_v4_review_candidate
            WHERE queue_section=? AND review_status='pending' ORDER BY distinct_item_count DESC LIMIT 50)""",
            section)[0].split(",")
        assert ui.rows.evaluate_all("rows => rows.map(r => r.dataset.candidateId)") == expected
    ui.tid("section-all").click()
    ui.ready()
    ui.choose("属性", "系列")
    ui.choose("品牌", "星辉")
    ui.btn("更多筛选").click()
    ui.choose("票型", "分歧")
    p.get_by_label("最少商品数").fill("597")
    ui.ready()
    p.get_by_label("最多商品数").fill("598")
    ui.ready()
    expect(ui.rows).to_have_count(2)
    expect(ui.rows.first).to_have_attribute("data-candidate-id", "c2")
    ui.btn("降序").click()
    ui.ready()
    expect(ui.rows.first).to_have_attribute("data-candidate-id", "c3")
    ui.btn("重置").click()
    ui.ready()
    for label, key in [("属性", "attr_code"), ("品牌", "brand_scope"), ("票型", "vote_status"), ("商品数", "distinct_item_count")]:
        ui.choose("排序", label)
        for order, button in [("DESC", "降序"), ("ASC", "升序")]:
            ids = ui.sql(f"""SELECT group_concat(id) FROM (SELECT id FROM pi_v4_review_candidate
                WHERE review_status='pending' ORDER BY {key} {order},id LIMIT 50)""")[0].split(",")
            assert ui.rows.evaluate_all("rows => rows.map(r => r.dataset.candidateId)") == ids
            ui.btn(button).click()
            ui.ready()


def test_queue_themes_and_spot_check(ui):
    p = ui.page
    ui.choose("审核状态", "全部状态")
    ui.select("北辰写法8")
    theme(ui, "light")
    ui.shot("01_queue_wide_light")
    theme(ui, "dark")
    ui.choose("抽查", "待人抽查")
    expect(ui.rows).to_have_count(2)
    expect(ui.rows.first).to_contain_text("待人抽查")
    ui.shot("02_queue_wide_dark")
    theme(ui, "light")
    p.set_viewport_size({"width": 768, "height": 1024})
    ui.shot("03_queue_narrow_768_light")
    p.set_viewport_size(WIDE)
    theme(ui, "dark")
    ui.btn("清空").click()
    p.set_viewport_size({"width": 390, "height": 844})
    ui.rows.first.evaluate("el => el.scrollIntoView({block:'center'})")
    ui.shot("04_queue_narrow_390_dark")
    p.set_viewport_size(WIDE)
    ui.select("北辰写法8")
    with ui.write("/review/spot-check"):
        ui.btn("确认抽查通过").click()
    expect(ui.rows).to_have_count(1)
    ui.select("北辰写法9")
    with ui.write("/review/decisions") as override:
        ui.btn("驳回").click()
    expect(ui.rows).to_have_count(0)
    assert ui.sql("SELECT spot_check_status FROM pi_v4_review_candidate WHERE id='c8'") == ("human_verified",)
    assert ui.sql("""SELECT review_status,decision_operator_type,spot_check_status FROM pi_v4_review_candidate
                      WHERE id='c9'""") == ("rejected", "human", "not_required")
    audit = json.loads(ui.sql("SELECT job_params_json FROM pi_jobs WHERE id=?", override.value.json()["jobId"])[0])
    change, = audit["candidateTransitions"]
    assert audit["operator"] == "本机未认证" and audit["decidedAt"] and not audit["reason"]
    assert change["beforeDecision"]["decisionOperatorType"] == "ai"
    assert change["afterDecision"]["decisionOperatorType"] == "human"
    assert change["beforeDecision"]["reviewStatus"] == "approved"
    assert change["afterDecision"]["reviewStatus"] == "rejected"
    assert change["beforeRowVersion"] + 1 == change["afterRowVersion"]


def test_stale_request_empty_and_retry(ui):
    p = ui.page
    held = []
    search = p.get_by_label("搜索写法或目标")
    p.route("**/review/candidates?*q=delay*", lambda route: held.append((route, route.fetch())))
    search.fill("delay")
    p.wait_for_timeout(600)
    assert len(held) == 1
    expect(ui.queue).to_have_attribute("aria-busy", "true")
    expect(ui.queue.get_by_role("status")).to_be_visible()
    expect(ui.queue).not_to_contain_text("没有匹配")
    search.fill("月桂别名")
    ui.ready()
    expect(ui.rows).to_have_count(1)
    p.wait_for_timeout(200)
    route, response = held.pop()
    route.fulfill(response=response)
    p.wait_for_timeout(100)
    expect(ui.rows.first).to_contain_text("月桂别名")
    p.route("**/review/candidates?*q=error*", lambda r: r.fulfill(status=503, json={"detail": "连接中断"}), times=1)
    search.fill("error")
    expect(ui.queue.get_by_role("alert")).to_contain_text("连接中断")
    ui.btn("重试").click()
    ui.btn("重置筛选").click()
    ui.ready()
    expect(ui.rows).to_have_count(50)


def test_expand_lazy_images_and_retry(ui):
    p = ui.page
    assert not p.evaluate("performance.getEntriesByType('resource').some(e=>e.name.includes('/test-fixtures/'))")
    images = []
    p.on("request", lambda r: images.append(r) if "/test-fixtures/" in r.url else None)
    ui.btn("查看 月桂别名").click()
    cards = ui.tid("sample")
    expect(cards).to_have_count(5)
    ui.tid("detail").scroll_into_view_if_needed()
    expect(ui.tid("detail").locator(".review-votes q")).to_have_count(2)
    expect(cards.locator("mark")).to_have_text(["月桂别名"] * 5)
    assert len(set(cards.evaluate_all("els => els.map(e => e.offsetTop)"))) == 1
    expect(cards.locator(".review-photo[data-state=loaded]")).to_have_count(4)
    expect(cards.nth(2)).to_contain_text("图片无法加载")
    assert len(images) == 5 and all(not r.all_headers().get("referer") for r in images)
    ui.shot("05_row_expanded_media_and_error_light")
    (ui.work / "retry").touch()
    cards.nth(2).get_by_role("button", name="重试").click()
    expect(cards.locator(".review-photo[data-state=loaded]")).to_have_count(5)
    assert cards.locator("img").evaluate_all("""imgs=>imgs.every(i=>i.naturalWidth>0 &&
        i.loading==='lazy' && i.referrerPolicy==='no-referrer')""")
    assert len(images) == 6 and all(not r.url.endswith("/5.svg") for r in images)
    assert images[-1].url.endswith("/2.svg")


def test_cross_page_limit_and_replay(ui):
    p = ui.page
    ui.select("月桂别名")
    p.locator(".review-pager").get_by_text("2", exact=True).click()
    ui.ready()
    ui.rows.first.get_by_role("checkbox").check()
    with ui.write("/review/decisions") as approved:
        ui.btn("批准").click()
    response = approved.value.json()
    assert response["updatedCount"] == 2 and not response["reason"]
    status, replay = ui.post("/review/decisions", approved.value.request.post_data_json)
    assert status == 200 and replay["idempotentReplay"] and replay["jobId"] == response["jobId"]
    ui.ready()
    ui.choose("每页条数", "500 条/页")
    p.get_by_label("全选本页").check()
    expect(ui.tid("batch")).to_contain_text("已选 500 / 500")
    p.locator(".review-pager").get_by_text("2", exact=True).click()
    ui.ready()
    extra = ui.rows.first.get_by_role("checkbox")
    extra.click()
    expect(p.get_by_text("单次最多审核 500 条", exact=True)).to_be_visible()
    expect(extra).not_to_be_checked()
    with ui.write("/review/decisions") as rejected:
        ui.btn("驳回").click()
    assert rejected.value.json()["updatedCount"] == 500


def test_guards_and_conflict_resubmit(ui):
    for name in ("北辰写法1", "星形标", "316L月桂"):
        ui.select(name)
    with ui.write("/review/decisions", status=422) as denied:
        ui.btn("批准").click()
    assert {x["code"] for x in denied.value.json()["detail"]["blockedItems"]} == {
        "protected_feature_blocked", "r65_non_series_blocked"}
    panel = ui.tid("conflict")
    expect(panel).to_contain_text("316l")
    expect(panel).to_contain_text("不能作为系列")
    assert ui.sql("SELECT row_version FROM pi_v4_review_candidate WHERE id='c1'") == (1,)
    ui.shot("08_guard_blocked_panel_light")
    with ui.write("/review/decisions") as retry:
        panel.get_by_text("剔除", exact=False).click()
    assert retry.value.json()["candidateIds"] == ["c1"]
    ui.ready()
    ui.select("北辰写法3")
    ui.select("北辰写法4")
    status, _ = ui.post("/review/decisions", dict(profileId=ui.pid, candidateIds=["c3"], action="reject",
        expectedRowVersions={"c3": 1}, baseReleaseId="base", idempotencyKey="writer-two"))
    assert status == 200
    with ui.write("/review/decisions", status=409):
        ui.btn("驳回").click()
    expect(panel).to_contain_text("其他人修改")
    with ui.write("/review/decisions") as retried:
        panel.get_by_text("剔除", exact=False).click()
    assert retried.value.json()["candidateIds"] == ["c4"]


def test_assign_strict_scope(ui):
    theme(ui, "dark")
    ui.select("月桂别名")
    for name in ("北辰写法11", "316L月桂"):
        ui.select(name)
        expect(ui.btn("指定到已有概念")).to_be_disabled()
        expect(ui.btn("批准并新建概念")).to_be_disabled()
        ui.page.get_by_label("选择 " + name, exact=True).uncheck()
    ui.select("北辰写法1")
    ui.btn("指定到已有概念").click()
    dialog = ui.tid("assign")
    expect(dialog).to_contain_text("轨道")
    assert set(dialog.locator(".review-choice strong").all_inner_texts()) == {"星耀", "Starlight", "轨道"}
    ui.shot("06_modal_concept_picker_dark")
    search = dialog.get_by_role("textbox").first
    search.fill("潮汐")
    expect(dialog).to_contain_text("没有匹配")
    search.fill("轨道")
    dialog.get_by_role("radio").check()
    with ui.write("/review/decisions") as assigned:
        ui.btn("确认指定").click()
    assert assigned.value.json()["updatedCount"] == 2
    assert ui.sql("SELECT count(*) FROM pi_v4_review_candidate WHERE target_concept_id='series_alpha_orbit'") == (2,)


def test_ai_restrictions(site, tmp_path):
    store = ProductIntelStore(tmp_path / "store")
    try:
        pid = store.list_profiles()[0]["id"]
        for cid in ("c1", "c2", "c3"):
            with pytest.raises(ReviewForbiddenError, match="ai_approval_restricted_section"):
                submit_review_decisions(store, profile_id=pid, candidate_ids=["c0", cid], action="approve",
                                        operator="alice", idempotency_key="attempt-" + cid)
            assert store.get_review_candidate(cid)["rowVersion"] == 1
        assert store.get_review_candidate("c0")["rowVersion"] == 1
    finally:
        store.close()


def vocab_hashes():
    return {str(path): hashlib.sha256(path.read_bytes()).digest()
            for path in Path("docs/attr-vocab").rglob("*") if path.is_file()}


def confirm(ui, action):
    preview = ui.tid("preview")
    button = ui.btn("确认后台" + action)
    expect(button).to_be_disabled()
    preview.get_by_role("textbox").fill("核对样例")
    preview.get_by_role("checkbox").check()
    path = "/review/releases" if action == "发布" else "/rollback"
    with ui.write(path, status=202) as result:
        button.click()
    expect(ui.tid("progress")).to_be_visible()
    return result.value.json()["jobId"]


def finish(ui, action):
    expect(ui.tid("progress")).to_contain_text(action + "完成", timeout=20000)
    ui.close()
    expect(ui.tid("maintenance")).to_have_count(0)


def check_audit(ui, job, source, target):
    audit = json.loads(ui.sql("SELECT job_params_json FROM pi_jobs WHERE id=?", job)[0])
    assert audit["operator"] == "本机未认证" and audit["reason"] == "核对样例"
    assert audit["startedAt"] and audit["finishedAt"]
    assert audit["fromReleaseId"] == source and audit["toReleaseId"] == target
    assert audit["fromReleaseDigest"] and audit["toReleaseDigest"]


def test_selected_preview_rejects_drift(ui):
    ui.choose("审核状态", "已批准")
    ui.select("北辰写法8")
    with ui.write("/releases/preview") as initial:
        ui.btn("预览发布所选").click()
    assert initial.value.request.post_data_json["candidateIds"] == ["c8"]
    status, _ = ui.post("/review/decisions", dict(profileId=ui.pid, candidateIds=["c1"], action="reject",
        expectedRowVersions={"c1": 1}, baseReleaseId="base", idempotencyKey="writer-three"))
    assert status == 200
    ui.tid("preview").get_by_role("checkbox").check()
    with ui.write("/review/releases", status=409):
        ui.btn("确认后台发布").click()
    expect(ui.tid("preview")).to_contain_text("预览已过期")
    assert ui.sql("SELECT active_release_id,maintenance_job_id FROM pi_profiles") == ("base", None)
    with ui.write("/releases/preview") as fresh:
        ui.btn("重新预览").click()
    assert fresh.value.request.post_data_json["candidateIds"] == ["c8"]
    assert initial.value.json()["previewFingerprint"] != fresh.value.json()["previewFingerprint"]
    confirm(ui, "发布")
    finish(ui, "发布")
    expect(ui.tid("view")).to_contain_text("待发布 1 条")
    assert ui.sql("SELECT id FROM pi_v4_review_candidate WHERE decided_release_id IS NOT NULL") == ("c8",)


def test_concept_preview_publish_and_history(ui):
    before = vocab_hashes()
    ui.select("月桂别名")
    ui.btn("批准并新建概念").click()
    create = ui.tid("create")
    name = create.get_by_label("标准名", exact=True)
    name.fill("星耀")
    expect(create).to_contain_text("发现相似概念")
    expect(ui.btn("确认批准并新建")).to_be_disabled()
    create.locator("textarea").fill("新")
    ui.shot("07_modal_new_concept_light")
    for value, expected in [("星耀", "标准名或别名已存在"), ("旧月桂", "该名称已停用"), ("星形标", "不能作为系列")]:
        name.fill(value)
        ui.btn("确认批准并新建").click()
        expect(ui.tid("conflict")).to_contain_text(expected)
    name.fill("长桥月桂")
    with ui.write("/review/concepts") as created:
        ui.btn("确认批准并新建").click()
    concept = created.value.json()["conceptId"]
    assert concept.startswith("pconcept_")
    expect(ui.tid("view")).to_contain_text("新概念 1 个")
    preview = ui.tid("preview")

    def estimate(route):
        # Exercise the real sampling path on 85 items with the supported threshold override.
        route.continue_(post_data=json.dumps({**route.request.post_data_json, "exactPreviewMaxItems": 20}))

    ui.page.route("**/releases/preview", estimate, times=1)
    with ui.write("/releases/preview") as estimated:
        ui.btn("预览并发布").click()
    data = estimated.value.json()
    assert data["estimated"] and data["affectedUpperBound"] == 85
    expect(ui.tid("estimate")).to_contain_text("低频")
    expect(preview).to_contain_text("样本估算 · 候选命中")
    expect(preview).to_contain_text("涉及分组 · 样本估算")
    ui.shot("10_modal_publish_preview_estimated_light")
    ui.close()
    with ui.write("/releases/preview") as exact:
        ui.btn("预览并发布").click()
    data = exact.value.json()
    assert not data["estimated"] and data["actuallyChangedItems"] == 85
    expect(preview).to_contain_text("标准名额外命中 42 件")
    expect(preview).to_contain_text("待人抽查")
    preview.locator("summary").click()
    ui.shot("09_modal_publish_preview_exact_light")
    (ui.work / "hold").touch()
    job = confirm(ui, "发布")
    expect(ui.page.get_by_role("progressbar")).to_be_visible()
    (ui.work / "hold").unlink()
    finish(ui, "发布")
    expect(ui.tid("view")).to_contain_text("待发布 0 条")
    published = ui.sql("SELECT active_release_id FROM pi_profiles")[0]
    assert published != "base"
    check_audit(ui, job, "base", published)
    for current, target in [(published, "base"), ("base", published)]:
        ui.tab("属性组与别名").click()
        custom = ui.page.get_by_text("方案自定义", exact=True)
        if current == "base":
            expect(ui.page.locator(".pi-page")).to_contain_text("箱包")
            expect(custom).to_have_count(0)
        else:
            expect(custom.first).to_be_visible()
        ui.tab().click()
        ui.ready()
        theme(ui, "dark")
        ui.btn("历史版本与回滚").click()
        if current == published:
            dialog = ui.tid("history")
            dialog.locator("section").filter(has_text=published).locator("summary").click()
            expect(dialog).to_contain_text("月桂别名 → 长桥月桂")
            ui.shot("12_modal_history_rollback_dark")
        ui.btn("预览并回滚").click()
        expect(preview).to_contain_text("精确变动")
        job = confirm(ui, "回滚")
        finish(ui, "回滚")
        check_audit(ui, job, current, target)
        assert ui.sql("SELECT active_release_id FROM pi_profiles") == (target,)
    assert ui.sql("SELECT status FROM pi_v4_profile_concepts WHERE concept_id=?", concept) == ("active",)
    assert vocab_hashes() == before


@pytest.mark.parametrize("recover", ["重试", "回滚"])
def test_failed_verification_maintenance(ui, recover):
    theme(ui, "dark")
    (ui.work / "fail").touch()
    ui.btn("预览并发布").click()
    job = confirm(ui, "发布")
    expect(ui.tid("progress")).to_contain_text("等价校验未通过", timeout=15000)
    expect(ui.tid("progress")).to_contain_text("成员不同")
    expect(ui.tid("maintenance")).to_be_attached()
    if recover == "重试":
        ui.shot("11_publish_fail_and_maintenance_dark")
    assert ui.sql("SELECT active_release_id,maintenance_job_id FROM pi_profiles") == ("base", job)
    (ui.work / "fail").unlink()
    ui.close()
    expect(ui.btn("预览并发布")).to_be_disabled()
    expect(ui.page.get_by_label("全选本页")).to_be_disabled()
    ui.btn("查看 月桂别名").click()
    expect(ui.tid("sample")).to_have_count(5)
    status, _ = ui.post("/review/decisions", dict(profileId=ui.pid, candidateIds=["c1"], action="reject",
        expectedRowVersions={"c1": 1}, baseReleaseId="base", idempotencyKey="locked"))
    assert status == 503
    ui.btn("查看详情").click()
    ui.btn("重新预览后重试" if recover == "重试" else "回滚").click()
    action = "发布" if recover == "重试" else "回滚"
    confirm(ui, action)
    finish(ui, action)
    assert ui.sql("SELECT maintenance_job_id FROM pi_profiles") == (None,)
    assert (ui.sql("SELECT active_release_id FROM pi_profiles")[0] == "base") == (action == "回滚")
