---
name: product-hub-dataflow
description: Build, probe, dry-run, quality-check, run, inspect, and schedule Code-First dataflow pipelines in Product Hub through the product-hub MCP tools. Use it whenever the user mentions Product Hub, 数据流 / 代码流 / Code Flow, 任务中心, 计划任务 / 定时 / 调度, 数据中心, full or incremental (全量 / 增量) sync, backfills, timeouts, shared modules or encrypted secret profiles, browser scraping (网页抓取 / 浏览器 / 反爬 / 登录态 / 人工介入), or proxies (代理 / 动态代理池 / 换 IP) — and also when they only ask whether some setting "can be changed", why a run stopped, or how to plan a long-running job, even if they never name a tool.
---

# Product Hub Code-First Dataflow

The `product-hub` MCP server exposes 40 tools for a standalone dataflow platform: probe APIs and rendered web pages, write Python **Code Flows** that use a `ctx.*` SDK (including managed browser automation via `ctx.browser.*`), dry-run and review them, run them in 任务中心 (Task Center), schedule them in 计划任务, and read the results in 数据中心 (Data Center).

## 0. Ground rules (read first)

These come from real mistakes made with this server.

1. **A current value is not a platform limit.** When a flow shows `timeoutSeconds: 1800`, that is this flow's setting, not a cap. Before telling the user something "can't" be done, check the limits table in section 4 or the tool's parameters. If neither settles it, say you are unsure rather than inventing a constraint and designing around it.
2. **Pick the lightest path that fits the request.** A one-off lookup needs no saved flow, no task and no schedule.
3. **When the user asks for a plan or says "don't change anything", don't call write tools.** Read-only tools (`get_*`, `list_*`, `preview_schedule`, `probe_http_api`, `recon_browser_page`, `inspect_browser_dom`, `dry_run_code_flow`) are fine.
4. **Confirm before destructive or production-affecting calls**: `delete_*`, `delete_data_records`, `stop_task`, `rollback_flow_snapshot`, pausing or enabling schedules the user didn't mention, or raising load on a rate-limited upstream.
5. **State the timezone whenever you report a time.** The server returns UTC; users usually think in Asia/Shanghai.

## 1. Choose the path by intent

| User intent | Do this | Don't |
|---|---|---|
| Look at a live API once | `probe_http_api` and answer | save a flow |
| Inspect a JS-rendered / anti-bot / logged-in page | `recon_browser_page` → `inspect_browser_dom` | guess CSS selectors blindly, or build a browser flow before checking `apiCandidates` |
| Look at or export stored data | `query_data_records` / `get_data_record` / `export_data_records` | run a task |
| See what's configured | `list_capabilities` (one call covers capabilities, secret profiles, shared modules, runtimes, proxies, output targets) | call the 5 narrower list tools one by one |
| Build a reusable sync / ETL | section 2 workflow | skip the dry-run review |
| Run it for real now | `run_workflow_task` | create a schedule just to run once now |
| Run it later or repeatedly | section 5 | |

## 2. Building a Code Flow

1. `list_capabilities` to reuse existing shared modules, secret profiles, browser runtimes, and host capabilities.
2. **Choose browser vs HTTP in strict order**:
   - Call `probe_http_api` first whenever an API endpoint might exist.
   - If the target needs JS rendering, anti-bot fingerprints, or a logged-in session, call `recon_browser_page(url, runtimeId=...)` (read-only ephemeral snapshot; zero profile mutation; returns `finalUrl`, `title`, `antiBotHints`, `listCandidates`, `apiCandidates`, `cookiesCount`).
   - If `recon_browser_page` reveals a clean XHR/JSON endpoint in `apiCandidates`, still prefer a fast `browserMode="none"` HTTP Code Flow.
   - Otherwise, verify CSS selectors and pagination DOM with `inspect_browser_dom(url, selector=..., actions=[...])`, then author a `browserMode="managed"` Code Flow using `ctx.browser.*`.
   - `inspect_browser_dom` actions run in order before the selector probe (max 10). Each is `{"actionType": ..., "selector": "...", ...}` with `actionType` one of `click`, `fill` (+`text`, optional `pressEnter`), `press` (+`text` as the key), `hover`, `scrollBottom`, `goto` (+`url`), `goBack`, `removeOverlay` (deletes every element matching `selector`, e.g. a cookie banner), `waitFor` (waits for `selector` to be visible, or sleeps `waitMs` if no selector; max 15000). A failed action doesn't abort the call; check `ok` in each `actionResults` entry. Optional: `hasText` to narrow a match, `frameChain` (list of iframe selectors). Example: `[{"actionType": "click", "selector": "button.next"}, {"actionType": "waitFor", "waitMs": 1500}]`.
3. Put reusable logic (API client, signing, decryption, pagination, normalizers) in a **shared module**: `save_shared_module(name, code)`. Flows import it with `from shared.<name> import ...` and list it in `sharedModules`.
4. Put credentials in a **secret profile**: `save_secret_profile(name, fields={...})`. Declare it in the flow's `requiredSecrets`; read it with `ctx.secrets.get("<name>")`. Raw values are encrypted at rest, never returned by MCP, and redacted from logs. Never put secrets in flow input defaults or schedule `inputs`.
5. `create_code_flow(...)`. Set `timeoutSeconds` on purpose (section 4) rather than leaving the 1800 default on a long job. For browser flows, pass `browserMode="managed"` and optional `runtimeId` (`rt_cloakbrowser`, `rt_local_chrome`, `rt_local_edge`, or `rt_extension_bridge`); only set `browserCdpEnabled=true` if raw Playwright CDP is strictly required (not supported on `rt_extension_bridge` or external `connect` CDP runtimes).
6. Verify: `dry_run_code_flow(ruleId=...)` → `inspect_step(runId, stageName)` for any failed or suspicious stage → `review_output(runId, decision, reason, checks)` until it returns `ok: true`.
7. Only then run or schedule it.

### Flow contract fields

```jsonc
{
  "name": "...", "entryCode": "def run(ctx): ...",
  "inputs": [  // runtime parameters; schedules and run_workflow_task pass values for these
    {"name": "syncMode", "type": "string", "default": "incremental", "options": ["full", "incremental"],
     "required": false, "label": "", "description": ""}
    // type: string | number | boolean | object | array | url | any
    // secret: true  -> value is redacted; a non-empty default is rejected (use a secret profile instead)
  ],
  "outputs": [{"datasetName": "my_dataset", "businessKeyField": "record_key", "label": ""}],
  "requiredSecrets": ["my_api"], "sharedModules": ["my_client"],
  "dependsOn": ["wf_upstream"], "autoTriggerOnUpstream": false,
  "timeoutSeconds": 1800,
  "browserMode": "none",        // "none" (default, forces rt_none) | "managed" (uses rule runtimeId)
  "browserCdpEnabled": false    // opt-in loopback CDP escape hatch; only valid when browserMode="managed" on Chromium/CloakBrowser
}
```

- `update_code_flow` is a **partial** update: only the fields you pass change (omitted `browserMode`, `runtimeId`, `browserCdpEnabled` are preserved). It fills `expectedVersion` from the current rule if you omit it; a 409 means someone else saved first — reload with `get_workflow` and reapply. Every save creates a snapshot (`list_flow_snapshots`, `rollback_flow_snapshot`).
- `dependsOn` + `autoTriggerOnUpstream: true` enqueues this flow whenever an upstream flow finishes a non-dry-run successfully. That chains flows without timing guesses.
- A dry run of an **unsaved** inline `workflow` cannot read secret profiles, runs in a clean ephemeral browser profile (no saved cookies/storage snapshot), and rejects `rt_extension_bridge`. Save the flow first, then dry-run by `ruleId`.

## 3. The `ctx` SDK

Entry code defines a top-level `def run(ctx):` (or `async def`). It runs in an isolated subprocess and talks to the host over an authenticated RPC bridge.

- `ctx.inputs` (resolved inputs with defaults), `ctx.dry_run`, `ctx.run_id`, `ctx.flow_id`, `ctx.mode`. `ctx.mode` is how the run was **triggered** (`dry_run`, `manual`, `schedule`, `upstream`), not full/incremental. Read sync mode from your own input, e.g. `ctx.inputs.get("syncMode")`.
- `ctx.secrets.get(profile) -> dict[str, str]`.
- `with ctx.stage("sync_items", "同步商品") as st:` — `st.metric(key, value)`, `st.log(msg)`. Each stage records status, duration, metrics, datasets, logs and error. Repeated names get `_2`, `_3` suffixes. Stage names are what `inspect_step` looks up.
- `ctx.log(message, level="info", **fields)` — redacted automatically.
- `ctx.http.get/post/put/patch/delete/head(url, params=, headers=, json=, timeout=30, retries=0, backoff_factor=0.5, proxy_profile=None)` returns an `httpx.Response`. Retries cover 429, 5xx and network errors with exponential backoff; the default is **0 retries**. `ctx.http.stats` counts requests, errors and retries. `ctx.http.client(...)` gives a raw `httpx.Client`. For dynamic proxy pools, call `ctx.http.rotate_proxy(proxy_profile=None)` to force-evict the current leased IP and fetch a fresh one; proxied retry failures (`ProxyError`, `ConnectError`, `TimeoutException`, HTTP `407`) automatically evict the bad IP and rotate on retry.
- `ctx.kv.get/set/delete(namespace, key, ...)`, `ctx.checkpoint.get/set(name, value, namespace=None)`, `ctx.dedupe.check_new(namespace, keys)`, `ctx.dedupe.commit(namespace, keys, ttl_seconds=0)`.
- `ctx.emit(dataset, items, business_key="record_key", mode="full"|"incremental", dedupe_namespace=None)` returns `{received, inserted, deduped, skipped, mode, dryRun}`.
  - Dedup is **dataset-scoped**: every flow writing the same dataset shares one namespace (default `dataset:<name>`), so two flows never create duplicate business rows.
  - In `incremental` mode it reads unseen keys, persists, and commits the dedupe keys only after persistence succeeds.
- Host-proxied capabilities (raw credentials never enter the worker; check `list_capabilities` for configured profiles): `ctx.db.query(sql, params, profile)`, `ctx.db.upsert_batch(table, rows, conflict_keys, profile)`, `ctx.llm.complete(prompt, system=, json_mode=, temperature=, model=, max_tokens=2048, profile=)`, `ctx.ocr.recognize(image, language=, profile=)`, `ctx.file.read_text/write_text(rel_path, ..., profile=)`.

### Managed browser SDK (`ctx.browser`, requires `browserMode="managed"`)

The host owns the `BrowserSession` (lazy-started on the first `ctx.browser.*` call, streamed to Web UI live preview, and torn down cleanly in `finally` on exit/error/stop/timeout):

- **Navigation & tabs**: `goto(url, wait_until="domcontentloaded", timeout_ms=30000)`, `reload(...)`, `back(...)`, `url()`, `title()`, `new_tab(url=None)`, `switch_tab(index)`, `close_tab()`.
- **Waiting & interaction**: `wait_for(selector, state="visible", timeout_ms=15000) -> bool`, `wait_for_url(pattern, timeout_ms=15000) -> str`, `sleep(ms)`, `click(selector, force=False)`, `fill(selector, value)`, `type(selector, text, delay_ms=30)`, `press(key, selector=None)`, `select(selector, value)`, `hover(selector)`, `scroll(delta_y=800, selector=None, to_bottom=False)`.
- **Extraction & JS**: `text(selector)`, `html(selector=None)`, `attr(selector, name)`, `query_all(selector, fields={"title": "h3::text", "link": "a::@href"}, limit=200)`, `eval(expression, arg=None)`.
- **Network capture & cookies**: `cap = ctx.browser.start_capture(url_pattern, methods=None, json_only=True)` (call before `goto`/click), `read_captured(cap, clear=True, limit=100)` (strips auth/cookie headers, keeps JSON `body`), `stop_capture(cap)`, `wait_response(url_pattern, timeout_ms=15000, json_only=True)`, `cookies(urls=None)` (high-risk auth cookies auto-redacted from logs/datasets), `set_cookies(cookies)`.
- **Screenshots & human checkpoints**: `screenshot(full_page=False, selector=None, label="")`, `wait_for_human(title, instructions="", input_fields=None, timeout_seconds=300)` — in MCP/headless dry-runs it auto-skips immediately (`{"skipped": True, "reason": "dry_run_auto_skip"}`); in Web UI interactive dry-runs and Task Center runs it pauses for live browser takeover + checkpoint resolution.
- **Anti-bot & proxies**: `block_resources(["image", "media", "font"])`, `switch_proxy(profile=None)`, `rotate_identity(proxy_profile=None)` (CloakBrowser only). Passing a dynamic proxy pool profile to `switch_proxy` or `rotate_identity` evicts the session's previous lease and acquires a fresh IP.
- **Which proxy a `proxy_profile` / `profile` argument means**: a proxy id or name from `list_proxies` (enabled ones only), `"__default__"` for the default proxy, `"direct"` for no proxy, or a raw `scheme://host:port` URL. In `list_proxies`, `sourceType: "dynamic_pool"` marks a rotating pool and `poolStatus` shows its lease state; static proxies have `sourceType: "static"`.
- **Opt-in CDP escape hatch (`browserCdpEnabled=true`, host-launched Chromium/CloakBrowser only)**: `with ctx.browser.playwright() as (browser, context, page):` (sync) or `async with ctx.browser.async_playwright() as (browser, context, page):` (for `async def run(ctx)`), or `ctx.browser.cdp_endpoint()`. Shares the host's context/cookies/preview; exiting disconnects only the worker client. Calling `switch_proxy()` or `rotate_identity()` restarts the browser so re-enter `playwright()` afterward.

**Login state and `wait_for_human` in real runs.** Task Center runs (manual or scheduled) use the runtime's persistent browser profile, so cookies from a login survive into later runs. Dry runs never write back to it, so logging in during a dry run doesn't help. In a real run, `wait_for_human` blocks until someone resolves it in the Web UI live preview, or until `timeout_seconds` (5–3600) passes, and then the task **fails**. For scheduled flows: have the user log in once through a manual Task Center run (or the runtime profile in the Web UI), make the code check whether it's logged in, and call `wait_for_human` only as a fallback. Don't plan an unattended overnight schedule that needs a human every run.

**Dry-run isolation:** `ctx.emit` doesn't write to Data Center. `kv.set`, `checkpoint.set` and `dedupe.commit` go to a throwaway overlay; reads still see real state. DB writes are blocked and file writes go to a temporary sandbox. Saved-rule managed browser dry-runs use an ephemeral profile initialized from a read-only storage snapshot (never written back on close); inline unsaved dry-runs use a clean ephemeral profile.

### Full + incremental pattern

- Process in batches. For each batch, call `ctx.emit(...)` and **then** `ctx.checkpoint.set(...)`. A crash, timeout or stop then resumes from the last committed batch on the next run, with no loss and no duplicates.
- Treat `timeoutSeconds` as a safety ceiling. Checkpoints are what make long jobs safe; slicing the work into many short scheduled runs is not.
- Put the full/incremental switch and batch size in `inputs`, so different schedules can reuse one flow with different values.
- Inputs like `maxSeriesBatch`, `maxPages` or `limit` usually cap how much **one run** processes, not how often it checkpoints. If you replace many short runs with one long run, also raise that cap to cover the whole job. Otherwise the single run stops after the first slice. If you aren't sure what an input does, read the code with `get_workflow`.

## 4. Limits and where each setting lives

| Setting | Default | Allowed | Where to change | Scope |
|---|---|---|---|---|
| Flow `timeoutSeconds` | 1800 (30 min) | 1–86400 (24 h) | `create_code_flow` / `update_code_flow`; Web: 代码流详情 → 源码与契约 → 上游依赖与超时 | **Per flow.** Applies to every run of that flow: manual, scheduled, upstream-triggered. Schedules have no timeout of their own. |
| Dry-run timeout | 300 s | 1–86400 | `dry_run_code_flow(timeoutSeconds=...)` | That dry run only |
| Run inputs (batch size, sync mode, ...) | flow input defaults | per input schema | `run_workflow_task(inputs=)`, schedule `inputs` | **Per run / per schedule** |
| Task parallelism | 3 | 1–8 | Web settings (no MCP tool) | Global across all flows and schedules |
| `jitterSec` | 0 | 0–3600 | schedule `config` | Per schedule |
| `preview_schedule.count` | 5 | 1–100 | tool argument | — |
| `query_data_records.limit` | 50 | 1–200 | tool argument; page with `offset` | — |
| `run_workflow_task.pollTimeoutSec` | 120 | — | tool argument | Only how long the **tool waits**. The task keeps running. Poll `get_task`. |
| `export_data_records` inline content | — | 64 KB | pass `outputPath` (relative; saved under the server's exports dir) for more or for xlsx | — |
| `recon_browser_page` / `inspect_browser_dom` | — | 45 s per call; `settleMs` 0–15000; `inspect_browser_dom(limit=)` 1–50 (default 10); ≤ 10 actions | tool arguments | Probe only. For longer interactions, dry-run a managed flow. |
| `ctx.browser.wait_for_human(timeout_seconds=)` | 300 | 5–3600 | code | Per call. Times out → task fails. Auto-skipped in MCP dry runs. |

To size a long job, estimate requests × (latency + rate-limit sleep), then set `timeoutSeconds` to roughly 1.5–2× that. For example, 12k requests at about 1.3 s each is about 4.3 h, so set 28800. Raising the timeout of a flow shared by several schedules is usually harmless, because short runs still end early.

## 5. Scheduling

### Pick the mode from intent

| Intent | Mode | config |
|---|---|---|
| Run **once** at a time (initial full backfill, one-off re-sync) | `once` | `{"runAt": "2026-12-10T10:00:00"}` (interpreted in the schedule `timezone`) |
| Fixed calendar times | `cron` | `{"expression": "0 2,8,14,20 * * 1-6"}`. `;` joins branches: `"30 9 * * 1-5; 0 15 * * 1-5"` |
| Every N minutes, hours or days | `interval` | `{"every": 30, "unit": "minutes"}`. Optional `startAt` / `endAt` datetimes. The interval counts from `startAt`, or from when the schedule was created if `startAt` is not set. |
| Every N minutes inside daily windows | `window_interval` | `{"every": 15, "unit": "minutes", "timeWindows": [{"start": "09:30", "end": "11:30"}], "weekdays": [1,2,3,4,5]}` |
| Shorthand | `daily` / `weekly` | `{"hour": 15, "minute": 30}` / `{"daysOfWeek": [1,5], "hour": 16, "minute": 0}`, both converted to cron |

- **Need it once? Use `once`.** After it fires, the schedule becomes `completed` and disabled automatically, with nothing to clean up. If the job is long, raise the flow's `timeoutSeconds`. Don't spread it across a recurring window.
- **Need it for a limited period?** `cron` and `window_interval` accept `startDate` / `endDate` (`YYYY-MM-DD`, inclusive, in the schedule timezone); `interval` accepts `startAt` / `endAt`. Past the end, the schedule becomes `completed` by itself. A temporary recurring schedule therefore never needs a "remember to disable it" step.
- Need it right now? Use `run_workflow_task`, or `run_schedule_now(scheduleId)` for an existing schedule.
- Weekday numbering differs by mode. In `window_interval.weekdays`, 1 is Monday and 7 is Sunday (0 is accepted as Sunday). In the cron day-of-week field, 0 or 7 is Sunday.
- **Always pass `timezone` explicitly**, e.g. `"Asia/Shanghai"`. The default `"local"` means the server's timezone, which may not be the user's.
- Run `preview_schedule` before `create_schedule` and show the user the next trigger times in their timezone.

### Policies — what they do and don't do

- `overlapPolicy` (`skip` | `queue`) only compares a schedule with **its own** previous run that is still active: `skip` drops the new trigger, `queue` enqueues it. It does **not** stop different schedules, manual runs, or upstream-triggered runs from running at the same time; up to 3 tasks run in parallel globally. To keep two jobs from hitting the same upstream together, stagger their times, use `endDate` to bound the temporary one, or chain them with `dependsOn` + `autoTriggerOnUpstream`.
- Missed triggers (the server was down at trigger time) are handled differently by mode:
  - **`once`** uses the schedule's own `misfirePolicy` and `misfireGraceSec`. `skip` (default) marks it `missed` and disables it. `run_once_if_within` runs it once if it is no later than `misfireGraceSec` (default 1800; `0` means no time limit). `ask` raises an alert in the Web UI. For an important one-off backfill, pass `misfirePolicy: "run_once_if_within"` with a grace that fits.
  - **Recurring modes** ignore the per-schedule `misfirePolicy` / `misfireGraceSec`. They follow the global Web setting (设置 → 计划任务: recurring misfire policy, default skip; grace window, default 30 min) and simply wait for the next slot. There is no MCP tool for that setting.

### Editing schedules

- `update_schedule(scheduleId, ruleId, mode, config, ...)` **replaces the whole schedule.** Any field you omit resets to its default: `inputs` becomes `{}`, `enabled` becomes `true`, policies become `skip`, `timezone` becomes `"local"`, `runtimeId` / `headless` are cleared (the flow's runtime and the runtime's headless setting apply again). Call `list_schedules` first and resend every existing field you are not changing. To only pause or resume, use `toggle_schedule`.
- Pass a deterministic `idempotencyKey` to `create_schedule` so a retry never creates a duplicate.
- Schedule `inputs` override the flow's input defaults for that schedule only. Timeout, secrets and code belong to the flow.
- For a `browserMode="managed"` flow, `create_schedule` / `update_schedule` also take `runtimeId` and `headless` to override the flow's browser runtime for that schedule only. Leave them out to use the flow's runtime.

## 6. Running and checking results

- `run_workflow_task(ruleId, inputs={...})` persists to Data Center and the real dedupe cache. For runs over about 2 minutes, pass `waitForCompletion=false` and poll `get_task(runId)`. `stop_task` cancels; the next run resumes from the last checkpoint if the code checkpoints per batch.
- Task statuses: `queued`, `running`, `pausing`, `paused`, `completed`, `failed`, `stopped`. Schedule statuses: `active`, `paused`, `completed`, `missed`.
- Check what was stored with `query_data_records(ruleId=, datasetName=, runId=)`. Check stage details with `inspect_step(runId, stageName)`. It works for Task Center runIds and for roughly the 40 most recent dry runs.
- `review_output` checks: `[{"source": "dataset", "name": "<dataset>", "minRecords": 1, "requiredFields": [...], "uniqueBy": "record_key", "urlFields": [...], "minTextLengths": {"title": 2}}]` (`uniqueBy` is a single field name; `minRecords`/`maxRecords` ≤ 10000). `name` can be omitted when the run emitted exactly one dataset. For an incremental run that is expected to find nothing new, use `minRecords: 0, maxRecords: 0` with `expectsData=false`. A run whose status is not `completed` is always rejected.
- `delete_data_records(deleteCache=true)` (the default) also purges the matching dedupe keys, so the next incremental run will **re-ingest** those records. Say so before calling it.
- `redeliver_data_records(targetId, ...)` resends records to an external output target from `list_output_targets`.

## 7. Out of scope for MCP

Use the Web console for these and point the user to the page:

- 属性中心 (attribute profiles, groups, dataset batch extraction) and the 设置 → 模型服务 model settings
- Platform capability profiles (DB, cache/Redis, LLM, OCR, notify) under 能力与凭据 → 平台能力. MCP can only list them.
- Proxy and dynamic proxy pool setup (代理管理) and browser runtime settings (browser path, profile directory, connection mode). MCP can only list them (`list_proxies`, `list_runtimes`).
- Taking over a live browser or resolving a `wait_for_human` checkpoint (Web live preview on the task)
- Kafka / RabbitMQ / webhook connectors under 设置 → 数据存储
- Task parallelism
