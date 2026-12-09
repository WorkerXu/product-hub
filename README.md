# Product Hub — Standalone Web Dataflow Platform + Codex & Claude Code Plugins

Product Hub is a standalone, general-purpose, browser-optional visual dataflow platform with a shared Python stdio MCP server and native plugins for **Codex** and **Claude Code**.

Built by adapting the core workflow IR, execution kernel, backend storage/scheduler, and visual FlowGram canvas from **GeeFox** under the **GeeFox Dual License (Non-Commercial Source License v1.0)**.

---

## License & Attribution (GeeFox Non-Commercial License v1.0 §3.2)

- Original upstream project: **GeeFox** (Copyright © 2025–2026 GeeFox Contributors).
- Preserved verbatim license files: [LICENSE](./LICENSE) and [LICENSE.zh-CN.md](./LICENSE.zh-CN.md).
- **Non-Commercial Use Only**: This derivative work is governed by the GeeFox Non-Commercial Source License v1.0. Any commercial use requires a separate commercial license from the original GeeFox rights holders.
- **Summary of Modifications (2026-12-09)**:
  1. **Browser Decoupling for General-Purpose Data Acquisition** (`actuator/`, `backend/`):
     - Added `NoBrowserProvider` (`kind="none"`) and `workflow_requires_browser()` compiler inspection so `browserMode: "none"` and pure API/Python/Cache/Transform/Output workflows run on headless Linux without Chrome, Edge, or CloakBrowser.
     - Added virtual `rt_none` runtime across Task Center, Scheduler, and `/desktop/tasks/run` dispatch.
     - Enabled built-in SQLite `io.cache` (`builtin.cache` + `prof_local_sqlite_default`) out of the box, added WAL-safe per-run isolated dry-run SQLite cache cloning so dry-runs never pollute production cache state, added `dedupeKey` support in `output.emit`, fixed `wait.until` delay mode to avoid browser startup, and fixed `net.http_request` so empty `queryParams` preserves inline URL query strings.
  2. **Standalone Web Backend Extensions** (`backend/`):
     - Removed Electron sidecar coupling, desktop auto-updater, and built-in LLM ReAct chat proxy (`/api/agent/*`).
     - Added non-browser HTTP/JSON/JSONP/CSV/XML probe endpoint (`POST /desktop/probe/http` in `backend/http_probe.py`).
     - Added thread-safe monotonic revision counter & SSE change broadcaster (`GET /desktop/revision`, `GET /desktop/events` in `backend/events.py`) for live Web UI synchronization when external MCP agents mutate rules, tasks, schedules, or Data Center records.
     - Added `api_full_sync` and `api_incremental_sync` general-purpose API blueprints to `protocol/workflow-templates.json`.
  3. **Standalone Web Console** (`web/` → `dist-web/`):
     - Merged `geefox-orchestrator` and `geefox-desktop/src` into a pure Vite + React + Arco Design + FlowGram Web SPA.
     - Stripped built-in `AgentCopilotPanel`, Agent LLM settings tab, `/api/agent/*` polling, Electron window controls, updater dialogs, and `desktopBridge` dependencies.
     - Wired SSE live sync (`/api/actuator/desktop/events`) into rules, tasks, schedules, and Data Center views without overwriting unsaved canvas edits.
  4. **Reusable Flow Kit & Shared MCP Server** (`flow_kit/`, `mcp-server/`):
     - Extracted non-LLM orchestration modules (`CanvasGraphBuilder`, `quality.py`, `recipes.py`) into `flow_kit/`.
     - Built a 40-tool Python stdio MCP server (`mcp-server/product_hub_mcp/`) exposing Discovery/Probing, Catalog/Environment, Workflow Management, Dry-Run/Quality Review, Task Center, Scheduler, and Data Center operations.
  5. **Codex & Claude Code Plugins** (`plugins/codex/`, `plugins/claude/`, `.agents/plugins/marketplace.json`, `.claude-plugin/marketplace.json`):
     - Packaged both plugins with portable MCP launchers (`launch-mcp.sh`), install helper scripts, and the distilled `product-hub-dataflow` skill.

---

## Directory Structure

```text
product-hub/
├── LICENSE / LICENSE.zh-CN.md      # Preserved GeeFox Non-Commercial License v1.0
├── pyproject.toml                  # Python environment & pytest config (uv)
├── protocol/                       # GFlow v1.0 schema, node specs, templates (+ full/incremental API recipes)
├── actuator/                       # Browser-optional workflow compiler, kernel, built-in nodes, SQLite cache
├── backend/                        # Standalone FastAPI server (/desktop/*, /api/actuator/*, SSE, HTTP probe, static SPA)
├── flow_kit/                       # Non-LLM CanvasGraphBuilder, output quality reviewer, recipe loader
├── mcp-server/product_hub_mcp/     # Shared 40-tool Python stdio MCP server
├── web/                            # Standalone React + FlowGram Web SPA source
├── dist-web/                       # Compiled Web SPA bundle served at /
├── plugins/
│   ├── codex/                      # Codex plugin (.codex-plugin/plugin.json, .mcp.json, skill, launcher)
│   └── claude/                     # Claude Code plugin (.claude-plugin/plugin.json, .mcp.json, skill, launcher)
├── .agents/plugins/marketplace.json  # Local Codex marketplace manifest
├── .claude-plugin/marketplace.json   # Local Claude Code marketplace manifest
├── scripts/
│   ├── start-web.sh                # Launch standalone Web server (default http://127.0.0.1:8765)
│   ├── run-mcp.sh                  # Portable stdio MCP launcher
│   ├── install-codex-plugin.sh     # Non-destructive Codex marketplace & plugin install
│   └── install-claude-plugin.sh    # Non-destructive Claude Code marketplace & plugin install
└── tests/                          # pytest unit & integration test suite
```

---

## Quick Start

### 1. Setup Environment
```bash
uv sync --extra dev

# Optional: rebuild Web frontend (pre-built in dist-web/)
cd web && pnpm install && pnpm run build && cd ..
```

### 2. Start Standalone Web Server
```bash
./scripts/start-web.sh
# Default: http://127.0.0.1:8765
# Optional overrides: PRODUCT_HUB_HOST, PRODUCT_HUB_PORT, PRODUCT_HUB_DATA_DIR, PRODUCT_HUB_DIST_DIR
```

### 3. Install Codex Plugin
```bash
./scripts/install-codex-plugin.sh
# Equivalent manual commands:
# codex plugin marketplace add /abs/path/to/product-hub
# codex plugin add product-hub@product-hub-local
```

### 4. Install or Load Claude Code Plugin
```bash
./scripts/install-claude-plugin.sh
# Or validate / load directly without marketplace install:
claude plugin validate plugins/claude
claude --plugin-dir plugins/claude
```

Point either plugin to a custom server port anytime by setting `PRODUCT_HUB_URL=http://127.0.0.1:<port>`.

---

## MCP Tools Exposed (40 Tools)

- **Discovery & Probing**: `probe_http_api`, `recon_page`, `inspect_dom`, `inspect_api`, `test_locator`
- **Catalog & Environment**: `list_node_specs`, `describe_node`, `list_recipes`, `get_recipe`, `list_runtimes`, `list_proxies`, `list_output_targets`
- **Workflow Management (流程管理)**: `list_workflows`, `get_workflow`, `create_workflow`, `save_workflow`, `upsert_nodes`, `remove_node`, `delete_workflow`
- **Dry-Run & Quality Review**: `dry_run_workflow`, `inspect_step`, `review_output`
- **Task Center (任务中心)**: `run_workflow_task`, `list_tasks`, `get_task`, `pause_task`, `resume_task`, `stop_task`
- **Scheduler (计划任务)**: `preview_schedule`, `list_schedules`, `create_schedule`, `update_schedule`, `toggle_schedule`, `run_schedule_now`, `delete_schedule`
- **Data Center (数据中心)**: `query_data_records`, `get_data_record`, `export_data_records`, `delete_data_records`, `redeliver_data_records`

---

## Running Tests

```bash
PYTHONPATH=. .venv/bin/pytest -v
claude plugin validate --strict plugins/claude
cd web && pnpm run build
```
