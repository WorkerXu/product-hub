"""Real Web timings, from DOM input through the second animation frame. See §8.5."""
from contextlib import closing
import hashlib
import json
import sqlite3
import statistics
import time
from urllib.parse import parse_qsl, urlsplit


from conftest import server
from product_intel.v4_scale_bench import collect_runtime_environment
from review_ui import ReviewUI, WIDE
from scripts.build_m25_perf_db import SECTIONS, SEED, build

# Capture before React's event handler. Exclude Playwright locator resolution and auto-scroll.
CLOCK = """
for (const type of ['click', 'input']) {
  document.addEventListener(type, () => { window.started = performance.now() }, true);
}
window.afterPaint = async () => {
  await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  return performance.now() - window.started;
};
"""
PAINT = """async () => {
  const ready = () => document.querySelector('[data-testid=review-queue][aria-busy=false]') &&
    document.querySelector('.review-release .review-badge') &&
    !document.querySelector('[data-testid=review-section-all]').textContent.includes('…');
  while (!ready()) {
    if (performance.now() - window.started > 5000) throw Error('queue readiness timed out');
    await new Promise(requestAnimationFrame);
  }
  return {
    ms: await afterPaint(),
    ids: Array.from(document.querySelectorAll('[data-testid=review-row]'), row => row.dataset.candidateId),
  };
}"""
MEDIA = """async () => {
  const cards = () => Array.from(document.querySelectorAll('[data-testid=review-sample]'));
  while (cards().length !== 5 || cards().some(el => !el.querySelector('mark'))) {
    if (performance.now() - started > 5000) throw Error('missing samples');
    await new Promise(requestAnimationFrame);
  }
  const textReadyMs = await afterPaint();
  const images = cards().map(card => card.querySelector('img'));
  if (images.some(i => !i || i.loading !== 'lazy' || i.referrerPolicy !== 'no-referrer'))
    throw Error('missing image or incorrect lazy loading / referrer policy');
  const visible = images.filter(img => {
    const r = img.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && r.top < innerHeight && r.bottom > 0 &&
      r.left < innerWidth && r.right > 0 && img.checkVisibility();
  });
  if (!visible.length) throw Error('no visible image');
  await Promise.all(visible.map(i => i.decode()));
  if (visible.some(i => !i.complete || i.naturalWidth === 0)) throw Error('broken image');
  return {textReadyMs, visibleImagesReadyMs: await afterPaint(), visible: visible.length};
}"""


def expected(rows, params):
    result = rows
    for key, field in (("queueSection", "queue_section"), ("attrCode", "attr_code"),
                       ("brandScope", "brand_scope"), ("voteStatus", "vote_status")):
        if key in params and params[key] != "all":
            result = [row for row in result if row[field] == params[key]]
    if "minItemCount" in params:
        result = [row for row in result if row["distinct_item_count"] >= int(params["minItemCount"])]
    if params.get("q"):
        assert params["q"] == "zzz-no-match"
        result = []
    ordered = sorted(result, key=lambda row: row[params["sortBy"]], reverse=params["sortDir"] == "desc")
    start = int(params["offset"])
    return len(ordered), [row["id"] for row in ordered[start:start + int(params["limit"])]]


def measure_round(ui, rows):
    page = ui.page
    errors = []
    images = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    page.on("requestfailed", lambda req: errors.append((req.url, req.failure)))
    page.on("response", lambda r: errors.append((r.url, r.status)) if r.status >= 400 else None)
    page.on("request", lambda req: images.append(req.url) if "/test-fixtures/" in req.url else None)
    page.add_init_script(CLOCK)
    ui.enter()
    filters = {}
    network = []
    queue_url = "**/review/candidates?*"

    def change(trigger, **required):
        with page.expect_response(queue_url) as result:
            trigger()
        rendered = page.evaluate(PAINT)
        params = dict(parse_qsl(urlsplit(result.value.url).query, keep_blank_values=True))
        assert all(params.get(k) == v for k, v in required.items()), (params, required)
        assert params["includeSamples"] == "false"
        total, ids = expected(rows, params)
        data = result.value.json()
        timing = result.value.request.timing
        network.append(dict(start=timing["startTime"], endMs=timing["responseEnd"]))
        assert data["total"] == total and [item["id"] for item in data["candidates"]] == ids
        assert all("representativeSamples" not in item for item in data["candidates"])
        assert rendered["ids"] == ids, (params, rendered["ids"][:3], ids[:3])
        assert not errors, errors
        return rendered["ms"]

    with page.expect_response("**/review/status?*") as status:
        first = change(ui.tab().click, limit="50", offset="0")
    assert status.value.json()["sectionCounts"] == dict(SECTIONS, all=2111)
    assert not images
    ui.rows.first.evaluate("el => el.scrollIntoView({block:'start'})")
    ui.rows.first.get_by_role("button").click()
    media = page.evaluate(MEDIA)
    assert not errors and len(images) == 5
    for section in [*SECTIONS, "all"]:
        filters[section] = change(ui.tid("section-" + section).click, queueSection=section)
    pager = page.locator(".review-pager")
    filters["page43"] = change(pager.get_by_text("43", exact=True).click, offset="2100")
    filters["page1"] = change(pager.get_by_text("1", exact=True).click, offset="0")
    filters["updated_at DESC"] = change(ui.option("排序", "更新时间").click, sortBy="updated_at", sortDir="desc")
    filters["raw_surface DESC"] = change(ui.option("排序", "写法").click, sortBy="raw_surface")
    filters["raw_surface ASC"] = change(ui.btn("降序").click, sortBy="raw_surface", sortDir="asc")
    filters["series + raw_surface ASC"] = change(ui.option("属性", "系列").click, attrCode="series")
    ui.btn("更多筛选").click()
    filters["series + agree + raw_surface ASC"] = change(ui.option("票型", "一致").click, voteStatus="agree")
    filters["series + agree + min500 + raw_surface ASC"] = change(
        lambda: page.get_by_label("最少商品数").fill("500"), minItemCount="500", attrCode="series",
        voteStatus="agree", sortBy="raw_surface", sortDir="asc")
    brand = ui.rows.first.locator(".review-row > span").first.inner_text()
    first_id = ui.rows.first.get_attribute("data-candidate-id")
    scope = next(row["brand_scope"] for row in rows if row["id"] == first_id)
    filters[f"series + agree + min500 + {scope} + raw_surface ASC"] = change(
        ui.option("品牌", brand).click, brandScope=scope, minItemCount="500", attrCode="series",
        voteStatus="agree", sortBy="raw_surface", sortDir="asc")
    filters["empty"] = change(lambda: page.get_by_label("搜索写法或目标").fill("zzz-no-match"), q="zzz-no-match")
    filters["reset"] = change(ui.btn("重置筛选").click, q="", sortBy="distinct_item_count", sortDir="desc")

    ui.choose("每页条数", "500 条/页")
    batch = {}
    for label, action in [("批准", "approve"), ("驳回", "reject")]:
        ids = ui.rows.evaluate_all("rows=>rows.map(row=>row.dataset.candidateId)")
        assert ids == [f"s{i:04d}" for i in (range(500) if action == "approve" else range(500, 1000))]
        page.get_by_label("全选本页").check()
        with page.expect_response(queue_url), page.expect_response("**/review/decisions") as result:
            ui.btn(label).click()
            # Stop on the actual user-visible result, before the next background queue refresh.
            elapsed = page.evaluate("""async () => {
                while (!document.body.innerText.includes("已处理 500 条候选") ||
                       document.querySelector('[data-testid=review-batch]')) {
                    if (performance.now() - started > 8000) throw Error("batch result timeout");
                    await new Promise(requestAnimationFrame);
                }
                return afterPaint();
            }""")
        answer = result.value.json()
        assert answer["updatedCount"] == 500 and answer["action"] == action and answer["candidateIds"] == ids
        assert not answer["idempotentReplay"]
        ui.ready()
        batch[action] = elapsed
    assert not errors, errors
    worst = max(filters, key=filters.get)
    return dict(firstScreenMs=first, filterMs=filters[worst], slowest=worst, filters=filters, **media,
                requests=dict(zip(["first", *filters], network, strict=True)),
                batchMs=max(batch.values()), batches=batch)


def test_review_budgets(tmp_path, pytestconfig, chromium):
    db = pytestconfig.getoption("--perf-db")
    if db is None:
        db = tmp_path / "perf.db"
        build(db, SEED)
    with closing(sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)) as src:
        src.row_factory = sqlite3.Row
        rows = src.execute("""SELECT id, queue_section, attr_code, brand_scope, vote_status, raw_surface,
            distinct_item_count, updated_at FROM pi_v4_review_candidate ORDER BY id""").fetchall()
        assert len(rows) == 2111
        report = dict(environment=collect_runtime_environment(path_hint=db), viewport=WIDE,
                      sha256=hashlib.sha256(db.read_bytes()).hexdigest(),
                      network="127.0.0.1", images="本地静态夹具，不证明真实图床速度", warm=[])
        for mode in ("unheated", "cold"):
            work = tmp_path / mode
            with server(work, mode, db) as (url, startup):
                start = time.perf_counter()
                with closing(chromium()) as instance:
                    launch = (time.perf_counter() - start) * 1000
                    report["browser"] = instance.version
                    for n in range(1 if mode == "unheated" else 6):
                        if n:
                            # Restore the same initial data without recycling the hot server / browser.
                            with closing(sqlite3.connect(work / "store/product_intel.db")) as target:
                                src.backup(target)
                        with closing(instance.new_context(viewport=WIDE, locale="zh-CN")) as context:
                            result = measure_round(ReviewUI(context.new_page(), url, work), rows)
                        if n:
                            report["warm"].append(result)
                        else:
                            report[mode] = dict(result, serverStartupMs=startup, browserLaunchMs=launch,
                                                firstLexiconCompileMs=float((work / "compile").read_text()))
            report[mode]["gcPauses"] = [line for line in (work / "server.log").read_text().splitlines()
                                        if line.startswith("GC generation")]
    budgets = dict(firstScreenMs=1000, filterMs=300, visibleImagesReadyMs=1000, batchMs=3000)
    summary = {}
    failures = []
    for metric, limit in budgets.items():
        values = [r[metric] for r in report["warm"]]
        # Nearest rank: ceil(.95 * 5) is the fifth order statistic.
        summary[metric] = dict(p50=statistics.median(values), p95=max(values), max=max(values))
        for index, result in enumerate([report["unheated"], report["cold"], *report["warm"]]):
            if result[metric] > limit:
                failures.append((index, metric, result[metric], limit))
    report.update(summary=summary, failures=failures)
    output = pytestconfig.getoption("--perf-report") or tmp_path / "perf.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, ensure_ascii=False))
    print(output, summary)
    assert not failures, failures
    if pytestconfig.getoption("--measure-live-images"):
        from scripts.bench_m25_live_images import report as image_report
        urls = pytestconfig.getoption("--live-image-urls-file")
        if not urls:
            raise ValueError("--measure-live-images requires --live-image-urls-file")
        with closing(chromium()) as browser:
            live = image_report(urls, browser)
        output.with_suffix(".live.json").write_text(json.dumps(live, indent=2))
