"""Playwright without pytest-playwright. Each case owns its server and writable copy."""
from contextlib import contextmanager, ExitStack
import base64
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time

import pytest
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))


def pytest_addoption(parser):
    group = parser.getgroup("m25")
    for name in ("screenshot-dir", "perf-db", "perf-report", "browser-executable", "live-image-urls-file"):
        group.addoption("--" + name, type=Path)
    group.addoption("--headed", action="store_true")
    group.addoption("--measure-live-images", action="store_true")


@pytest.fixture(scope="session", autouse=True)
def isolated_lexicon():
    # A developer's deployment override must not replace the fictional or frozen lexicon.
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("PRODUCT_INTEL_V4_LEXICON_DIR", raising=False)
        yield


@pytest.fixture(scope="session")
def chromium(pytestconfig):
    executable = pytestconfig.getoption("--browser-executable")
    with sync_playwright() as pw:
        yield lambda: pw.chromium.launch(headless=not pytestconfig.getoption("--headed"),
                                         executable_path=str(executable) if executable else None)


@pytest.fixture(scope="module")
def browser(chromium):
    instance = chromium()
    yield instance
    instance.close()


@contextmanager
def process(command, work, **env):
    with (work / "server.log").open("a") as log:
        proc = subprocess.Popen(command, cwd=ROOT, env={**os.environ, **env}, stdout=log, stderr=log)
        try:
            yield proc
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


@contextmanager
def server(work, mode="review", db=None):
    assert (ROOT / "dist-web/index.html").exists(), "Run pnpm --dir web build first"
    work.mkdir(exist_ok=True)
    if db:
        (work / "store").mkdir()
        shutil.copyfile(db, work / "store/product_intel.db")
    entry = ROOT / "tests/fixtures/m25_synthetic_fixture.py"
    proxy_secret = secrets.token_hex(32) if mode == "proxy" else ""
    start = time.perf_counter()
    with ExitStack() as stack:
        proc = stack.enter_context(process(
            [sys.executable, entry, work, mode], work, PRODUCT_HUB_PROXY_SECRET=proxy_secret,
            PRODUCT_HUB_REVIEWERS="alice,bob",
            PRODUCT_HUB_RELEASERS="alice", PRODUCT_HUB_REVIEW_VIEWERS="alice,bob", PRODUCT_HUB_AI_OPERATORS="bot"))
        ready = work / "port"
        while not ready.exists() or not ready.stat().st_size:
            if proc.poll() is not None or time.perf_counter() - start > 45:
                pytest.fail((work / "server.log").read_text()[-3000:])
            time.sleep(0.01)
        startup = (time.perf_counter() - start) * 1000
        port = int(ready.read_text())
        if mode == "proxy":
            from test_product_intel_v4_m25_nginx import free_port, nginx_config
            proxy = free_port()
            digest = base64.b64encode(hashlib.sha1(b"fiction").digest()).decode()
            (work / "users").write_text("".join(f"{user}:{{SHA}}{digest}\n" for user in ("alice", "bob")))
            config = work / "nginx.conf"
            config.write_text(nginx_config(work, proxy, port, proxy_secret))
            nginx = stack.enter_context(process(
                ["/usr/sbin/nginx", "-c", config, "-p", work, "-g", "daemon off;"], work))
            while not (work / "nginx.pid").exists():
                if nginx.poll() is not None or time.perf_counter() - start > 50:
                    pytest.fail((work / "server.log").read_text()[-2000:])
                time.sleep(0.01)
            port = proxy
        yield f"http://127.0.0.1:{port}", startup


@pytest.fixture
def site(tmp_path, request):
    with server(tmp_path, getattr(request, "param", "review")) as (url, _):
        yield url


@pytest.fixture
def ui(browser, site, tmp_path, pytestconfig):
    from review_ui import ReviewUI
    context = browser.new_context(viewport={"width": 1440, "height": 900}, locale="zh-CN",
                                  http_credentials={"username": "alice", "password": "fiction"})
    errors = []
    context.on("weberror", lambda error: errors.append(str(error.error)))
    writes = []
    context.on("request", lambda r: writes.append(r) if "/desktop/product-intel/" in r.url
               and r.method in ("POST", "PUT", "DELETE", "PATCH") else None)
    page = context.new_page()
    page.set_default_timeout(8000)
    try:
        view = ReviewUI(page, site, tmp_path, pytestconfig.getoption("--screenshot-dir"))
        view.open()
        yield view
        assert not errors
        assert all(r.headers.get("x-product-hub-csrf") for r in writes)
    finally:
        context.close()
