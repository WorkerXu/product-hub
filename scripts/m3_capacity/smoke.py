"""Fictional SQLite source, local photo server and loopback OpenAI-compatible endpoints."""

import asyncio
import hashlib
import json
import threading
from collections import Counter
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO

from PIL import Image, ImageDraw

from backend.store import DesktopStore
from product_intel.mock_model import generate_mock_chat_response
from scripts.verify_m3_cold import fictional

from .driver import MODELS
from .offline import replay
from .schedule import counterexample_two_jobs, session_interruption_bounds
from .source import DATASETS, M4_SIZES, SIZES, read


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, status=200, kind="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.endswith("/models"):
            self.reply(json.dumps(dict(data=[dict(id=m) for m in MODELS.values()])).encode())
        elif self.path.endswith("/tiny.jpg"):
            self.reply(self.server.tiny_photo, kind="image/jpeg")
        elif self.path.endswith("/blur.jpg"):
            self.reply(self.server.blur_photo, kind="image/jpeg")
        elif self.path.endswith("/photo2.jpg"):
            self.reply(self.server.photo2, kind="image/jpeg")
        else:
            self.reply(self.server.photo, kind="image/jpeg")

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with self.server.lock:
            status = self.server.errors.pop(0) if self.server.errors else 200
        if status == 200:
            result = generate_mock_chat_response(payload)
            schema = payload.get("response_format", {}).get("json_schema", {})
            if schema.get("name") == "v4_text_joint_extraction":
                content = payload["messages"][-1]["content"]
                with self.server.lock:
                    for title, remaining in self.server.truncations.items():
                        if remaining and f"[title] {title}\n" in content:
                            self.server.truncations[title] -= 1
                            result["choices"][0]["finish_reason"] = "length"
                            break
            self.reply(json.dumps(result).encode())
        else:
            self.reply(b'{"error":"fixture"}', status)


class LoopbackServer(ThreadingHTTPServer):
    # listen() is called by the constructor, before the first c16 burst.
    request_queue_size = 64


@contextmanager
def endpoint(errors, truncations=None):
    with LoopbackServer(("127.0.0.1", 0), Handler) as server:
        server.lock = threading.Lock()
        server.errors = errors
        server.truncations = truncations or {}
        with BytesIO() as data:
            pic = Image.new("RGB", (512, 512), "white")
            draw = ImageDraw.Draw(pic)
            draw.ellipse((32, 32, 480, 480), fill="navy")
            for k in range(64, 448, 32):
                draw.line((k, 64, k, 448), fill="white", width=4)
                draw.line((64, k, 448, k), fill="white", width=4)
            pic.save(data, format="JPEG")
            server.photo = data.getvalue()
        with BytesIO() as data:
            pic2 = Image.new("RGB", (512, 512), "white")
            draw2 = ImageDraw.Draw(pic2)
            for k in range(0, 512, 32):
                draw2.rectangle((k, 0, k + 15, 512), fill="crimson")
                draw2.rectangle((0, k, 512, k + 15), outline="black", width=3)
            pic2.save(data, format="JPEG")
            server.photo2 = data.getvalue()
        with BytesIO() as data:
            Image.new("RGB", (64, 64), "navy").save(data, format="JPEG")
            server.tiny_photo = data.getvalue()
        with BytesIO() as data:
            Image.new("RGB", (512, 512), (128, 128, 128)).save(data, format="JPEG")
            server.blur_photo = data.getvalue()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def fixture(path, image_url):
    source = DesktopStore(path)
    ids = []
    with closing(source._connect()) as db, db:
        for i in range(360):
            rid = f"mock-{i:03}"
            ids.append(rid)
            data = fictional(rid)["payload"]
            data["category_name"] = ["腕表", "箱包", "饰品", "服装", "鞋靴", "配饰"][i % 6]
            if i % 5:
                data["image_url"] = image_url + "/photo.jpg"
            if i % 11 == 0:
                data.update(title="星河 Q87", sku_name="Q87", category_name="饰品")
            ds = DATASETS[(i // 6) % 4]
            if ds == "xbiao_watch_products":
                data.update(
                    title="星海自动机械腕表",
                    series_name="星海",
                    sex="男",
                    movement_type="自动机械",
                    movement_model="AX780",
                    case_diameter_raw="40mm",
                    case_thickness_raw="10mm",
                    case_material="精钢",
                    bezel_material="陶瓷",
                    crystal_material="蓝宝石玻璃",
                    dial_color="黑色",
                    dial_shape="圆形",
                    bracelet_material="精钢",
                    buckle_type="折叠扣",
                    water_resistance="100米",
                    power_reserve="48小时",
                    functions="日期显示",
                )
            elif ds == "lxa_market_products":
                data.update(
                    material_name="牛皮",
                    size_class_name="小号",
                    size_length="24",
                    size_width="8",
                    size_height="15",
                    series_name="星海",
                )
            elif i % 11:
                data["properties_map"] = [
                    {"性别": "男", "表径": "40毫米"},
                    {
                        "款式": "手提包",
                        "颜色": "黑色",
                        "材质": "牛皮",
                        "五金颜色": "金色",
                        "年份": "2023",
                        "尺寸": "23×12×8cm",
                    },
                    {"款式": "项链", "贵金属": "18K白金", "宝石": "钻石", "尺寸": "45cm"},
                    {"款式": "外套", "季节": "秋冬", "颜色": "米色", "材质": "棉"},
                    {"款式": "运动鞋", "颜色": "棕色", "材质": "皮革"},
                    {"款式": "围巾", "材质": "羊毛"},
                ][i % 6]
            db.execute(
                """INSERT INTO emitted_records (id,run_id,rule_id,rule_name,node_id,dataset_name,
                record_index,payload_json,deliveries_json,emitted_at)
                VALUES(?,'r','rule','name','node',?,?,?,'[]',?)""",
                (rid, ds, i, json.dumps(data, ensure_ascii=False), f"2026-01-01T00:00:{i // 10:02d}Z"),
            )
    return ids


def smoke(args):
    from .__main__ import record
    from .bill import test_arithmetic

    test_arithmetic()
    check_budget()
    root = args.work_dir
    if (root / "fixture").exists():
        raise ValueError("Use a fresh smoke directory")
    args.fixture = root / "fixture"
    args.arrival_seconds = 0.3
    args.maintenance = 0.12
    args.size = [
        f"{key}={n}"
        for key, n in dict(
            cold=8,
            warm=8,
            c4=12,
            c8=12,
            c16=12,
            stock=70,
            daily=20,
            stress=20,
            burst=24,
            insert=300,
            visual=8,
            interrupt=70,
            cycle=10,
        ).items()
    ]
    with endpoint([]) as pictures:
        args.fake_ids = fixture(args.fixture, pictures)
        # These two uniquely titled items occur only in the frozen insert segment.
        truncations = {fictional("mock-006")["payload"]["title"]: 2, fictional("mock-007")["payload"]["title"]: 3}
        pauses = 0
        for i in range(3):
            with endpoint([503] if not i else ([500] if i == 1 else []), truncations) as model:
                args.primary_url = args.secondary_url = model + "/v1"
                args.session = f"mock-{i}"
                try:
                    record(args)
                except SystemExit as exc:
                    if exc.code != 75:
                        raise
                    pauses += 1
                    continue
                break
    assert pauses == 2
    assert not any(truncations.values())
    args.segments = ",".join(SIZES)
    asyncio.run(replay(args))
    bill = read(root / "cost.json")
    plan = read(root / "plan.json")
    assert (
        plan["segments"]["stock"]["order_sha256"] == "670bd0b6ac7288c0694391b35cf882bc1ca0718db3a6171ad5c031d7324581ba"
    )
    assert (
        plan["segments"]["visual"]["order_sha256"] == "b36dc773c2a3061fcfa63c28c5a23ff6e9bfe7238541b994ca2fde0c8cf556d0"
    )
    visual = bill["stages"]["visual"]
    assert visual["counts"]["visual_request"] == visual["good"] == 8
    assert visual["visual"]["typical"] == 4 and visual["visual"]["upper"] == 200704
    insert = bill["stages"]["insert"]
    assert insert["failed"] == [{"id": "mock-007"}] and insert["debt"]["n"] == 1
    assert insert["counts"]["failed"] == 5 and insert["counts"]["redo"] == 4
    assert insert["retries"]["rounds"] == {"1": 2, "2": 2} and insert["retries"]["recovered"] == 1
    assert 0 < insert["retries"]["active"] <= bill["S2"]["T_retry"] <= bill["S2"]["T"]
    assert "insert 有未结失败或欠账" not in bill["S1"]["evidence_gaps"]
    manual, = bill["inputs"]["manual_review"]["insert"]
    assert manual["id"] == "mock-007" and manual["failure_count"] == 3
    assert any("insert 终态失败" in reason for reason in bill["S2"]["per_item_blockers"])
    assert bill["inputs"]["image_policy"]["baseline_verified"]
    assert [r["changes"] for r in bill["stages"]["cycle"]["scans"]] == [0, 2]
    assert bill["S1"]["verdict"] == bill["S2"]["verdict"] == "未证实"
    assert bill["S2"]["F"] > 0 and bill["S2"]["P"] > 0 and bill["S2"]["T"] > 0
    for metric in ("A8", "A9"):
        result = read(root / "consistency" / "0001" / (metric + ".json"))
        assert result["manifest_complete"]
        assert result["comparable_attributes"] >= 30 or result["status"] == "unverifiable"
    print("smoke OK: frozen order, strict visual, bounded retries, two pauses, offline replay, A8/A9, S1/S2")


def check_budget():
    """Known whole-window service times, genuinely distinct evidence gates."""
    from .bill import calculate

    layers = {"fixture": 600000}
    plan = dict(
        identity=dict(fixture=False, scan_interval=43200, source_image_versions=True),
        eligible=600000,
        image_count=60,
        layers=layers,
        segments={k: dict(count=1000, layers=layers) for k in SIZES},
    )
    types = {k: dict(q=50, missing_usage=0) for k in ("R_text", "R_image", "T", "V")}
    stages = {
        k: dict(
            unique=3072,
            slow=0.25,
            per_item=0.25,
            steady=[1, 1],
            good=1000,
            waits={},
            failed=[],
            debt=dict(n=0),
            timing=Counter(maintenance=1),
            spans=[],
            gaps=[],
            counts=Counter(examined=10, backlog_active=1, redo=1),
            layers={"fixture": Counter(n=4, R_text=4, T=4, V_reserved=2)},
            visual_triggers=dict(n=4, merged=2),
            requests=dict(types=types, gpu_busy_seconds={"4B": 20, "9B": 20}, overlap=10),
            disk=dict(growth=1, wal_peak=1, bundle=1, free=1000000),
        )
        for k in SIZES
    }
    stages["visual"].update(visual=dict(typical=1, upper=200704, max_input=50, max_output=100))
    stages["visual"]["counts"]["visual_request"] = 1000
    stages["scan"]["scans"] = [dict(s=1, F=20, n=600000), dict(s=43201, F=30, n=600000)]
    stages["cycle"]["controlled"] = {"a": {"latency": 1}, "b": {"latency": 2}}
    stages["cycle"]["scans"] = [dict(n=999, changes=0), dict(n=1000, changes=2)]
    sessions = []
    for key, start in [("a", 1), ("b", 400010)]:
        end = start + 400000
        stages["interrupt"]["spans"].append(
            dict(session=key, primary=key, secondary=key, start=start + 5, end=end - 1)
        )
        session = dict(id=key, ready=start + 1)
        for role, card in (("9B", "A100"), ("4B", "L4")):
            session[role] = dict(id=card, type=card, start=start, end=end, exclusive=True, service="sim")
        sessions.append(session)
    calendar = dict(
        sessions=sessions,
        layers=layers,
        census_source="sim",
        scan_basis="sim",
        backlog_source="sim",
        carry=0,
        extra_seconds={},
        visual_basis="sim",
        visual_input=40,
        visual_output=99,
    )
    cost = calculate(plan, stages, calendar)
    assert cost["S1"]["wall"] == 607000 * 0.375 + 14 * 30 + 1
    assert cost["S2"]["wall"] == 2 * 30 + 1000 * 0.375 + 1
    assert cost["S2"]["latency"] == 43200 + 30 + 1000 * 0.375 + 1
    assert cost["spec"]["S2"]["wall"] == 2 * 30 + 1000 * 0.355 + 1
    assert cost["spec"]["S1"]["verdict"] == cost["spec"]["S2"]["verdict"] == "达标"
    assert cost["spec"]["S1"]["extrapolated"] and not cost["S1"]["extrapolated"]
    assert cost["S1"]["verdict"] == cost["S2"]["verdict"] == "达标"
    stages["insert"]["resolution"] = dict(manual=[dict(id="x")], pending=False)
    exhausted = calculate(plan, stages, calendar)
    assert exhausted["S2"]["verdict"] == "达标" and exhausted["S2"]["per_item_blockers"]
    del stages["insert"]["resolution"]
    incomplete = {name: stage for name, stage in stages.items() if name != "scan"}
    estimate = dict(calendar, scan_estimate=dict(rows=200000, seconds=10))
    pending = calculate(plan, incomplete, estimate)
    assert pending["S1"]["illustration"]["work"] == cost["S1"]["wall"]
    assert pending["S2"]["illustration"]["latency"] == cost["S2"]["latency"]
    for result in (pending, pending["spec"]):
        assert result["S1"]["wall"] is None and result["S2"]["latency"] is None
        assert result["S2"]["P"] is None and result["S2"]["F"] is None
        assert result["S1"]["verdict"] == result["S2"]["verdict"] == "未证实"
    stages["scan"]["scans"][1]["s"] = 86001
    assert calculate(plan, stages, calendar)["S2"]["verdict"] == "超线"
    for field in ("sessions", "visual_basis"):
        assert (
            calculate(plan, stages, dict(calendar, **{field: None if field != "sessions" else []}))["S2"]["verdict"]
            == "未证实"
        )
    sessions[0]["9B"]["type"] = "other"
    assert calculate(plan, stages, calendar)["S1"]["verdict"] == "未证实"


def fixture_m4(path, image_url):
    """Fictional 4-source 6-category SQLite dataset exercising real V, R+V image reuse, gates and cycle."""
    source = DesktopStore(path)
    ids = []
    with closing(source._connect()) as db, db:
        for i in range(360):
            rid = f"mock-{i:03}"
            ids.append(rid)
            data = fictional(rid)["payload"]
            cat_idx = i % 6
            data["category_name"] = ["腕表", "箱包", "饰品", "服装", "鞋靴", "配饰"][cat_idx]
            ds = DATASETS[(i // 6) % 4]
            # Image variety: multi-URL, single URL, tiny (<100px), blurry (<10 var), no-image.
            if i % 17 == 0:
                pass  # no image
            elif i % 19 == 0:
                data["image_url"] = image_url + "/tiny.jpg"
            elif i % 23 == 0:
                data["image_url"] = image_url + "/blur.jpg"
            elif ds == "std_sku_products" and i % 3 == 0:
                data["image_urls"] = [image_url + "/photo.jpg", image_url + "/photo2.jpg"]
            else:
                data["image_url"] = image_url + ("/photo2.jpg" if i % 2 else "/photo.jpg")

            # Make some records ambiguous so 4B routes WITH image and V reuses the SAME image!
            if i % 11 == 0:
                data.update(title="星河 Q87", sku_name="Q87", category_name="饰品")
            elif ds == "xbiao_watch_products":
                # Leave dial_color / strap_material missing on half of watch rows so real V fires.
                data.update(
                    title="星海自动机械腕表",
                    series_name="星海",
                    sex="男",
                    movement_type="自动机械",
                    movement_model="AX780",
                    case_diameter_raw="40mm",
                    case_thickness_raw="10mm",
                    case_material="精钢",
                    bezel_material="陶瓷",
                    crystal_material="蓝宝石玻璃",
                    dial_shape="圆形",
                    buckle_type="折叠扣",
                    water_resistance="100米",
                    power_reserve="48小时",
                    functions="日期显示",
                )
                if i % 2 == 0:
                    data.update(dial_color="黑色", bracelet_material="精钢")
            elif ds == "lxa_market_products":
                data.update(
                    title=["星海腕表", "新月手提包", "云石戒指", "云舟外套", "云石运动鞋", "云霞围巾"][cat_idx],
                    material_name="牛皮",
                    size_class_name="小号",
                    size_length="24",
                    size_width="8",
                    size_height="15",
                    series_name="星海",
                )
            elif i % 11:
                data["title"] = [
                    "星海机械腕表 40mm 精钢",
                    "新月皮革包",
                    "云石 18K白金饰品",
                    "云舟棉质服装",
                    "云石皮革鞋",
                    "云霞羊毛配饰",
                ][cat_idx]
                data["properties_map"] = [
                    {"性别": "男", "表径": "40毫米"},
                    {"材质": "牛皮", "年份": "2023", "尺寸": "23×12×8cm"},
                    {"贵金属": "18K白金", "尺寸": "45cm"},
                    {"季节": "秋冬", "材质": "棉"},
                    {"材质": "皮革"},
                    {"材质": "羊毛"},
                ][cat_idx]
            db.execute(
                """INSERT INTO emitted_records (id,run_id,rule_id,rule_name,node_id,dataset_name,
                record_index,payload_json,deliveries_json,emitted_at)
                VALUES(?,'r','rule','name','node',?,?,?,'[]',?)""",
                (rid, ds, i, json.dumps(data, ensure_ascii=False), f"2026-01-01T00:00:{i // 10:02d}Z"),
            )
    return ids


def build_synthetic_m4_bill_fixture(
    *,
    per_item_shared: float = 0.05,
    per_item_model: float = 0.20,
    population: int = 600000,
    scan_interval: int = 43200,
    blocking_s: float = 10.0,
):
    """Build a complete, verifiable synthetic M4 plan/stages/calendar fixture for billing tests."""
    layers = {"fixture": population}
    plan = dict(
        identity=dict(
            protocol="m4_v4.2",
            schema_version="v4.2",
            fixture=False,
            scan_interval=scan_interval,
            rounds=2,
            source_image_versions=True,
            pixel_params=dict(maxModelPixels=200704),
        ),
        eligible=population,
        image_count=int(population * 0.66),
        layers=layers,
        segments={k: dict(count=320 if k == "cycle" else 1000, layers=layers) for k in M4_SIZES},
    )
    types = {
        k: dict(
            q=50.0,
            ok=100,
            n=100,
            failed=0,
            no_response=0,
            missing_usage=0,
            max_input=800,
            max_output=200,
            max_pixels=200704 if k in ("V", "R_image") else 0,
            buckets={"(2,2,4)": dict(q=40.0)},
        )
        for k in ("R_text", "R_image", "T", "V")
    }

    def make_stage(stage_name, *, sh=per_item_shared, mo=per_item_model, unique_n=3072):
        wall_256 = 256 * (sh + mo)
        win = dict(
            kind="steady",
            n=256,
            wall=wall_256,
            gpu_union=256 * mo,
            shared_ops=256 * sh,
            u_shared=256 * sh,
            u_model=256 * mo,
        )
        whole = dict(
            kind="whole",
            n=unique_n,
            wall=unique_n * (sh + mo),
            gpu_union=unique_n * mo,
            shared_ops=unique_n * sh,
            u_shared=unique_n * sh,
            u_model=unique_n * mo,
        )
        return dict(
            complete=True,
            protocol="m4_v4.2",
            sha256=hashlib.sha256(f"{stage_name}-{sh:.4f}-{mo:.4f}".encode()).hexdigest(),
            unique=unique_n,
            good=unique_n,
            active=whole["wall"],
            slow=sh + mo,
            per_item=sh + mo,
            steady=[dict(n=256, seconds_per_item=sh + mo)] * 2,
            batch_windows=[win, win, whole],
            resources={
                "9B": dict(capacities=[8], max_capacity=8, peak_active=8),
                "4B": dict(capacities=[8], max_capacity=8, peak_active=4),
                "image": dict(capacities=[16], max_capacity=16, peak_active=8),
                "block": dict(capacities=[4], max_capacity=4, peak_active=4),
            },
            waits={"detected_to_commit": dict(max=10.0)},
            failed=[],
            debt=dict(n=0),
            timing=Counter(maintenance=1.0, retry=2.0),
            spans=[] if stage_name == "interrupt" else [dict(session="s1", start=6.0, end=6.0 + whole["wall"])],
            gaps=[],
            counts=Counter(examined=100, missing_plan_rows=0, backlog_active=1, redo=1, over_calls=0, payload_image_violations=0),
            layers={"fixture": Counter(n=100, first_n=100, first_R_text=50, first_R_image=50, first_T=100, first_V=60, allocated_s=100 * (sh + mo))},
            visual_funnel=dict(first_attempt=dict(n=100, v_sent=60, unknown_imaged=0, image_from_plan=0, pV=0.6), missing_profile=False),
            visual=dict(ok=60, total=60, max_pixels=200704, v_with_pixels=60, v_missing_pixels=0, max_input=800, max_output=200, truncated=0),
            requests=dict(types=types, gpu_busy_seconds={"4B": 10.0, "9B": 40.0}, overlap=5.0),
            disk=dict(growth=100, wal_peak=50, bundle=100, free=10**9),
        )

    stages = {k: make_stage(k) for k in M4_SIZES}
    for short_k in ("cold", "warm", "c4", "c8", "c16"):
        stages[short_k] = make_stage(short_k, unique_n=32)
    stages["scan"]["scans"] = [dict(s=1.0, F=20.0, n=population), dict(s=1.0 + scan_interval, F=30.0, n=population)]
    stages["cycle"]["controlled"] = {f"t{i}": dict(latency=2.0) for i in range(4)}
    stages["cycle"]["scans"] = [dict(n=319, changes=0), dict(n=320, changes=4)]
    stages["cycle"]["duplicate_notification"] = dict(passed=True, cache_hits=2, new_attempt_calls=0)

    sessions = []
    for key, start in [("s1", 1.0), ("s2", 400010.0)]:
        end = start + 400000.0
        stages["interrupt"]["spans"].append(dict(session=key, primary=f"http://{key}:18200", secondary=f"http://{key}:18201", start=start + 5, end=end - 1))
        card = dict(id=f"a100-{key}", type="A100", start=start, end=end, exclusive=True, service=f"vllm-{key}-direct")
        sessions.append(dict(id=key, ready=start + 1.0, **{"9B": card, "4B": card}))

    def make_isolated_batch(sname, sh, mo, batch_n=256):
        return dict(
            stream=sname,
            lane="both",
            batch_n=batch_n,
            wall_s=batch_n * (sh + mo),
            source_stage=sname,
            source_events_sha256=stages[sname]["sha256"],
            phases=[
                dict(kind="prep", domain="shared", duration_s=batch_n * sh * 0.4, barrier=True),
                dict(kind="T", domain="model", duration_s=batch_n * mo * 0.6, barrier=True),
                dict(kind="vprep", domain="shared", duration_s=batch_n * sh * 0.3, barrier=True),
                dict(kind="V", domain="model", duration_s=batch_n * mo * 0.4, barrier=True),
                dict(kind="commit", domain="shared", duration_s=batch_n * sh * 0.3, barrier=True),
            ],
        )

    dual_pair_evidence = dict(
        endpoints=dict(
            pair_0=dict(primary="http://p0:18200/v1", secondary="http://p0:18201/v1", card_9b="a100-0", card_4b="l4-0"),
            pair_1=dict(primary="http://p1:18200/v1", secondary="http://p1:18201/v1", card_9b="a100-1", card_4b="l4-1"),
        ),
        shared_quota=dict(concurrency_limit=None, blocks_global=4, blocks_per_job=2, writer_slots=1, image_slots=16, rate_limits={}),
        isolated_batches=[
            make_isolated_batch(sname, per_item_shared, per_item_model)
            for sname in ("stock", "daily", "stress", "insert", "burst")
        ],
        shared_contention=dict(
            mode="dual_stream_replay",
            sample_items=512,
            single_stream_shared_s=256 * per_item_shared,
            dual_stream_shared_s=512 * per_item_shared,
            scan_contention_factor=1.0,
            scan_handover_overhead_s=0.0,
            observed_peak_blocks=4,
            observed_peak_writer=1,
            covers_burst=True,
            covers_slow_image=True,
            covers_lock_wait=True,
            covers_scan_and_insert=True,
            evidence_sha256=hashlib.sha256(b"dual-contention-sim").hexdigest(),
        ),
    )

    calendar = dict(
        topology="shared_a100",
        sessions=sessions,
        population=population,
        layers=layers,
        census_source="sim",
        scan_basis="sim",
        backlog_source="sim",
        carry=0,
        clock_error_s=0.01,
        extra_seconds=dict(maintenance=1.0, retry=0.0, blocking=blocking_s, catchup=0.0, close=0.0),
        visual_basis="sim",
        visual_input=500,
        visual_output=150,
        visual_pixels=200704,
        dual_pair_evidence=dual_pair_evidence,
    )
    return plan, stages, calendar, make_stage, make_isolated_batch


def check_m4_schedule_and_budget():
    """Verify §11.3 counterexamples (14s/18s/12s), dynamic pass/fail/unproven verdicts, backcheck & M4 gates."""
    from .bill import calculate

    # 1. Exact §11.3 worked counterexample (direct helper)
    excl = counterexample_two_jobs(shared_quota=False, phase_barrier=True)
    shared = counterexample_two_jobs(shared_quota=True, phase_barrier=True)
    shared_nb = counterexample_two_jobs(shared_quota=True, phase_barrier=False)
    assert excl["scheduled_s"] == 14.0 and excl["serial_s"] == 18.0 and excl["audit"]["ok"]
    assert shared["scheduled_s"] == 18.0 and shared["legacy_flawed_s"] == 12.0 and shared["audit"]["ok"]
    assert shared_nb["scheduled_s"] == 14.0 and shared_nb["audit"]["ok"]

    # 2. Exact §11.4 session interruption formulas
    s_ok = session_interruption_bounds(20, budget=40, startup_l=2, usable_a=10, gap_g=3, redo_j=1)
    assert s_ok["feasible"] and s_ok["count"] == 2 and s_ok["wall"] == 30 and s_ok["max_tolerable_swaps"] == 4
    s_bad = session_interruption_bounds(20, budget=40, startup_l=2, usable_a=5, gap_g=3, redo_j=5)
    assert not s_bad["feasible"] and s_bad["wall"] is None

    # 3. Dynamic M4 budget verification: pass ("达标"/"条件达标"), over ("超线"), unproven ("未证实")
    plan, stages, calendar, make_stage, make_isolated_batch = build_synthetic_m4_bill_fixture()

    # All verifiable gates satisfied -> dynamic PASS ("达标" / "条件达标")!
    cost = calculate(plan, stages, calendar)
    assert cost["S1"]["verdict"] == "达标" and cost["S2"]["verdict"] == "达标"
    assert cost["spec"]["S1"]["verdict"] == "条件达标" and cost["spec"]["S2"]["verdict"] == "条件达标"
    assert cost["spec"]["S1"]["wall"] < cost["S1"]["wall"]

    # Counterexample A: deleting stock.batch_windows MUST yield "未证实" (never pass!)
    no_bw = dict(stages, stock=dict(stages["stock"], batch_windows=[]))
    c_no_bw = calculate(plan, no_bw, calendar)
    assert c_no_bw["S1"]["verdict"] == "未证实" and c_no_bw["spec"]["S1"]["verdict"] == "未证实"

    # Counterexample B: boolean independent_endpoints=True + text basis WITHOUT dual_pair_evidence -> serial & "未证实"
    bool_only = dict(
        calendar,
        dual_pair_evidence=None,
        dual_pair_isolation=dict(independent_endpoints=True, shared_quota_limit=None, basis="trust-me"),
    )
    c_bool = calculate(plan, stages, bool_only)
    assert c_bool["spec"]["S1"]["degraded_to_serial"] and c_bool["spec"]["S1"]["verdict"] == "未证实"
    assert c_bool["spec"]["S2"]["verdict"] == "未证实"
    assert c_bool["spec"]["S1"]["subtotal"] + 1e-6 >= c_bool["S1"]["subtotal"]

    # Counterexample C: shared_quota_limit=1 MUST degrade to serial & yield "未证实" (NEVER "条件达标"!)
    q1_ev = dict(
        calendar["dual_pair_evidence"],
        shared_quota=dict(calendar["dual_pair_evidence"]["shared_quota"], concurrency_limit=1),
    )
    c_q1 = calculate(plan, stages, dict(calendar, dual_pair_evidence=q1_ev))
    assert c_q1["spec"]["S1"]["degraded_to_serial"]
    assert c_q1["spec"]["S1"]["verdict"] == "未证实" and c_q1["spec"]["S2"]["verdict"] == "未证实"

    # Counterexample D: blocking 10 -> 200 (+190s) MUST increase S2.T_scheduled & S1.subtotal by EXACTLY +190s (NOT +380s!)
    cal_b200 = dict(calendar, extra_seconds=dict(calendar["extra_seconds"], blocking=200.0))
    c_b200 = calculate(plan, stages, cal_b200)
    assert abs((c_b200["S2"]["T_scheduled"] - cost["S2"]["T_scheduled"]) - 190.0) < 1e-6
    assert abs((c_b200["spec"]["S2"]["T_scheduled"] - cost["spec"]["S2"]["T_scheduled"]) - 190.0) < 1e-6
    assert abs((c_b200["S1"]["subtotal"] - cost["S1"]["subtotal"]) - 190.0) < 1e-6

    # Counterexample E: slow stock (1.2s/item) -> single card S1 "超线", verified 2-pair still "条件达标"!
    slow_stock = make_stage("stock", sh=0.10, mo=1.10)
    slow_stages = dict(stages, stock=slow_stock)
    slow_iso_batches = [
        dict(
            stream="stock",
            lane="both",
            batch_n=256,
            wall_s=256 * 1.20,
            source_stage="stock",
            source_events_sha256=slow_stock["sha256"],
            phases=[
                dict(kind="prep", domain="shared", duration_s=256 * 0.04, barrier=True),
                dict(kind="T", domain="model", duration_s=256 * 0.66, barrier=True),
                dict(kind="vprep", domain="shared", duration_s=256 * 0.03, barrier=True),
                dict(kind="V", domain="model", duration_s=256 * 0.44, barrier=True),
                dict(kind="commit", domain="shared", duration_s=256 * 0.03, barrier=True),
            ],
        )
        if b["stream"] == "stock"
        else b
        for b in calendar["dual_pair_evidence"]["isolated_batches"]
    ]
    slow_cal = dict(calendar, dual_pair_evidence=dict(calendar["dual_pair_evidence"], isolated_batches=slow_iso_batches))
    c_slow = calculate(plan, slow_stages, slow_cal)
    assert c_slow["S1"]["verdict"] == "超线" and c_slow["S1"]["margin"] < 0
    assert c_slow["spec"]["S1"]["verdict"] == "条件达标" and c_slow["spec"]["S1"]["margin"] > 0

    # Counterexample F: M4 early-scan deviation & scan_interval=60 forbidden -> "未证实"
    dev_stages = dict(stages, scan=dict(stages["scan"], scans=[dict(s=1.0, F=20.0, n=600000), dict(s=30000.0, F=30.0, n=600000, deviation=dict(ref="m3"))]))
    c_dev = calculate(plan, dev_stages, calendar)
    assert c_dev["S2"]["verdict"] == "未证实" and any("禁止沿用 M3 提前开扫特批" in g for g in c_dev["S2"]["evidence_gaps"])


def smoke_m4(args):
    """One-click M4 v4.2 local synthetic loopback: record -> strict offline replay -> segmented bill."""
    from product_intel.replay_bundle import ReplayBundle

    from .__main__ import record
    from .bill import report, test_arithmetic

    test_arithmetic()
    check_m4_schedule_and_budget()
    root = args.work_dir
    if (root / "fixture").exists():
        raise ValueError("Use a fresh smoke directory")
    args.visual = True
    args.fixture = root / "fixture"
    args.arrival_seconds = 0.3
    args.maintenance = 0.12
    args.segments = None
    args.size = [
        f"{key}={n}"
        for key, n in dict(
            cold=8,
            warm=8,
            c4=12,
            c8=12,
            c16=12,
            stock=70,
            daily=20,
            stress=20,
            burst=24,
            insert=300,
            interrupt=70,
            cycle=10,
        ).items()
    ]
    with endpoint([]) as pictures:
        args.fake_ids = fixture_m4(args.fixture, pictures)
        truncations = {fictional("mock-006")["payload"]["title"]: 2, fictional("mock-007")["payload"]["title"]: 3}
        pauses = 0
        for i in range(4):
            with endpoint([503] if not i else ([500] if i == 1 else []), truncations) as model:
                args.primary_url = args.secondary_url = model + "/v1"
                args.session = f"mock-m4-{i}"
                try:
                    record(args)
                except SystemExit as exc:
                    if exc.code != 75:
                        raise
                    pauses += 1
                    continue
                break
    assert pauses == 2, f"Expected 2 pauses (503 + planned interrupt), got {pauses}"
    args.segments = ",".join(M4_SIZES)
    asyncio.run(replay(args))
    # Verify single-segment summary AND full bill recalculation
    bill = report(root, args.calendar, args.profile_json, segments=["stock"])
    assert (root / "segment-stock.json").is_file()
    plan = read(root / "plan.json")
    assert plan["identity"]["protocol"] == "m4_v4.2" and "visual" not in plan["segments"]
    stock = bill["stages"]["stock"]
    assert stock["requests"]["types"]["V"]["ok"] > 0
    assert stock["counts"]["over_calls"] == 0
    assert stock["counts"].get("payload_image_violations", 0) == 0
    assert stock["visual_funnel"]["first_attempt"]["v_sent"] > 0
    assert stock["visual_funnel"]["image_stats"].get("reused", 0) > 0
    # Verify interrupt preserved BOTH the sealed partial part-0001.db and final events.db
    part1 = root / "interrupt" / "0001" / "part-0001.db"
    assert part1.is_file()
    with closing(ReplayBundle.open_readonly(part1, verify=True)) as ro_p1:
        assert ro_p1.manifest["extra"]["partial"] is True and "visual_run" in ro_p1.manifest
    # Verify M4 controlled cycle (0 diff -> 4 diffs -> duplicate notification 0 new calls)
    cycle = bill["stages"]["cycle"]
    assert [(r["n"], r["changes"]) for r in cycle["scans"]] == [(9, 0), (10, 4)]
    assert cycle["duplicate_notification"]["passed"] is True
    assert bill["inputs"]["image_policy"]["baseline_verified"] is True
    # Verify A8, A9, A10 on consistency
    for metric in ("A8", "A9"):
        result = read(root / "consistency" / "0001" / (metric + ".json"))
        assert result["manifest_complete"]
        assert result["comparable_attributes"] >= 30 or result["status"] == "unverifiable"
    assert read(root / "interrupt" / "0001" / "a10.json")["status"] == "pass"
    print("smoke_m4 OK: v4.2 formal V, per-cell funnel, ReplayBundle resume, 4-diff cycle + dup-notify, offline replay, A8/A9/A10, segmented S1/S2")
