---
name: product-hub-dataflow
description: Build, probe, dry-run, quality-check, run, inspect, and schedule code-first and visual dataflow pipelines in Product Hub using the product-hub MCP tools. Use whenever the user asks to inspect or fetch API/web/file/stock/market data, design full + incremental deduplicated sync workflows, manage shared Python modules and encrypted secret profiles, manage tasks in Task Center, inspect/export Data Center records, or configure recurring schedules.
---

# Product Hub Dataflow Orchestration

Use the `product-hub` MCP server to probe sources, query stored datasets, or design, verify, persist, execute, and schedule reusable dataflows on the standalone Product Hub Web platform.

## 1. Choose the Right Path by User Intent

Match the workflow depth to what the user actually asked for — never force extra artifacts:

1. **Ad-hoc one-off data check or lookup**
   - To inspect a live HTTP/REST/JSON/JSONP/CSV endpoint once: call `probe_http_api` directly and answer the user.
   - To inspect or export data already stored in Product Hub: call `query_data_records` / `get_data_record` / `export_data_records` directly.
   - **Do NOT** create a saved workflow, run a Task Center job, or create a schedule unless the user asked for a reusable pipeline or recurring sync.

2. **Reusable API / Sync / Cleaning / ETL Pipeline -> DEFAULT to Code Flow**
   - Probe the real endpoint first (`probe_http_api`).
   - Put reusable API clients, signing/AES decryption, pagination helpers, and record normalizers into a **Shared Python Module** (`save_shared_module`), imported in Code Flows via `from shared.<module> import ...`.
   - Store API tokens/keys in **Encrypted Secret Profiles** (`save_secret_profile`), accessed inside Code Flows via `ctx.secrets.get("<profile>")`. Raw secret values are encrypted at rest, NEVER returned by REST/MCP, and automatically redacted from logs/traces/errors.
   - Create or update a first-class **Code Flow** (`create_code_flow` / `update_code_flow`, `flowKind: "code"`). Every save creates an immutable version snapshot (`list_flow_snapshots` / `rollback_flow_snapshot`).
   - Run `dry_run_code_flow` -> inspect stages via `inspect_step` -> run `review_output` until `ok: true`.

3. **Browser RPA / DOM Scraping / Interactive Login / Human Takeover -> Use Visual Graph Flow**
   - Reserve visual Graph Flows (`create_workflow` + `upsert_nodes` with `browserMode: "auto"` / `"always"`) for pipelines that genuinely need Playwright browser rendering, DOM extraction (`extract.structured`), page interaction, or `control.human_checkpoint` human takeover.
   - Note: `upsert_nodes`, `remove_node`, and `update_code_flow` enforce optimistic concurrency via `expectedVersion` (HTTP 409 on conflict -> reload with `get_workflow` first).

4. **Production execution & scheduling (ONLY when requested)**
   - Run `run_workflow_task(ruleId=..., inputs={...})` to persist into Data Center and production cache.
     - For short runs, `waitForCompletion=true` returns final status, stages, and `dataCenterRecordsForRun`.
     - For long historical backfills, prefer `waitForCompletion=false` and poll `get_task(runId=...)`.
   - Verify persisted rows with `query_data_records(ruleId=..., datasetName=...)`.
   - Create schedules (`preview_schedule` -> `create_schedule`) **only when the user asks for recurring or scheduled execution**. Pass a deterministic `idempotencyKey` on `create_schedule` so retries never create duplicate schedules.

## 2. First-Class Code Flow Platform SDK (`ctx.*`)

Code Flows run in an isolated child Python subprocess (never blocking the server event loop) with hard wall-clock timeouts (`timeoutSeconds`) and communicate with host capabilities over an authenticated loopback RPC bridge.

Entry code must define a top-level `def run(ctx):` (or `async def run(ctx):`):

- **Metadata**: `ctx.inputs`, `ctx.dry_run`, `ctx.run_id`, `ctx.flow_id`, `ctx.mode`
- **Encrypted Secrets**: `creds = ctx.secrets.get("my_api")`
  - Declare the profile in `requiredSecrets: ["my_api"]` so unauthorized profiles are blocked.
  - All returned secret strings are automatically registered with the log/trace/error redactor.
- **Observable Stages**:
  ```python
  with ctx.stage("sync_items", "同步商品") as st:
      res = ctx.emit("my_dataset", items, business_key="record_key", mode=mode)
      st.metric("inserted", res["inserted"])
  ```
  Each stage records `status` (`running` / `completed` / `failed` / `skipped`), `durationMs`, `metrics`, `datasets`, `logs`, and `error`, and streams live updates over SSE.
- **Structured Logging**: `ctx.log("fetched page", level="info", page=1, count=50)` (auto-redacted).
- **HTTP Client**: `ctx.http.get(url, params=..., headers=..., timeout=30, retries=2)` / `.post(...)` / `.client(...)` with request counters (`ctx.http.stats`) and optional proxy profile resolution.
- **Persistent KV & Checkpoints** (isolated overlay during `dry_run=True`):
  - `ctx.kv.get(namespace, key, default=None)` / `ctx.kv.set(namespace, key, value, ttl_seconds=None)`
  - `ctx.checkpoint.get(name, default=None, namespace=None)` / `ctx.checkpoint.set(name, value, namespace=None)`
- **Deduplication** (isolated overlay during `dry_run=True`):
  - `ctx.dedupe.check_new(namespace, keys)` / `ctx.dedupe.commit(namespace, keys)`
- **Atomic Data Center Emit (`ctx.emit`)**:
  ```python
  ctx.emit(
      dataset="lxa_market_products",
      items=batch_items,
      business_key="record_key",  # field path or callable
      mode="incremental",         # "full" | "incremental"
      dedupe_namespace="dataset:lxa_market_products",  # defaults to f"dataset:{dataset}"
  )
  ```
  - Uses **dataset-scoped deduplication** (`dedupScope="dataset"`): multiple Code Flows writing to the same `dataset` with the same `business_key` share ONE dedup namespace and never create duplicate business rows across `rule_id`s.
  - Strictly enforces **post-persist commit**: in `incremental` mode it checks unseen keys read-only -> persists fresh items idempotently to Data Center -> commits dedupe keys **ONLY AFTER** persistence succeeds.
  - In `dry_run=True`, never writes to Data Center or real dedupe cache and returns simulated counts + preview sample.
- **Managed Node Proxies** (run on host over RPC so raw DB/LLM/OCR/file credentials never enter the worker):
  - `ctx.db.query(sql, params=None, profile=None)` / `ctx.db.upsert_batch(table, rows, conflict_keys, profile=None)`
  - `ctx.llm.complete(prompt, system=None, json_mode=False, temperature=None, model=None, profile=None)`
  - `ctx.ocr.recognize(image_bytes_or_b64, language=None, profile=None)`
  - `ctx.file.read_text(rel_path, profile=None)` / `ctx.file.write_text(rel_path, content, profile=None)`
- **Upstream Auto-Trigger**: Set `dependsOn: ["wf_upstream"]` and `autoTriggerOnUpstream: true` on a downstream Code Flow to enqueue it automatically whenever the upstream rule succeeds on a non-dry-run execution (with cycle protection).

## 3. Recommended Full + Incremental Code Flow Pattern

1. Put API signing, decryption, retry/rate-limit handling, and record normalization into a shared module (`save_shared_module("my_client", ...)`).
2. Store API credentials in a secret profile (`save_secret_profile("my_api", fields={...})`) and declare `requiredSecrets: ["my_api"]`.
3. Split work into explicit `ctx.stage(...)` blocks so partial failures show exact stage status and row counts.
4. For multi-batch/paginated pipelines, call `ctx.emit(dataset, batch, business_key="record_key", mode=mode)` **per batch** and call `ctx.checkpoint.set(...)` **only after** `ctx.emit` succeeds — guaranteeing zero data loss and zero duplicate rows across mid-run failures and retries.
5. Verify with `dry_run_code_flow` -> `inspect_step` -> `review_output` (`minRecords >= 1` on data runs; `minRecords: 0, maxRecords: 0` on incremental no-change runs).

## 4. Dry-Run Side-Effect Isolation Guarantees

- **Code Flows (`dry_run_code_flow`)**:
  - `ctx.emit` does not write to Data Center, does not trigger Product Intel ingestion, and does not commit real dedupe keys.
  - `ctx.kv.set`, `ctx.checkpoint.set`, and `ctx.dedupe.commit` write only to an ephemeral per-run in-memory overlay (reads still inspect real persisted state read-only).
  - `ctx.db.upsert_batch` and write SQL are blocked with simulated previews; `ctx.file.write_text` writes to a temporary sandbox cleaned up on exit.
- **Visual Graph Flows (`dry_run_workflow`)**:
  - `output.emit`, `io.cache`, `io.file` writes, `io.database` writes, `net.notify`, and `system.shell` are isolated/blocked identically, and `code.script` (`purePython`) runs in an isolated subprocess with `ctx.dry_run = True`.

## 5. Exact Visual Graph Flow Rules (When Using Graph Flows)

- **Expressions**: Reference upstream node outputs directly by node `slug` or `id` — e.g. `{{ fetch_api.json }}`, `{{ check_new.freshItems }}`. **Do NOT use `$node.` prefix.**
  - Inputs: `{{ $input.syncMode }}`; State: `{{ $state.items }}`; Ref binding: `{"$kind": "ref", "path": "check_new.freshItems"}`.
- **`code.script`**: `"runtime": "purePython"` (runs in isolated subprocess) or `"browserJs"` / `"playwrightPython"`; `"args"` is a list of `{"key": "...", "value": "..."}`.
- **`output.emit`**: Use `"source"` (NOT `"items"`), `"outputTargets": ["local_db"]`, explicit `"datasetName"`, and `"dedupeKey"`.
- **`control.branch`**: Output handles are `"if_true"` and `"else"`.
- **Schedules (`create_schedule`)**:
  - `cron`: `{"expression": "30 15 * * 1-5", "jitterSec": 0}`
  - `interval`: `{"every": 30, "unit": "minutes", "jitterSec": 0}`
  - `window_interval`: `{"every": 15, "unit": "minutes", "timeWindows": [{"start": "09:30", "end": "15:00"}], "weekdays": [1, 2, 3, 4, 5]}`
  - `once`: `{"runAt": "2026-12-10T09:00:00"}`
  - Convenience aliases `daily` and `weekly` are normalized to `cron`. Pass `idempotencyKey` when retrying schedule creation.

## 6. Product Attribute Center Scope

Attribute profiles, field definitions, single-item testing, group governance, discovery adoption, dataset batch runs, and WeMM model settings are managed in the Product Hub Web console («属性中心» and «设置 → 模型服务») rather than via MCP tools.
