"""Isolated Product Hub process. Faults are confined to the temporary acceptance store."""
import asyncio
from contextlib import closing
import gc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sys
import threading
import time

import uvicorn
from fastapi import Request, Response

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from backend.server import create_desktop_app
from product_intel import v4_review_release as releases
from scripts.build_m25_perf_db import samples, vote
from test_product_intel_v4_m25_review import setup


def seed(work):
    store, pid, *_ = setup(work, 85, guards=True)
    with closing(store), closing(store._connect()) as db, db:
        db.execute("DELETE FROM pi_v4_review_candidate WHERE id='c7'")
        db.executemany("""INSERT INTO pi_v4_review_candidate
            (id,profile_id,batch_id,attr_code,brand_scope,normalized_surface,raw_surface,
             vote_status,vote_detail_json,queue_section,suggested_target_concept_id,created_at,updated_at)
            VALUES (?,?,'batch','series','brand_alpha',?,?,'agree','{"agreedAction":"approve_alias"}',
                    'agree_approve','series_alpha_star','a','a')""",
            [(f"c{i}", pid, f"北辰写法{i}", f"北辰写法{i}") for i in range(9, 513)])
        for i in range(513):
            if i == 7:
                continue
            raw = {0: "月桂别名", 2: "星形标", 10: "316L月桂"}.get(i, f"北辰写法{i}")
            target, label, attr, brand = "series_alpha_star", "星耀", "series", "brand_alpha"
            if i == 10:
                attr, target, label, brand = "material", "mat_steel", "精钢", ""
            if i == 11:
                brand, target, label = "brand_beta", "series_beta_tide", "潮汐"
            first = {4: "reject", 5: "abstain"}.get(i, "approve_alias")
            second = "reject" if i in (1, 2, 3) else first
            db.execute("""UPDATE pi_v4_review_candidate SET distinct_item_count=?,raw_surface=?,normalized_surface=?,
                representative_samples_json=?,sample_count=5,suggested_target_concept_id=?,suggested_target_name=?,
                vote_9b_json=?,vote_4b_json=?,applicable_categories_json='["箱包"]',allowed_fields_json='["title"]',
                brand_scope=?,attr_code=? WHERE id=?""",
                (600 - i, raw, raw.lower(), samples(raw, i), target, label,
                 vote(raw, target, first) if i != 6 else None, vote(raw, target, second) if i != 6 else None,
                 brand, attr, f"c{i}"))
        db.execute("""UPDATE pi_v4_review_candidate SET vote_status='agree',queue_section='agree_approve',
                    distinct_item_count=601 WHERE id='c8'""")
        db.commit()
        releases.submit_review_decisions(store, profile_id=pid, candidate_ids=["c8", "c9"],
                                         operator="fixture-bot", action="approve", idempotency_key="seed-ai")
        store.record_discoveries(pid, [
            dict(suggestedCode="lining", suggestedLabel="衬里", sampleValues=["棉"]),
            dict(suggestedCode="rim", suggestedLabel="收边", sampleValues=["皮"]),
        ])
        store.create_group(profile_id=pid, attr_code="color", canonical_name="海棠红", status="pending")


def install_faults(work):
    verify = releases.verify_release_equivalence_against_full_rebuild

    def controlled_verification(*args, **kwargs):
        deadline = time.monotonic() + 20
        while (work / "hold").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        result = verify(*args, **kwargs)
        if (work / "fail").exists():
            result.update(equivalent=False, diffs=["member_diff:星辉 · 长桥月桂"], diffCount=1)
        return result

    releases.verify_release_equivalence_against_full_rebuild = controlled_verification


def serve(work, mode):
    functional = mode in ("review", "proxy")
    if functional:
        seed(work)
        install_faults(work)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    app = create_desktop_app(work / "store", ROOT / "dist-web", listen_host="127.0.0.1",
                             auth_mode="proxy_authenticated" if mode == "proxy" else "local_unauthenticated")
    service = app.state.product_intel_service
    llm_server = None
    if functional:
        class _MockLlmHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                if length:
                    self.rfile.read(length)
                body = json.dumps(
                    {"model": "fiction", "choices": [{"message": {"content": '{"ok":true}'}, "finish_reason": "stop"}]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args) -> None:
                return

        llm_server = ThreadingHTTPServer(("127.0.0.1", 0), _MockLlmHandler)
        llm_port = llm_server.server_address[1]
        threading.Thread(target=llm_server.serve_forever, daemon=True).start()
        service.store.update_settings({"defaultModel": {"baseUrl": f"http://127.0.0.1:{llm_port}/fixture/v1",
                                                        "model": "fiction"}})
        app.state.desktop_store.insert_emitted_records(
            run_id="fixture", rule_id="fiction", rule_name="样例", node_id="node",
            dataset_name="fixture_bags", items=[dict(title="星辉手提包")])

    colors = ["#4c708a", "#91613e", "#d8ccba", "#6b7480", "#47736a", "#a47289"]

    @app.get("/test-fixtures/{item}/{n}.svg")
    async def image(item: str, n: int, request: Request):
        if request.headers.get("referer"):
            return Response(status_code=400)
        if functional and n == 2 and not (work / "retry").exists():
            return Response(status_code=403)
        if functional and n == 4:
            await asyncio.sleep(0.2)
        svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="400" height="400">
            <rect width="400" height="400" fill="#f8f6f4"/>
            <path d="M140 165C140 36 260 36 260 165" fill="none" stroke="{colors[n]}" stroke-width="12"/>
            <path d="M85 144 L315 144 L346 312 L54 312Z" fill="{colors[n]}"/>
            <path d="M85 144 L315 144 L321 196 Q200 245 79 196Z" fill="#fff" opacity=".16"/>
            <rect x="185" y="207" width="30" height="23" rx="4" fill="#d3ac66"/></svg>"""
        return Response(content=svg, media_type="image/svg+xml")

    if mode == "unheated":
        service.warm_review_caches = lambda: None
    original = service.review_context

    def timed_context(*args, **kwargs):
        start = time.perf_counter()
        result = original(*args, **kwargs)
        if result and service.review_context is timed_context:
            (work / "compile").write_text(str((time.perf_counter() - start) * 1000))
            service.review_context = original
        return result

    service.review_context = timed_context
    if not functional:
        collections = {}

        def gc_duration(phase, info):
            generation = info["generation"]
            if phase == "start":
                collections[generation] = time.perf_counter()
            elif generation in collections:
                ms = (time.perf_counter() - collections[generation]) * 1000
                if ms >= 20:
                    print(f"GC generation {generation}: {ms:.1f} ms, end {time.time():.3f}", flush=True)

        gc.callbacks.append(gc_duration)

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets)
            if self.started:
                (work / "port").write_text(str(port))

    config = uvicorn.Config(app, proxy_headers=False, forwarded_allow_ips="", timeout_graceful_shutdown=1,
                            access_log=False, log_level="warning")
    try:
        Server(config).run(sockets=[sock])
    finally:
        if llm_server is not None:
            llm_server.shutdown()
            llm_server.server_close()


if __name__ == "__main__":
    serve(Path(sys.argv[1]), sys.argv[2])
