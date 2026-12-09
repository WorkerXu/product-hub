---
name: product-hub-dataflow
description: Build, probe, dry-run, quality-check, run, inspect, and schedule general-purpose visual dataflow pipelines in Product Hub using the product-hub MCP tools. Use whenever the user asks to inspect or fetch API/web/file/stock/market data, design full + incremental deduplicated sync workflows, manage tasks in Task Center, inspect/export Data Center records, configure recurring schedules, or manage Product Attribute Center profiles.
---

# Product Hub Dataflow Orchestration

Use the `product-hub` MCP server to probe sources, query stored datasets, or design, verify, persist, execute, and schedule reusable GFlow v1.0 dataflows on the standalone Product Hub Web platform.

## 1. Choose the Right Path by User Intent

Match the workflow depth to what the user actually asked for — never force extra artifacts:

1. **Ad-hoc one-off data check or lookup**
   - To inspect a live HTTP/REST/JSON/JSONP/CSV endpoint once: call `probe_http_api` directly and answer the user.
   - To inspect or export data already stored in Product Hub: call `query_data_records` / `get_data_record` / `export_data_records` directly.
   - **Do NOT** create a saved workflow, run a Task Center job, or create a schedule unless the user asked for a reusable pipeline or recurring sync.

2. **Build or edit a reusable workflow**
   - Probe the real endpoint first (`probe_http_api`, or `recon_page` only when browser rendering is truly required).
   - Check recipes (`list_recipes`, `get_recipe("api_full_sync")` / `get_recipe("api_incremental_sync")`) and node schemas (`describe_node`) when needed.
   - Create or update the graph with `create_workflow` + `upsert_nodes` (note: `upsert_nodes` and `remove_node` enforce optimistic concurrency via workflow `version`; on HTTP 409 conflict, reload with `get_workflow` before re-applying edits).
   - Run `dry_run_workflow` -> inspect failures via `inspect_step` -> run `review_output` until `ok: true`.

3. **Production execution & scheduling (ONLY when requested)**
   - Run `run_workflow_task(ruleId=..., inputs={...})` to persist into Data Center and production cache.
     - For short runs, `waitForCompletion=true` returns final status and `dataCenterRecordsForRun`.
     - For long historical backfills, prefer `waitForCompletion=false` and poll `get_task(runId=...)`.
   - Verify persisted rows with `query_data_records(ruleId=..., datasetName=...)`.
   - Create schedules (`preview_schedule` -> `create_schedule`) **only when the user asks for recurring or scheduled execution**. Pass a deterministic `idempotencyKey` on `create_schedule` so retries never create duplicate schedules.

## 2. Engine Selection: Prefer Non-Browser First

- **Default to `browserMode: "none"`** for REST, JSON, JSONP, CSV, XML, database, file, document, and Python pipelines. Non-browser workflows run on `rt_none` without requiring Chrome, Edge, or CloakBrowser.
- Core non-browser building blocks:
  - `net.http_request` — HTTP GET/POST/PUT requests with `queryParams`, `headers`, JSON/form body, auto JSON parsing, JMESPath extraction.
  - `code.script` (`runtime: "purePython"`) — Python data parsing, normalization, watermark filtering, enrichment, or multi-request pagination using `def run(ctx):`.
  - `data.transform` — state updates (`upsertState`, `appendState`, `setState`) and field projection.
  - `io.cache` — built-in local SQLite persistent cache (enabled by default; leave `profileId: ""`) supporting read-only `checkNew`, post-persist `commitKeys`, and monotonic `advanceWatermark` (plus `get` / `set` / `filterNew`).
  - `control.branch` / `control.loop` / `control.try_catch` — conditional branching (`if_true` / `else`), loops, and error isolation.
  - `output.emit` — idempotent structured persistence into Data Center (`outputTargets: ["local_db"]`, `dedupeKey: "record_key"`) and optional external sinks.
- Switch to `browserMode: "auto"` + `recon_page` / `page.*` / `extract.*` **only** when JavaScript rendering, DOM interaction, or interactive login is genuinely required.

## 3. Dry-Run Side-Effect Isolation Guarantees

`dry_run_workflow` runs with `dryRun=true` and `allowOutputDelivery=false`:

- **Isolated built-in sinks**:
  - `output.emit`: skips Data Center writes and external target deliveries (Kafka/RabbitMQ/Redis Stream/Webhook/local file).
  - `io.cache`: clones local SQLite cache into a temporary per-run DB cleaned up on exit; external `redis` and `memcached` profiles are routed to an isolated ephemeral temp SQLite dry-run cache and NEVER touch live Redis/Memcached.
  - `io.file` write operations (`writeText`, `appendText`, `writeJson`, `writeCsv`, `fromArtifact`): redirected into an isolated temporary sandbox directory (`dryRunSimulated: true`, `blockedSideEffect: "file_write"`) and cleaned up after the run; live disk paths are untouched.
  - `io.database` write operations (`upsertBatch`, `insert`, `upsert`, `update`, `delete`, non-SELECT `execute`): blocked from live databases and return simulated previews (`dryRunSimulated: true`, `blockedSideEffect: "database_write"`).
  - `net.notify` and `system.shell`: blocked from sending live alerts or spawning shell processes; return simulated receipts (`dryRunSimulated: true`, `blockedSideEffect: "net_notify" | "system_shell"`).
- **Unverified arbitrary code (`unverifiedSideEffectNodes`)**:
  - `code.script` (and custom `python_handler` nodes) run user-supplied code whose side effects cannot be statically guaranteed.
  - `dry_run_workflow` reports every executed script node in `unverifiedSideEffectNodes` (with `nodeId`, `slug`, and `reason`) and sets `ctx.dry_run = True` so script code can guard custom external mutations. Keep `code.script` pure (transform/parse/filter only) whenever possible.

## 4. Post-Persist Idempotent Full + Incremental Sync Pattern

Design a single reusable workflow that supports **both** full historical backfill (`syncMode: "full"`) and deduplicated, watermarked incremental sync (`syncMode: "incremental"`) with **zero data loss on DB failure** and **zero duplicates on repeated runs**:

### Recommended `workflow.inputs`
- `syncMode` (`string`, default `"incremental"`): `"full"` or `"incremental"`.
- Target resource params (e.g. `symbol`, `limit`, `startDate`, `endDate`).

### Recommended Node Topology (Post-Persist Commit Order)
1. `flow.start` (`start`, `browserMode: "none"`)
2. `io.cache` (`read_watermark`, `operation: "get"`):
   - `namespace`: `"watermark_{{ $workflow.id }}"`, `key`: `"{{ $input.symbol }}"`, `hashKey`: `false`, `defaultValue`: `""`.
3. `net.http_request` (`fetch_api`):
   - Fetches upstream API with `inheritBrowserSession: false`.
4. `code.script` (`parse_rows`, `runtime: "purePython"`):
   - Normalizes each row into a flat dict with a deterministic composite key (`record_key`, e.g. `f"{symbol}:{trade_date}"`).
   - Computes `latestWatermark` (max date/cursor across parsed rows, falling back to prior watermark).
   - In `"incremental"` mode, optionally filters out rows older than watermark (keep boundary `>=` or `>` as appropriate).
   - Returns `{"items": rows, "count": len(rows), "latestWatermark": latest_wm}`.
5. `io.cache` (`check_new`, `operation: "checkNew"` — **READ-ONLY**, writes 0 keys before persistence!):
   - In incremental mode, checks unseen items against `namespace: "dedup_{{ $workflow.id }}"`, `items: {"$kind": "ref", "path": "parse_rows.items"}`, `itemKeyExpr: "record_key"`.
   - Outputs `freshItems`, `freshCount`, `cachedCount` without mutating cache.
6. `output.emit` (`emit_records`):
   - Both full and incremental share the **same idempotent Data Center persistence path**:
     - `source`: `parse_rows.items` (full) or `check_new.freshItems` (incremental).
     - `datasetName`: clear dataset name (e.g. `"synced_records"`).
     - `dedupeKey`: `"record_key"` — enforces uniqueness on `(rule_id, dataset_name, business_key)` inside a transaction; repeated full runs update/dedup in place with zero duplicate rows.
     - `outputTargets`: `["local_db"]`.
   - If Data Center persistence fails, `output.emit` **immediately fails the step** and downstream cache/watermark commits are skipped (zero silent data loss on retry!).
7. `io.cache` (`commit_keys`, `operation: "commitKeys"` — runs **ONLY AFTER** `output.emit` succeeds!):
   - `namespace`: `"dedup_{{ $workflow.id }}"`, `items`: persisted items (`parse_rows.items` or `check_new.freshItems`), `itemKeyExpr`: `"record_key"`, `ttlSeconds`: `"0"`.
8. `io.cache` (`save_watermark`, `operation: "advanceWatermark"` — **MONOTONIC**, runs **ONLY AFTER** `commit_keys`!):
   - `namespace`: `"watermark_{{ $workflow.id }}"`, `key`: `"{{ $input.symbol }}"`, `hashKey`: `false`, `value`: `{"$kind": "ref", "path": "parse_rows.latestWatermark"}`, `ttlSeconds`: `"0"`.
   - Only updates stored watermark when the candidate value is non-empty and strictly greater than the existing watermark.

### Quality Gate (`review_output`)
- `review_output` checks `run.status == "completed"` **first** and rejects failed/stopped runs even if partial records were emitted.
- For normal runs, assert `minRecords >= 1`, `requiredFields`, and `uniqueBy: "record_key"`.
- For incremental no-change verification runs, assert `minRecords: 0, maxRecords: 0` (per-row field checks are skipped cleanly when 0 rows are returned).

## 5. Exact GFlow Node Config Rules (Avoid Common Mistakes)

- **Expressions**: Reference upstream node outputs directly by node `slug` or `id` — e.g. `{{ fetch_api.json }}`, `{{ parse_rows.items }}`, `{{ check_new.freshItems }}`. **Do NOT use `$node.` prefix.**
  - Inputs: `{{ $input.syncMode }}` (or `ctx.vars["input"]["syncMode"]` in Python).
  - State: `{{ $state.items }}`.
  - Ref binding object (preferred for lists/dicts): `{"$kind": "ref", "path": "check_new.freshItems"}`.
- **`code.script` (`purePython`)**:
  - Set `"runtime": "purePython"` (NOT `"mode"`).
  - `"args"` is a list of `{"key": "...", "value": "..."}` objects.
  - Code MUST define `def run(ctx):` (or `async def run(ctx):`). Access `ctx.args`, `ctx.vars`, `ctx.state`, `ctx.http`, `ctx.dry_run`. Return a JSON-serializable dict or list.
- **`net.http_request`**:
  - `"queryParams"` and `"headers"` are lists of `{"key": "...", "value": "..."}` objects.
  - Set `"inheritBrowserSession": false` for non-browser workflows.
  - Output keys: `status`, `ok`, `url`, `headers`, `text`, `json`, `data`.
- **`io.cache`**:
  - Leave `"profileId": ""` to use the built-in local SQLite cache automatically.
  - Prefer `checkNew` (before `output.emit`) -> `commitKeys` (after `output.emit`) -> `advanceWatermark` (monotonic, after `commitKeys`).
- **`output.emit`**:
  - Use `"source"` (NOT `"items"`), e.g. `{"$kind": "ref", "path": "check_new.freshItems"}`.
  - Always include `"outputTargets": ["local_db"]`, an explicit `"datasetName"`, and `"dedupeKey"` for idempotent persistence.
- **`control.branch`**:
  - Output handles are `"if_true"` and `"else"` (pass via `connectFromHandle`).
- **Schedules (`create_schedule`)**:
  - `cron`: `{"expression": "30 15 * * 1-5", "jitterSec": 0}`
  - `interval`: `{"every": 30, "unit": "minutes", "jitterSec": 0}`
  - `window_interval`: `{"every": 15, "unit": "minutes", "timeWindows": [{"start": "09:30", "end": "15:00"}], "weekdays": [1, 2, 3, 4, 5]}`
  - `once`: `{"runAt": "2026-12-10T09:00:00"}`
  - Convenience aliases `daily` and `weekly` are normalized to `cron`. Pass `idempotencyKey` when retrying schedule creation.

## 6. Configurable Product Attribute Center (属性中心, `pi_*` Tools)

Product Hub includes a fully configurable Product Attribute Center with **zero hardcoded categories or fields**. Every attribute profile, parsing/unit-conversion rule, on-demand image supplement policy, and grouping strategy is stored in `data/product_intel.db` and configured via `pi_*` MCP tools or the 「属性中心」 Web UI.

### Recommended Setup & Governance Flow
1. **Configure Model & Optional Embedding (`pi_get_model_settings` / `pi_update_model_settings`)**
   - Point `defaultModel` at an OpenAI-compatible WeMM-Ecom endpoint (e.g. `tencent/WeMM-Ecom-2B` on vLLM/SGLang). Instruct structured mode (`presence_penalty=0.0`, `enable_thinking=False`) and prefix-cache prompt ordering are applied automatically.
   - Optionally enable `advancedModel` (Thinking/OCR mode: `presence_penalty=2.0`, `repetition_penalty=1.05`, `enable_thinking=True`) and `embeddingModel` (`tencent/WeMM-Embedding` with Matryoshka `dimensions` 64..2048; falls back to lexical char/N-gram/pinyin + alias text search when disabled).
2. **Create a Profile & Attributes (`pi_create_profile`, `pi_upsert_attribute`)**
   - Choose `valueType` per field (`text`, `enum`, `numeric`, `composite`, `identifier`), `imagePolicy` (`never`, `on_missing`, `on_ambiguous`, `always`), and `groupingMode` (`none`, `exact_dict`, `dict_then_llm_full`, `dict_then_recall_llm`).
   - Set `groupingConfig.scopeAttrCode` (e.g. `"brand"`) to isolate child attributes (e.g. `model_no`) per parent group, `strictness: "strict"` to avoid risky fuzzy merges, and `newGroupStatus: "pending"` when new groups need human review.
3. **Interactive Debug & Batch Processing**
   - Call `pi_run_single(profileId=..., text=..., images=[...])` to inspect the 4-step trace (text extraction -> image supplement -> grouping -> discoveries).
   - Call `pi_run_dataset_batch(profileId=..., datasetName=...)` to process existing Data Center records, or drop a `product.extract_and_group` node (non-browser, `requiresPage: false`) into any workflow.
4. **Govern Groups & Adopt Discovered Attributes**
   - Call `pi_list_groups(profileId=..., status="pending")`, `pi_approve_group(groupId=...)`, and `pi_merge_groups(sourceGroupIds=[...], targetGroupId=...)`.
   - Call `pi_list_discoveries(profileId=..., status="open")`, `pi_adopt_discovery(...)`, or `pi_ignore_discovery(...)`.
