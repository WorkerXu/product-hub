from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3

from playwright.sync_api import expect

API = "/api/actuator/desktop/product-intel"
WIDE = {"width": 1440, "height": 900}


class ReviewUI:
    def __init__(self, page, url, work, shots=None):
        self.page = page
        self.url = url
        self.work = work
        self.shots = shots
        self.db = work / "store/product_intel.db"
        self.pid = self.sql("SELECT id FROM pi_profiles")[0]
        self.rows = self.tid("row")
        self.queue = self.tid("queue")

    def sql(self, query, *args):
        with closing(sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)) as db:
            return db.execute(query, args).fetchone()

    def tid(self, name):
        return self.page.get_by_test_id("review-" + name)

    def btn(self, name):
        return self.page.get_by_role("button", name=name, exact=True)

    def tab(self, name="批量审核与发布"):
        return self.page.get_by_role("tab", name=name, exact=True)

    def enter(self):
        self.page.goto(self.url)
        self.page.locator('[aria-label="属性中心"],[title="属性中心"]').first.click()
        self.tab().wait_for()

    def open(self):
        self.enter()
        self.tab().click()
        self.ready()

    def ready(self):
        expect(self.queue).to_have_attribute("aria-busy", "false")
        expect(self.tid("section-all")).not_to_contain_text("…")
        expect(self.queue.get_by_role("alert")).to_have_count(0)

    def select(self, name):
        self.page.get_by_label("选择 " + name, exact=True).check()

    def option(self, label, value):
        self.page.get_by_role("combobox", name=label, exact=True).click()
        return self.page.locator(".arco-select-option").get_by_text(value, exact=True).last

    def choose(self, label, value):
        self.option(label, value).click()
        self.ready()

    def close(self):
        self.page.keyboard.press("Escape")
        expect(self.page.locator("dialog")).to_have_count(0)

    def post(self, path, body):
        return self.page.evaluate("""async ([url,body]) => {
          const token = document.cookie.match(/ph_csrf_token=([^;]+)/)[1];
          const response = await fetch(url, {method:'POST', body:JSON.stringify(body),
            headers:{'Content-Type':'application/json','X-Product-Hub-CSRF':token}});
          return [response.status, await response.json()];
        }""", [API + path, body])

    @contextmanager
    def write(self, path, method="POST", status=200):
        with self.page.expect_response(lambda r: r.request.method == method and
                                        r.url.split("?")[0].endswith(path)) as result:
            yield result
        response = result.value
        assert response.status == status, (path, response.status, response.text()[:600])
        assert response.request.headers.get("x-product-hub-csrf")

    def shot(self, name):
        if not self.shots:
            return
        self.page.evaluate("document.fonts.ready")
        dialog = self.page.locator("dialog")
        if dialog.count():
            assert dialog.evaluate("""el => {
              const rect = el.getBoundingClientRect();
              return el.parentElement === document.body && rect.left >= 0 && rect.top >= 0 &&
                     rect.right <= innerWidth && rect.bottom <= innerHeight;
            }""")
        assert self.page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        self.page.screenshot(path=Path(self.shots) / (name + ".png"), animations="disabled")
