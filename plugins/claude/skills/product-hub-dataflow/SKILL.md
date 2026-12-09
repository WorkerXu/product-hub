---
name: product-hub-dataflow
description: Build, probe, dry-run, quality-check, run, inspect, and schedule general-purpose visual dataflow pipelines in Product Hub using the product-hub MCP tools. Use whenever the user asks to fetch API/web/file/stock/market data, design full + incremental deduplicated sync workflows, manage tasks in Task Center, inspect/export Data Center records, or configure recurring schedules.
---

# Product Hub Dataflow Orchestration

Use the `product-hub` MCP server to design, verify, persist, execute, and schedule reusable GFlow v1.0 dataflows on the standalone Product Hub Web platform.

## 1. Engine Selection: Prefer Non-Browser First

- **Default to `browserMode: "none"`** for REST, JSON, JSONP, CSV, XML, database, file, document, and Python pipelines. Non-browser workflows run on `rt_none` without requiring Chrome/Edge/CloakBrowser.
- Core non-browser building blocks:
  - `net.http_request` — HTTP GET/POST/PUT requests with `queryParams`, `headers`, JSON/form body, auto JSON parsing, JMESPath extraction.
  - `code.script` (`runtime: "purePython"`) — Python data parsing, normalization, watermark filtering, enrichment, or multi-request pagination using `def run(ctx):`.
  - `data.transform` — state updates (`upsertState`, `appendState`, `setState`) and field projection.
  - `io.cache` — built-in local SQLite persistent cache (enabled by default; leave `profileId: ""`) for deduplication (`filterNew`) and cursor/watermark storage (`get` / `set`).
  - `control.branch` / `control.loop` / `control.try_catch` — conditional branching (`if_true` / `else`), loops, and error isolation.
  - `output.emit` — persist structured rows into Data Center (`outputTargets: ["local_db"]`) and optional external sinks.
- Switch to `browserMode: "auto"` + `recon_page` / `page.*` / `extract.*` **only** when JavaScript rendering, DOM interaction, or interactive login is genuinely required.

## 2. Standard Workflow Discipline (Never Skip Steps)

Follow this sequence end-to-end:

1. **Probe the data source first**
   - Call `probe_http_api` on the target endpoint before designing any node. Inspect HTTP status, response format, `detectedListPaths`, `fields`, `sampleRecords`, and `paginationHints`.
   - Never guess JSON field paths or date formats.
2. **Check recipes and node schemas**
   - Call `list_recipes` / `get_recipe("api_full_sync")` or `get_recipe("api_incremental_sync")` for reference structure.
   - Call `describe_node(nodeType)` whenever unsure about parameter keys or allowed enum values.
3. **Create and build the graph**
   - Call `create_workflow(name=..., description=..., browserMode="none", inputs=[...], stateSchema=[...])`.
   - Call `upsert_nodes(ruleId=..., nodes=[...])` so `CanvasGraphBuilder` validates every node, checks container scoping, wires edges cleanly, and calculates visual coordinates for the Web canvas.
4. **Dry-run safely**
   - Call `dry_run_workflow(ruleId=..., inputs={...})`. Dry-runs set `allowOutputDelivery=False` and clone SQLite `io.cache` into an isolated temporary DB, so they **never pollute Data Center or production cache state**.
   - If any step fails or produces unexpected data, call `inspect_step(runId=..., nodeIdOrSlug=...)` and fix the node via `upsert_nodes`.
5. **Run explicit output quality verification**
   - Call `review_output(runId=..., decision="accept", reason=..., checks=[...])` with concrete `OutputCheck` assertions:
     - `source: "dataset"`, `name: "<datasetName>"`
     - `minRecords` (e.g. `>= 1`)
     - `requiredFields` (key business columns)
     - `uniqueBy` (record primary key or composite key field, e.g. `record_key` or `trade_date`)
   - Only proceed to Task Center after `review_output` returns `ok: true`.
6. **Execute in Task Center**
   - Call `run_workflow_task(ruleId=..., inputs={...}, waitForCompletion=True)` to run persistently.
   - Verify `status == "completed"` and inspect `dataCenterRecordsForRun`.
7. **Verify Data Center persistence**
   - Call `query_data_records(ruleId=..., datasetName=...)` (and `runId=...` per run) to confirm real rows landed cleanly with no duplicates.
8. **Schedule recurring sync (when requested)**
   - Call `preview_schedule(...)` to verify upcoming trigger times, then `create_schedule(ruleId=..., mode=..., config=..., inputs={"syncMode": "incremental", ...})`.

## 3. Full vs. Incremental Sync Design Pattern

Design a single reusable workflow that cleanly supports **both** full historical backfill (`syncMode: "full"`) and deduplicated/watermarked incremental sync (`syncMode: "incremental"`):

### Recommended `workflow.inputs`
- `syncMode` (`string`, default `"incremental"`): `"full"` or `"incremental"`.
- Target resource params (e.g. `symbol`, `secid`, `limit`, `startDate`, `endDate`, `fullLimit`, `incrementalLimit`).

### Recommended Node Topology (Linear & Easy to Debug)
1. `flow.start` (`start`)
2. `io.cache` (`read_watermark`, `operation: "get"`):
   - `namespace`: `"<domain>_watermark"`
   - `key`: `"{{ $input.symbol }}"` (or `"{{ $workflow.id }}:{{ $input.symbol }}"`)
   - `hashKey`: `false`
   - Reads the last persisted high-watermark (e.g. latest `trade_date` / `updated_at` / cursor ID). Returns `{found, value}`.
3. `code.script` (`plan_request`, `runtime: "purePython"`):
   - Computes request parameters (`beg`, `end`, `lmt`, `effectiveSyncMode`, `watermark`) from `ctx.vars["input"]` and `ctx.vars["read_watermark"]`.
   - In `"full"` mode: ignores watermark (or uses `startDate` / `fullLimit`).
   - In `"incremental"` mode: uses watermark (if present) or recent window (`incrementalLimit`) so only recent/new records need fetching.
4. `net.http_request` (`fetch_api`):
   - Fetches the API endpoint using `{{ plan_request.url }}` or parameterized `queryParams` (`[{"key": "...", "value": "{{ plan_request.lmt }}"}]`), `inheritBrowserSession: false`.
5. `code.script` (`parse_rows`, `runtime: "purePython"`):
   - Parses JSON/JSONP/CSV response into clean flat dicts with a deterministic composite key (e.g. `record_key: f"{symbol}:{trade_date}"`).
   - If `syncMode == "incremental"` and a `watermark` exists, filters to rows `>= watermark` (or `> watermark`) while relying on `io.cache` `filterNew` for exact key-level deduplication so partial-day updates or boundary overlaps never create duplicates.
   - Computes `latestWatermark` (max date/cursor across parsed rows, falling back to prior watermark).
   - Returns `{"items": rows, "count": len(rows), "latestWatermark": latest_wm}`.
6. `io.cache` (`dedup_rows`, `operation: "filterNew"`):
   - `namespace`: `"<domain>_records"` (shared across full & incremental runs!)
   - `items`: `{"$kind": "ref", "path": "parse_rows.items"}`
   - `itemKeyExpr`: `"record_key"` (or `"{{ item.symbol }}:{{ item.trade_date }}"`)
   - `writeMode`: `"markImmediately"` (records seen keys in persistent SQLite cache on real runs, and isolated clone on dry-runs).
   - Outputs `freshItems`, `freshCount`, `cachedCount`, `writtenCount`.
   - Note: Because **full** runs ALSO pass through `dedup_rows` (`writeMode: "markImmediately"`), a subsequent **incremental** run immediately knows every record already ingested and emits **0 duplicates**!
7. `output.emit` (`emit_records`):
   - `source`: `{"$kind": "ref", "path": "dedup_rows.freshItems"}`
   - `datasetName`: clear dataset name (e.g. `"stock_kline_daily"`)
   - `outputTargets`: `["local_db"]`
   - `dedupeKey`: `"record_key"`
8. `io.cache` (`save_watermark`, `operation: "set"`):
   - `namespace`: `"<domain>_watermark"`
   - `key`: `"{{ $input.symbol }}"`
   - `value`: `"{{ parse_rows.latestWatermark }}"`
   - `hashKey`: `false`
   - `ttlSeconds`: `0` (persist indefinitely)

### Verifying Incremental Behavior End-to-End
1. Run `syncMode="full"` (e.g. historical range up to cutoff date or N rows) -> verify N rows in Data Center.
2. Re-run `syncMode="incremental"` on unchanged data -> verify `freshCount == 0` and 0 new rows added (strict idempotency / zero duplicates).
3. If testing a real delta window (e.g. running full up to an earlier `endDate`, then incremental up to latest `endDate`), verify **only** the newly arrived delta rows are emitted and total Data Center rows equals initial + delta with zero duplicates!

## 4. Exact GFlow Node Config Rules (Avoid Common Mistakes)

- **Expressions**: Reference upstream node outputs directly by node `slug` or `id` — e.g. `{{ fetch_api.json }}`, `{{ parse_rows.items }}`, `{{ dedup_rows.freshItems }}`. **Do NOT use `$node.` prefix.**
  - Inputs: `{{ $input.syncMode }}` (or `ctx.vars["input"]["syncMode"]` in Python).
  - State: `{{ $state.items }}`.
  - Ref binding object (preferred for lists/dicts): `{"$kind": "ref", "path": "dedup_rows.freshItems"}`.
- **`code.script` (`purePython`)**:
  - Set `"runtime": "purePython"` (NOT `"mode"`).
  - `"args"` is a list of `{"key": "...", "value": "..."}` objects.
  - Code MUST define `def run(ctx):` (or `async def run(ctx):`). Access `ctx.args`, `ctx.vars`, `ctx.state`, `ctx.http`. Return a JSON-serializable dict or list.
- **`net.http_request`**:
  - `"queryParams"` and `"headers"` are lists of `{"key": "...", "value": "..."}` objects.
  - Set `"inheritBrowserSession": false` for non-browser workflows.
  - Output keys: `status`, `ok`, `url`, `headers`, `text`, `json`, `data`.
- **`io.cache`**:
  - Leave `"profileId": ""` to use the built-in local SQLite cache automatically.
  - For `filterNew`, `items` should be `{"$kind": "ref", "path": "<slug>.items"}` and `writeMode` should be `"markImmediately"` or `"claimNx"` to persist dedup state.
- **`output.emit`**:
  - Use `"source"` (NOT `"items"`), e.g. `{"$kind": "ref", "path": "dedup_rows.freshItems"}`.
  - Always include `"outputTargets": ["local_db"]` and an explicit `"datasetName"`.
- **`control.branch`**:
  - Output handles are `"if_true"` and `"else"` (pass via `connectFromHandle`).
- **Schedules (`create_schedule`)**:
  - `cron` (recommended for daily/weekday/monthly): `{"expression": "30 15 * * 1-5", "jitterSec": 0}` or `{"expression": "30 15 * * *", "jitterSec": 0}`
  - `interval`: `{"every": 30, "unit": "minutes", "jitterSec": 0}`
  - `window_interval`: `{"every": 15, "unit": "minutes", "timeWindows": [{"start": "09:30", "end": "15:00"}], "weekdays": [1, 2, 3, 4, 5]}`
  - `once`: `{"runAt": "2026-12-10T09:00:00"}`
  - (Convenience aliases `daily` `{"hour": 15, "minute": 30}` and `weekly` `{"daysOfWeek": [1,2,3,4,5], "hour": 16, "minute": 0}` are also accepted by MCP and normalized to `cron`.)

## 5. Configurable Product Attribute Center (属性中心, `pi_*` Tools)

Product Hub includes a fully configurable Product Attribute Center with **zero hardcoded categories or fields**. Every attribute profile, parsing/unit-conversion rule, on-demand image supplement policy, and grouping strategy is stored in `data/product_intel.db` and configured via `pi_*` MCP tools or the 「属性中心」 Web UI.

### Recommended Setup & Governance Flow
1. **Configure Model & Optional Embedding (`pi_get_model_settings` / `pi_update_model_settings`)**
   - Point `defaultModel` at an OpenAI-compatible WeMM-Ecom endpoint (e.g. `tencent/WeMM-Ecom-2B` on vLLM/SGLang). Instruct structured mode (`presence_penalty=0.0`, `enable_thinking=False`) and prefix-cache prompt ordering are applied automatically.
   - Optionally enable `advancedModel` (Thinking/OCR mode: `presence_penalty=2.0`, `repetition_penalty=1.05`, `enable_thinking=True`) and `embeddingModel` (`tencent/WeMM-Embedding` with Matryoshka `dimensions` 64..2048; falls back to lexical char/N-gram/pinyin + alias text search when disabled).
2. **Create a Profile & Attributes (`pi_create_profile`, `pi_upsert_attribute`)**
   - Choose `valueType` per field:
     - `text` / `enum`
     - `numeric`: configure `parseConfig` with `targetUnit`, `unitConversions` (e.g. `{"cm": 10, "mm": 1}`), and `minValue` / `maxValue` (out-of-range values are flagged `unit_suspect` while preserving `rawValue`).
     - `composite`: define `subFields` (e.g. `length`, `width`, `height`) with unit conversions and range checks.
     - `identifier`: configure `stripSpaces`, `stripPunctuation`, `uppercase`, and optional `regexPattern`.
   - Choose `imagePolicy`: `never` | `on_missing` | `on_ambiguous` | `always`, with `imageConfig.visualHint` and `imageConfig.requiresOcr` (selects high OCR pixel budget vs standard low pixel budget; EXIF transpose and RGBA-to-white compositing run automatically).
   - Choose `groupingMode`:
     - `none`: skip grouping (e.g. dimensions / free text).
     - `exact_dict`: alias dictionary lookup only (0 LLM calls).
     - `dict_then_llm_full`: alias dict + cache -> single-call full catalog choice (best for small/medium enums).
     - `dict_then_recall_llm`: alias dict + cache -> 3-way union recall (char/N-gram/pinyin + optional vector + alias SQL search, Top-K) -> single-call choice.
     - Set `groupingConfig.scopeAttrCode` (e.g. `"brand"`) to isolate child attributes (e.g. `model_no`) per parent group, `strictness: "strict"` to avoid risky fuzzy merges, and `newGroupStatus: "pending"` when new groups need human review.
3. **Interactive Debug & Batch Processing**
   - Call `pi_run_single(profileId=..., text=..., images=[...])` to inspect the full 4-step trace (text extraction -> whether image supplement triggered -> grouping path & groupCode -> discovered attributes).
   - Call `pi_run_dataset_batch(profileId=..., datasetName=...)` to process existing Data Center records, or drop a `product.extract_and_group` node (non-browser, `requiresPage: false`) directly into any workflow.
4. **Govern Groups & Adopt Discovered Attributes**
   - Call `pi_list_groups(profileId=..., status="pending")` and `pi_approve_group(groupId=...)` to activate pending groups; call `pi_merge_groups(sourceGroupIds=[...], targetGroupId=...)` to consolidate duplicates with automatic redirect pointers.
   - Call `pi_list_discoveries(profileId=..., status="open")` to review open-schema traits found in products; promote recurring ones with `pi_adopt_discovery(...)` or blacklist noise with `pi_ignore_discovery(...)`.
