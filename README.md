# Product Hub — Standalone Web Dataflow Platform + Codex & Claude Code Plugins

Product Hub is a standalone, general-purpose, Code-First Python dataflow platform with a configurable Product Attribute Center (属性中心), a shared 38-tool Python MCP server (Streamable HTTP `/mcp` + stdio), and native plugins for **Codex** and **Claude Code**.

Built by adapting the core workflow IR, execution kernel, backend storage/scheduler, and visual FlowGram canvas from **GeeFox** under the **GeeFox Dual License (Non-Commercial Source License v1.0)**.

---

## License & Attribution (GeeFox Non-Commercial License v1.0 §3.2)

- Original upstream project: **GeeFox** (Copyright © 2025–2026 GeeFox Contributors).
- Preserved verbatim license files: [LICENSE](./LICENSE) and [LICENSE.zh-CN.md](./LICENSE.zh-CN.md).
- **Non-Commercial Use Only**: This derivative work is governed by the GeeFox Non-Commercial Source License v1.0. Any commercial use requires a separate commercial license from the original GeeFox rights holders.
- **Summary of Modifications (2026-12-09)**:
  1. **Browser Decoupling & Reliability for General-Purpose Data Acquisition** (`actuator/`, `backend/`):
     - Added `NoBrowserProvider` (`kind="none"`) and `workflow_requires_browser()` compiler inspection so `browserMode: "none"` and pure API/Python/Cache/Transform/Output workflows run on headless Linux without Chrome, Edge, or CloakBrowser.
     - Added virtual `rt_none` runtime across Task Center, Scheduler, and `/desktop/tasks/run` dispatch.
     - Enabled built-in SQLite `io.cache` (`builtin.cache` + `prof_local_sqlite_default`) with read-only `checkNew`, post-persist `commitKeys`, and monotonic `advanceWatermark`; added idempotent Data Center `business_key` deduplication on `(rule_id, dataset_name, business_key)` so repeated full runs create zero duplicates and failed DB writes never poison cache state.
     - Added full dry-run side-effect isolation across `output.emit`, `io.cache` (including Redis/Memcached redirected to ephemeral SQLite), `io.file` writes (sandboxed temp dir), `io.database` writes, `net.notify`, and `system.shell`, plus `unverifiedSideEffectNodes` reporting for `code.script`.
  2. **Standalone Web Backend Extensions** (`backend/`, `product_intel/`):
     - Removed Electron sidecar coupling, desktop auto-updater, and built-in LLM ReAct chat proxy (`/api/agent/*`).
     - Added non-browser HTTP/JSON/JSONP/CSV/XML probe endpoint (`POST /desktop/probe/http`), optimistic concurrency (`version` + HTTP 409) on workflow saves, `idempotencyKey` deduplication on schedule creation, and SSE live sync (`GET /desktop/revision`, `GET /desktop/events`).
     - Added configurable Product Attribute Center (`product_intel/`, `/desktop/product-intel/*`, `product.extract_and_group` node).
     - Added post-persist idempotent `api_full_sync` and `api_incremental_sync` blueprints to `protocol/workflow-templates.json`.
  3. **Standalone Web Console** (`web/` → `dist-web/`):
     - Merged `geefox-orchestrator` and `geefox-desktop/src` into a pure Vite + React + Arco Design + FlowGram Web SPA using relative `/api/actuator/*`, `/desktop/*`, and protocol-aware `ws:`/`wss:` paths compatible with HTTPS reverse proxies.
  4. **Reusable Flow Kit & Shared MCP Server** (`flow_kit/`, `mcp-server/`):
     - Extracted non-LLM orchestration modules (`CanvasGraphBuilder`, `quality.py`, `recipes.py`) into `flow_kit/`.
     - Built a 38-tool Python MCP server (`mcp-server/product_hub_mcp/`, Streamable HTTP `/mcp` + stdio) with accurate `ToolAnnotations` across all 7 dataflow tool categories.
  5. **Unified Codex & Claude Code Plugins** (`plugins/shared/`, `plugins/codex/`, `plugins/claude/`):
     - Single source of truth in `plugins/shared/` synced into both plugins via `scripts/sync-plugin-assets.sh`, configurable `PRODUCT_HUB_URL` (`userConfig` + `~/.config/product-hub/config.json` + env), durable root discovery, idempotent install scripts, and 512×512 PNG icons.

---

## Directory Structure

```text
product-hub/
├── LICENSE / LICENSE.zh-CN.md      # Preserved GeeFox Non-Commercial License v1.0
├── pyproject.toml                  # Python environment & pytest config (uv)
├── protocol/                       # GFlow v1.0 schema, node specs, templates (+ full/incremental API recipes)
├── actuator/                       # Browser-optional workflow compiler, kernel, built-in nodes, isolated dry-run
├── backend/                        # Standalone FastAPI server (/desktop/*, /api/actuator/*, SSE, HTTP probe, static SPA)
├── product_intel/                  # Configurable Product Attribute Center (属性中心)
├── flow_kit/                       # Non-LLM CanvasGraphBuilder, output quality reviewer, recipe loader
├── mcp-server/product_hub_mcp/     # Shared 38-tool Python MCP server (HTTP /mcp + stdio)
├── web/                            # Standalone React + FlowGram Web SPA source
├── dist-web/                       # Compiled Web SPA bundle served at /
├── plugins/
│   ├── shared/                     # Single source of truth for SKILL.md and launch-mcp.sh
│   ├── codex/                      # Codex plugin (.codex-plugin/plugin.json, .mcp.json, assets/icon.png, README)
│   └── claude/                     # Claude Code plugin (.claude-plugin/plugin.json, .mcp.json, assets/icon.png, README)
├── .agents/plugins/marketplace.json  # Local Codex marketplace manifest
├── .claude-plugin/marketplace.json   # Local Claude Code marketplace manifest
├── scripts/
│   ├── start-web.sh                # Launch standalone Web server (default http://127.0.0.1:8765)
│   ├── run-mcp.sh                  # Portable stdio MCP launcher
│   ├── sync-plugin-assets.sh       # Sync plugins/shared -> plugins/claude & plugins/codex
│   ├── install-codex-plugin.sh     # Idempotent Codex plugin install (--url supported)
│   └── install-claude-plugin.sh    # Idempotent Claude Code plugin install (--url supported)
└── tests/                          # pytest unit & integration test suite
```

---

## Quick Start

### 1. Setup Environment
```bash
uv sync --extra dev

# Build Web frontend into dist-web/ (required before first run or after editing web/)
pnpm --dir web install && pnpm --dir web run build
```

### 2. Start Standalone Web Server
```bash
./scripts/start-web.sh
# Default: http://127.0.0.1:8765
# Optional overrides: PRODUCT_HUB_HOST, PRODUCT_HUB_PORT, PRODUCT_HUB_DATA_DIR, PRODUCT_HUB_DIST_DIR
```

### 3. Install Codex Plugin (One Command)
```bash
./scripts/install-codex-plugin.sh
# Optional custom/remote backend URL:
./scripts/install-codex-plugin.sh --url https://product-hub.xtmzb127896.space
```

### 4. Install Claude Code Plugin (One Command)
```bash
./scripts/install-claude-plugin.sh
# Optional custom/remote backend URL:
./scripts/install-claude-plugin.sh --url https://product-hub.xtmzb127896.space
```

Or install directly from the GitHub marketplace in Claude Code:
```text
/plugin install product-hub --marketplace WorkerXu/product-hub
```

### Manual Configuration (`PRODUCT_HUB_URL` & `PRODUCT_HUB_ROOT`)

If installing manually (without the install scripts), configure `~/.config/product-hub/config.json` (or set `PRODUCT_HUB_ROOT` / `PRODUCT_HUB_URL` environment variables):

```json
{
  "root": "/opt/product-hub",
  "url": "http://127.0.0.1:8765"
}
```

- **Backend URL precedence**: valid `PRODUCT_HUB_URL` env > `~/.config/product-hub/config.json` `"url"` > `http://127.0.0.1:8765`.
  - In Claude Code, `plugin.json` also exposes `userConfig.product_hub_url`, wired into `PRODUCT_HUB_URL`.
- **Repository root precedence**: valid `PRODUCT_HUB_ROOT` env > `../..` (if it contains `mcp-server/product_hub_mcp`) > `/opt/product-hub` > `~/.config/product-hub/config.json` `"root"` > `~/.config/product-hub/root`.

See [plugins/claude/README.md](./plugins/claude/README.md) and [plugins/codex/README.md](./plugins/codex/README.md) for plugin-specific details.

---

## MCP Tools Exposed (38 Tools)

- **Discovery & Capabilities (5)**: `probe_http_api`, `list_capabilities`, `list_runtimes`, `list_proxies`, `list_output_targets`
- **Shared Modules & Secret Profiles (7)**: `list_shared_modules`, `get_shared_module`, `save_shared_module`, `delete_shared_module`, `list_secret_profiles`, `save_secret_profile`, `delete_secret_profile`
- **Code Flows & Snapshots (8)**: `list_workflows`, `get_workflow`, `create_code_flow`, `update_code_flow`, `dry_run_code_flow`, `list_flow_snapshots`, `rollback_flow_snapshot`, `delete_workflow`
- **Dry-Run & Stage Verification (2)**: `inspect_step`, `review_output`
- **Task Center (4)**: `run_workflow_task`, `list_tasks`, `get_task`, `stop_task`
- **Scheduler (7)**: `preview_schedule`, `list_schedules`, `create_schedule`, `update_schedule`, `toggle_schedule`, `run_schedule_now`, `delete_schedule`
- **Data Center (5)**: `query_data_records`, `get_data_record`, `export_data_records`, `delete_data_records`, `redeliver_data_records`
- **Product Attribute Center (Web Console / REST only)**: profile & attribute management, single-item debug, group/alias governance, open-schema discovery adoption, dataset batch runs, and WeMM model settings are kept strictly in the Web console and `/desktop/product-intel/*` REST APIs (not exposed as MCP tools).

---

## Running Tests & Validation

```bash
./scripts/sync-plugin-assets.sh
uv run --extra dev pytest -v
claude plugin validate --strict plugins/claude
claude plugin validate --strict .
cd web && pnpm run build
```
