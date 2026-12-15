"""Record M3 Step 5 in a private work directory, then rebuild its cost ledger offline."""

import argparse
import asyncio
import fcntl
import os
import shutil
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from product_intel.replay_bundle import ReplayBundle
from product_intel.v4_profile import load_v4_bundle_from_dir
from scripts.verify_m3_cold import LEX

from .driver import Paused, Segment
from .source import ALLOWED_PATH, ALLOWED_SHA, SIZES, allowed, freeze, ids_hash, read, save, sha

LEGACY_REVISION = "348f028243c75e0f3c4217266f1d9cebac94b8ca"


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["run", "plan", "bill", "replay", "smoke"])
    p.add_argument("--work-dir", required=True, type=Path)
    p.add_argument("--m2-release", type=Path)
    p.add_argument("--profile-json", type=Path)
    p.add_argument(
        "--source-image-versions", action="store_true",
        help="Accepted for compatibility. Ordered URLs and cacheRefs are always versioned by the engine.",
    )
    p.add_argument("--allowed-ids", type=Path, default=ALLOWED_PATH)
    p.add_argument("--primary-url", default=os.getenv("M3_PRIMARY_URL", "http://127.0.0.1:18000/v1"))
    p.add_argument("--secondary-url", default=os.getenv("M3_SECONDARY_URL", "http://127.0.0.1:18001/v1"))
    p.add_argument("--session", default=os.getenv("M3_SESSION", "unknown"))
    p.add_argument("--calendar", type=Path)
    p.add_argument("--segments", default=",".join(SIZES), help="Comma-separated stages in execution order")
    p.add_argument("--size", action="append", default=[], metavar="SEGMENT=N")
    p.add_argument("--concurrency", type=int, choices=[4, 8, 16])
    p.add_argument("--rounds", type=int, default=2)
    p.add_argument(
        "--scan-interval", type=float, default=0, help="Target start-to-start seconds; 0 for back-to-back calibration"
    )
    p.add_argument("--arrival-seconds", type=float, default=60)
    p.add_argument("--maintenance", type=float, default=1)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--rerun", action="store_true", help="Start a fresh numbered run of each selected stage")
    mode.add_argument("--repair", action="store_true", help="Extend 348f028 failed jobs and re-record schema-less V")
    mode.add_argument("--scan-start-now", action="store_true", help="Resume scan and start the next round immediately")
    p.add_argument("--deviation-ref", type=str.strip, help="Approval reference for --scan-start-now")
    p.add_argument("--record-db", default="events.db", help="v2 file name inside each segment")
    for key, value in (("engine", "v4"), ("mode", "record"), ("replay-format", "v2"), ("chunk-size", "32")):
        p.add_argument("--" + key, choices=[value], default=value)
    for key in ("use-secondary", "images", "strict-image-faults", "include-chunks"):
        p.add_argument("--" + key, action="store_true", default=True)
    return p


def directory(root, name, rerun):
    base = root / name
    number = max((int(f.name) for f in base.glob("[0-9]*") if f.is_dir()), default=0)
    folder = base / f"{number + 1 if rerun or not number else number:04d}"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def scan_resume_directory(args):
    from .bill import latest

    if args.action != "run" or args.segments != "scan" or not args.scan_start_now or not args.deviation_ref:
        raise ValueError("Use run --segments scan --scan-start-now --deviation-ref <approval>")
    folder = latest(args.work_dir, "scan")
    if not (args.work_dir / "plan.json").is_file() or not folder or args.rounds < 2 or args.scan_interval <= 0:
        raise ValueError("--scan-start-now requires an existing scheduled scan")
    required = ("events.jsonl", "store/product_intel.db", "round-1.json")
    if not all((folder / name).is_file() for name in required) or not read(folder / "round-1.json").get("end"):
        raise ValueError("Resume a scan with a completed first round")
    return folder


def repair_directory(args, name, planned):
    """Publish a numbered copy atomically. The original sealed trial stays auditable."""
    from .bill import events, latest

    base = latest(args.work_dir, name)
    if not base:
        raise ValueError(f"Missing original trial for {name}")
    marker = base / "repair.json"
    if marker.exists():
        if read(marker)["revision"] != args.revision:
            raise ValueError("Resume repair with the same revision")
        return base
    if not (base / "done.json").exists():
        raise ValueError(f"Finish the original {name} trial before repair")
    done = read(base / "done.json")
    if done["events_sha256"] != sha(base / "events.jsonl"):
        raise ValueError(f"Timing digest mismatch in {base}")
    finish = None
    for event in events(base):
        if event["event"] == "finish":
            finish = event
    if not finish:
        raise ValueError(f"Missing final accounting for {name}")
    if name != "visual" and not finish["failed"]:
        return base
    with closing(ReplayBundle.open_readonly(base / args.record_db, verify=True)) as bundle:
        order = [r["id"] for r in planned["records"]]
        if bundle.manifest["expected_record_ids"] != order or bundle.manifest["extra"]["partial"]:
            raise ValueError(f"Unexpected original manifest for {name}")
        config = bundle.manifest["config_digest"]
    target = base.with_name(f"{int(base.name) + 1:04d}")
    with TemporaryDirectory(dir=base.parent, prefix=".repair-") as tmp:
        dest = Path(tmp) / target.name
        dest.mkdir()
        if name != "visual":
            for entry in ("store", "controlled"):
                if (base / entry).is_dir():
                    shutil.copytree(base / entry, dest / entry)
            for entry in (args.record_db, "events.jsonl", "retry.json", "interrupted.json"):
                if (base / entry).is_file():
                    shutil.copyfile(base / entry, dest / entry)
        save(
            dest / "repair.json",
            dict(
                parent=base.name,
                revision=args.revision,
                config=config,
                events_sha256=done["events_sha256"],
                concurrency=done["concurrency"],
            ),
        )
        dest.rename(target)
    return target


def score(folder, args):
    if (folder / "A9.json").exists():
        return
    out = folder / f"cold-{len(list(folder.glob('cold-*'))) + 1:04d}"
    subprocess.run(
        [
            sys.executable,
            "scripts/verify_m3_cold.py",
            "--work-dir",
            str(out),
            "--bundle",
            str(folder / args.record_db),
            "--profile-json",
            str(args.profile_json),
            "--m2-release",
            str(args.m2_release),
        ],
        check=True,
    )
    for metric in ("A8", "A9"):
        save(folder / (metric + ".json"), read(out / (metric + ".json")))


def record(args):
    from .bill import calibrate, report

    root = args.work_dir
    path = root / "plan.json"
    names = args.segments.split(",")
    if not set(names) <= SIZES.keys() or len(set(names)) != len(names):
        raise ValueError(f"Choose unique names from {list(SIZES)}")
    scan_trial = scan_resume_directory(args) if args.scan_start_now or args.deviation_ref is not None else None
    if (
        Path(args.record_db).name != args.record_db
        or not args.record_db.endswith(".db")
        or args.record_db.startswith("part-")
    ):
        raise ValueError("--record-db must be a per-segment .db filename")
    if min(args.arrival_seconds, args.maintenance, args.rounds) <= 0 or args.scan_interval < 0:
        raise ValueError("Intervals and round count must be positive")
    if not args.m2_release:
        raise ValueError("--m2-release required")
    ids = args.fake_ids if args.fixture else allowed(args.allowed_ids)
    if not args.profile_json:
        args.profile_json = root / "profile.json"
        if not args.profile_json.exists() and not args.scan_start_now:
            save(args.profile_json, load_v4_bundle_from_dir(lexicon_dir=LEX))
    identity = dict(
        allowed=ids_hash(ids),
        fixture=bool(args.fixture),
        profile=sha(args.profile_json),
        release=sha(args.m2_release),
        record_db=args.record_db,
        commit=os.getenv("M3_REVISION") or subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        scan_interval=args.scan_interval,
        rounds=args.rounds,
        arrival_seconds=args.arrival_seconds,
        maintenance=args.maintenance,
        source_image_versions=True,
    )
    if not args.fixture:
        identity["allowed_file_sha256"] = ALLOWED_SHA
    args.revision = identity["commit"]
    if args.repair and (args.action != "run" or not path.exists() or "scan" in names):
        raise ValueError("Use run --repair --segments with completed non-scan trials")
    sizes = SIZES.copy()
    for option in args.size:
        key, value = option.split("=")
        if key not in sizes or int(value) < 1 or (key == "consistency" and int(value) != 100):
            raise ValueError("Unknown stage, invalid size or non-100 consistency set")
        sizes[key] = int(value)
    if sizes["cycle"] < 3 or sizes["interrupt"] < 33:
        raise ValueError("cycle needs at least 3 rows, interrupt needs at least 33")
    if path.exists():
        plan = read(path)
        previous = plan["identity"]["commit"]
        legacy = previous in (LEGACY_REVISION, LEGACY_REVISION[:7])
        if args.repair and not legacy:
            raise ValueError("Repair requires the original 348f028 plan")
        if legacy and (args.repair or args.scan_start_now):
            # 348f028 predates source_image_versions. Keep the executor in args.revision.
            del identity["source_image_versions"]
            identity["commit"] = previous
        if plan["identity"] != identity or sha(path) != (root / "plan.sha256").read_text().strip():
            raise ValueError("Frozen plan, code or configuration changed. Use a fresh work directory.")
        for option in args.size:
            key, value = option.split("=")
            if int(value) != plan["segments"][key]["count"]:
                raise ValueError("Use a fresh work directory for a new sample")
    else:
        plan = freeze(root, ids, read(args.profile_json), sizes, identity, args.fixture)
        (root / "plan.sha256").write_text(sha(path) + "\n")
    print("plan", path, sha(path), flush=True)
    for name, segment in plan["segments"].items():
        print(name, segment["count"], segment["order_sha256"], flush=True)
    if args.action == "plan":
        return
    for name in names:
        if args.repair:
            folder = repair_directory(args, name, plan["segments"][name])
        else:
            folder = scan_trial or directory(root, name, args.rerun)
        done = folder / "done.json"
        if not done.exists():
            n = args.concurrency or 8
            if name in ("c4", "c8", "c16"):
                n = int(name[1:])
            elif name not in ("cold", "warm"):
                n = calibrate(root, args.concurrency)
            if args.repair and n != read(folder / "repair.json")["concurrency"]:
                raise ValueError(f"Frozen concurrency differs for {name}")
            print(f"record {name} n={n} {folder}", flush=True)
            segment = Segment(name, plan["segments"][name], folder, args, ids, n)
            try:
                asyncio.run(segment.run())
            except Paused as exc:
                print(f"PAUSED {name}: {exc}. Restore endpoints and rerun without --rerun.", flush=True)
                report(root, args.calendar, args.profile_json)
                raise SystemExit(75) from exc
            save(done, dict(concurrency=n, revision=args.revision, events_sha256=sha(folder / "events.jsonl")))
        if name == "consistency":
            score(folder, args)
    report(root, args.calendar, args.profile_json)


def main():
    cli = parser()
    args = cli.parse_args()
    if args.action != "run" and (args.scan_start_now or args.deviation_ref is not None):
        cli.error("--scan-start-now and --deviation-ref require run")
    args.fixture = None
    os.umask(0o077)
    root = args.work_dir.resolve()
    args.work_dir = root
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "smoke":
            from .smoke import smoke

            smoke(args)
        elif args.action == "bill":
            from .bill import report

            report(root, args.calendar, args.profile_json)
        elif args.action == "replay":
            from .offline import replay

            asyncio.run(replay(args))
        else:
            record(args)


if __name__ == "__main__":
    main()
