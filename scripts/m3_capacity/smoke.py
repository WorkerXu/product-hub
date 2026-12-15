"""Fictional SQLite source, local photo server and loopback OpenAI-compatible endpoints."""

import asyncio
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
from .source import DATASETS, SIZES, read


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
            ImageDraw.Draw(pic).ellipse((32, 32, 480, 480), fill="navy")
            pic.save(data, format="JPEG")
            server.photo = data.getvalue()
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
