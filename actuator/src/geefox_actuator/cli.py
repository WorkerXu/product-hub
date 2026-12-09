"""CLI entrypoint for GeeFox Actuator (`geefox-actuator`)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import uvicorn

from geefox_actuator.engine.compiler import compile_workflow
from geefox_actuator.engine.kernel import ActuatorRunner
from geefox_actuator.models.ir import GFlowWorkflow
from geefox_actuator.server.app import create_actuator_app


def _cmd_serve(args: argparse.Namespace) -> int:
    app = create_actuator_app(artifact_dir=args.artifact_dir)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    raw = json.loads(Path(args.workflow).read_text(encoding="utf-8"))
    wf = GFlowWorkflow.model_validate(raw)
    compiled = compile_workflow(wf)
    print(json.dumps({
        "valid": compiled.entry_node_id is not None,
        "entryNodeId": compiled.entry_node_id,
        "nodes": len(wf.nodes),
        "edges": len(wf.edges),
        "warnings": compiled.warnings,
    }, ensure_ascii=False, indent=2))
    return 0 if compiled.entry_node_id else 1


async def _async_run(args: argparse.Namespace) -> int:
    raw = json.loads(Path(args.workflow).read_text(encoding="utf-8"))
    inputs = json.loads(args.inputs) if args.inputs else {}
    runner = ActuatorRunner(
        headless=not args.headful,
        artifact_dir=args.artifact_dir,
    )
    result = await runner.run(raw, inputs=inputs)
    out_json = json.dumps(result.model_dump(), ensure_ascii=False, indent=2, default=str)
    if args.output:
        Path(args.output).write_text(out_json, encoding="utf-8")
        print(f"[geefox-actuator] Status={result.status} Duration={result.durationMs}ms Saved={args.output}")
    else:
        print(out_json)
    return 0 if result.status == "completed" else 1


def main() -> None:
    parser = argparse.ArgumentParser(prog="geefox-actuator", description="GeeFox Core Playwright Actuator")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="Start interactive HTTP + WebSocket Actuator server")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8765)
    p_serve.add_argument("--artifact-dir", default="artifacts")

    p_run = sub.add_parser("run", help="Execute a GFlow v1 JSON workflow")
    p_run.add_argument("workflow", help="Path to workflow JSON file")
    p_run.add_argument("-i", "--inputs", default="", help="JSON object string of workflow $input values")
    p_run.add_argument("-o", "--output", default="", help="Write full run result JSON to file")
    p_run.add_argument("--headful", action="store_true", help="Launch visible browser window")
    p_run.add_argument("--artifact-dir", default="artifacts")

    p_val = sub.add_parser("validate", help="Validate a GFlow v1 JSON workflow")
    p_val.add_argument("workflow", help="Path to workflow JSON file")

    args = parser.parse_args()
    if args.command == "serve":
        sys.exit(_cmd_serve(args))
    if args.command == "validate":
        sys.exit(_cmd_validate(args))
    if args.command == "run":
        sys.exit(asyncio.run(_async_run(args)))


if __name__ == "__main__":
    main()
