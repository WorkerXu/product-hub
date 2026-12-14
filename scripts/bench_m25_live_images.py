"""Opt-in image host diagnostics. Only host, timings and outcome leave the measurement."""
import argparse
from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
import statistics
import time
from urllib.parse import urlsplit

import httpx
from PIL import Image
from playwright.sync_api import sync_playwright


def measure_browser(browser, urls):
    with closing(browser.new_context()) as context:
        page = context.new_page()
        requests = []
        page.on("request", lambda request: requests.append(request))
        for url in urls:
            yield page.evaluate("""async url => {
                const image = new Image();
                image.referrerPolicy = "no-referrer";
                image.decoding = "async";
                const start = performance.now();
                image.src = url;
                const outcome = await Promise.race([
                  image.decode().then(() => image.naturalWidth ? 'ok' : 'empty', () => 'error'),
                  new Promise(resolve => setTimeout(() => resolve('timeout'), 10000)),
                ]);
                image.removeAttribute('src');
                return {outcome, ms: performance.now() - start};
            }""", url)
        assert all(not r.all_headers().get("referer") for r in requests)


def measure_http(urls):
    """Optional on hosts without Chromium. Report the different transport explicitly."""
    with httpx.Client(timeout=10, trust_env=False) as client:
        for url in urls:
            start = time.perf_counter()
            try:
                response = client.get(url)
                response.raise_for_status()
                with Image.open(BytesIO(response.content)) as img:
                    img.load()
                outcome = "ok"
            except httpx.HTTPStatusError as error:
                outcome = str(error.response.status_code)
            except (httpx.HTTPError, OSError, ValueError) as error:
                outcome = type(error).__name__
            yield dict(outcome=outcome, ms=(time.perf_counter() - start) * 1000)


def report(urls_file, browser=None):
    urls = json.loads(urls_file.read_text())
    if not isinstance(urls, list) or not urls:
        raise ValueError("Expected a non-empty JSON list of HTTPS URLs")
    sources = [urlsplit(url) for url in urls]
    if any(u.scheme != "https" or not u.hostname or u.username or u.password for u in sources):
        raise ValueError("Expected HTTPS image URLs without user info")
    measurements = measure_browser(browser, urls) if browser else measure_http(urls)
    results = [dict(host=source.hostname, **result) for source, result in zip(sources, measurements, strict=True)]
    success = [item["ms"] for item in results if item["outcome"] == "ok"]
    return dict(transport="Chromium " + browser.version if browser else "httpx + Pillow",
                count=len(results), failures=len(results) - len(success), failureRate=1 - len(success) / len(results),
                p50SuccessMs=statistics.median(success) if success else None, maxSuccessMs=max(success, default=None),
                samples=results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--urls-file", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--browser-executable")
    parser.add_argument("--http-only", action="store_true")
    args = parser.parse_args()
    if args.http_only:
        result = report(args.urls_file)
    else:
        with sync_playwright() as pw, closing(pw.chromium.launch(executable_path=args.browser_executable)) as browser:
            result = report(args.urls_file, browser)
    args.out.write_text(json.dumps(result, indent=2))
    print({key: value for key, value in result.items() if key != "samples"})
