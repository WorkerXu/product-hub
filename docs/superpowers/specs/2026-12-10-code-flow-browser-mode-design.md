# Code Flow Managed Browser Mode & Live Preview Design

**Date**: 2026-12-10  
**Status**: Approved by User  
**Target Repo**: `product-hub` (branch `t3/8f0dd596`)

---

## 1. Intent & Why

Code Flows replaced the legacy visual node canvas (`GFlow`) as the primary authoring surface for both Web UI users and MCP Agents, but currently force `browserMode = "none"` and `runtimeId = "rt_none"`. As a result, neither users nor MCP-connected Agents can create or run browser-driven collection pipelines (sites requiring JS rendering, anti-bot fingerprints, or reusing a real logged-in browser via the GeeFox extension).

Meanwhile, the underlying browser runtime stack (`DesktopChromiumProvider` for CloakBrowser/Chrome/Edge, `ExtensionBrowserProvider` with `VirtualCDPServer`, `BrowserSession`, proxy rotation, live preview WebSocket `/ws/preview/{session_id}`, and page recon/DOM inspection endpoints) already exists in `product-hub`. This design wires those existing managed browser capabilities cleanly into Code Flows, MCP, and the Web UI without reviving the legacy node canvas.

## 2. Goals, Non-Goals & Anti-Goals

### Goals
- Support all 4 existing managed browser runtimes in Code Flows: `rt_cloakbrowser`, `rt_local_chrome`, `rt_local_edge`, and `rt_extension_bridge` (inheriting configured fingerprints, persistent profiles, proxy settings, headless defaults, and concurrency controls).
- Implement **Approach C**: host-managed `BrowserSession` + unified `ctx.browser` loopback RPC SDK as the primary path, plus an opt-in loopback CDP escape hatch (`ctx.browser.cdp_endpoint()` / `ctx.browser.playwright()`) for Chromium/CloakBrowser edge cases.
- Restore live browser viewport preview (including optional interactive click/type/scroll takeover for login/CAPTCHA checkpoints) in both Task Detail (`TaskDetailView`) and Code Flow Run/Dry-Run (`CodeFlowDetailView`).
- Enable MCP Agents to probe rendered pages/DOM read-only and author/dry-run/schedule `browserMode = "managed"` Code Flows, backed by updated `SKILL.md`.
- Fold in the `ScheduleEditorModal` timezone preservation fix discovered alongside this work (preventing Web UI schedule edits from overwriting `Asia/Shanghai` with server `"local"` UTC).

### Non-Goals
- Do NOT revive the retired visual node canvas (`GFlow` editor) or legacy node-spec MCP tools.
- Do NOT expose raw Playwright CDP escape hatch on `rt_extension_bridge` (its `VirtualCDPServer` implements only the GeeFox CDP subset; extension-bridge flows use `ctx.browser.*`).
- Do NOT change behavior or overhead of `browserMode = "none"` Code Flows (such as LeiXiaoAn).

### Anti-Goals
- **Zero zombie browsers**: Every managed browser session launched by a Code Flow (production, dry-run, or MCP recon) MUST be torn down cleanly on completion, error, manual stop, or timeout.
- **Zero stealth regression**: CloakBrowser flows that only use `ctx.browser.*` MUST NOT receive extra `--remote-debugging-port` flags unless the flow explicitly opts into `browserCdpEnabled = true`.
- **Zero secret/endpoint leakage**: Tokenized CDP URLs, proxy credentials, and cookies MUST be redacted from logs, traces, Data Center records, and MCP responses.

## 3. Approaches Considered

| Approach | Summary | Trade-offs | Decision |
|---|---|---|---|
| **A. Host-Managed `ctx.browser` RPC Only** | Host owns `BrowserSession`; worker calls high-level RPCs (`goto`, `click`, `extract`, `wait_response`, etc.) | 100% uniform across all 4 runtimes; zero orphan risk; preserves stealth & live preview. Cannot use rare raw Playwright APIs without extending SDK. | Primary path inside C |
| **B. Raw Playwright Over CDP Only** | Host launches browser with CDP port; worker runs raw `sync_playwright` | Full Playwright API surface, but breaks on `rt_extension_bridge` partial CDP, conflicts with host live preview/proxy rotation/CloakBrowser identity reset, and hurts stealth by forcing debugging port. | Rejected |
| **C. Hybrid: Host `ctx.browser` Primary + Opt-in CDP Escape Hatch** | Default to Approach A (`ctx.browser.*`); allow flows on Chromium/CloakBrowser runtimes to opt into `browserCdpEnabled: true` to obtain a local loopback CDP URL via `ctx.browser.cdp_endpoint()` / `ctx.browser.playwright()` | Best of both worlds: 95% of flows stay clean, uniform, stealthy, and preview-safe; 5% edge cases still have full Playwright escape hatch on Chromium runtimes. | **Selected by user** |

## 4. Detailed Architecture

### 4.1 Workflow Schema & Runtime Binding
- **`backend/code_flow_schema.py`**:
  - Extend `CodeFlowWorkflow`:
    - `browserMode: Literal["none", "managed"] = "none"` (backward compatible; omitted defaults to `"none"`).
    - `browserCdpEnabled: bool = False` (only valid when `browserMode == "managed"`; rejected with validation error if `browserMode == "none"`).
  - Do NOT duplicate runtime settings inside the workflow schema; runtime selection stays in the existing rule-level `runtimeId` (already supported by `store.save_rule`, tasks, and schedules!).
- **`backend/server.py` (`save_workflow`, `trigger_task_run`, `dry_run_rule`, scheduler dispatch)**:
  - When `browserMode == "none"`: keep forcing `runtimeId = "rt_none"`.
  - When `browserMode == "managed"`:
    - Resolve `runtimeId`: explicit `runtimeId` (if not `"rt_none"`) → rule's stored `runtimeId` (if not `"rt_none"`) → store's default browser runtime (currently `rt_cloakbrowser`). Reject if resolved runtime is `"rt_none"` or missing/not installed.
    - Respect task/schedule `headless` override (`bool | None`) and `proxyMode` / `proxyId` exactly as existing browser tasks do.
  - Concurrency: managed browser Code Flows respect the host's existing browser concurrency / profile lock (`DesktopBrowserPool`) and task queue limits.

### 4.2 Host Browser Lifecycle & Live Preview Wiring
- **`backend/code_flow_runner.py` & `backend/server.py`**:
  - Pass an optional host browser factory / `session_registry` (`hub`) into `CodeFlowRunner.run(...)` when `browserMode == "managed"`:
    - `session_id = f"task_{effective_run_id}"` (production) or `f"dry_{effective_run_id}"` (dry-run).
    - Build `provider` via existing `create_provider_from_profile(runtime, pool=browsers, data_dir=store.data_dir, extension_hub=extension_hub)`.
    - If `browserCdpEnabled` is `True` *(builder-check call)*:
      - Reject upfront if `runtime["kind"] == "extension-bridge"` OR `runtime["connectionMode"] == "connect"` (external CDP browsers may hold unrelated user tabs, and `ExtensionBrowserProvider`'s `VirtualCDPServer` only covers the GeeFox CDP subset).
      - Always launch an **isolated dedicated Chromium/CloakBrowser process** (never shared in `DesktopBrowserPool._profiles`, eliminating concurrent option-mismatch `RuntimeError`s).
      - Extend the local CDP launcher (`_open_local_cdp`) so it preserves ALL CloakBrowser `--fingerprint=*` / `--lang` / `--no-sandbox` args and `ignore_default_args`, resolves channel-only Chrome/Edge executables cleanly, and routes authenticated HTTP/SOCKS proxies through `LocalProxyBridge` (`127.0.0.1` loopback proxy with zero credentials in process argv).
      - Bind host `BrowserSession` directly to `browser.contexts[0]` (Chromium's default context, which is the exact context Playwright's `connect_over_cdp()` exposes to a second client!), loading a read-only storage snapshot if configured for a persistent profile and persisting storage back on non-dry-run close.
      - When `browserCdpEnabled` is `False`, `DesktopChromiumProvider` launches through its existing stealth path (zero extra `--remote-debugging-port` flags).
    - Instantiate `BrowserSession(session_id=session_id, provider=provider, headless=headless_flag, artifact_dir=hub.artifact_dir)` and register it on `hub` + set `execution.session_id = session_id` so the task detail API immediately exposes `sessionId` for Web UI preview!
    - **Lazy start**: browser starts on the first `ctx.browser.*` call (avoiding browser startup if early validation/auth fails); once started, call `await session.start_preview(effective_run_id)` so `/ws/actuator/preview/{session_id}` streams frames immediately when a viewer connects.
    - **Locking & zero-zombie guards** *(builder-check call)*:
      - Interactive browser takeover (`接管操作`) is enabled **only while paused at `wait_for_human`** (watch-only live stream during active script RPC execution), matching `SessionHub.use_for_preview`'s existing `preview_lock` vs `execution_lock` model and preventing mouse/keyboard races against active automation.
      - `POST /sessions/{session_id}/preview-navigate` and `/preview-action` MUST pass `create=False` for `task_*` / `dry_*` session IDs so requests arriving before lazy-start or after teardown return clean 404/409 and NEVER spawn orphan `BrowserSession`s.
    - **Guaranteed teardown**: in `CodeFlowRunner.run`'s `finally:` block (covering normal exit, script exception, manual stop, and hard timeout kill), unregister from `hub`, stop preview stream, and `await session.close()` (bounded timeout + forced process termination if needed).
  - **Dry-run profile isolation, live preview, and `wait_for_human`** *(builder-check call)*:
    - **Profile isolation**:
      - Saved-rule `dry_run=True` loads a **read-only snapshot** of `geefox-storage.dat` into an ephemeral profile dir across ALL 3 Chromium runtimes (`rt_cloakbrowser`, `rt_local_chrome`, `rt_local_edge`) and NEVER writes storage back on close (zero pool conflicts with running production tasks, zero mutation of login state).
      - Unsaved inline `POST /desktop/code-flows/dry-run` (`allow_secrets=False`) is strictly restricted to a **clean ephemeral profile** (no saved storage snapshot) and rejects `rt_extension_bridge`, preserving the invariant that unsaved inline code cannot harvest saved credentials/cookies.
    - **Live preview during dry-run**: `POST /desktop/rules/{rule_id}/dry-run` accepts an optional client-generated `previewSessionId` (validated `^dry_[a-zA-Z0-9_-]{8,48}$`) and `autoSkipHuman: bool | None`. The Web UI connects `LiveBrowserPreview` to `/ws/actuator/preview/{previewSessionId}` immediately; zero breaking change to synchronous MCP callers.
    - **`wait_for_human()` in dry-run**:
      - When called from MCP / headless dry-run (no `previewSessionId`, or `autoSkipHuman=True`): auto-skips immediately with a warning trace (`{"skipped": True, "reason": "dry_run_auto_skip"}`), matching legacy graph dry-run so MCP never hangs 300s waiting for a UI.
      - When called from Web UI interactive dry-run (`previewSessionId` provided and `autoSkipHuman` is `False`): pauses on `hub.human_checkpoints`, emits `checkpoint.waiting` / `checkpoint.resolved` frames over `/ws/actuator/preview/{previewSessionId}`, and lets the user resolve it in `CodeFlowDetailView`'s `PendingCheckpointCard` alongside `LiveBrowserPreview`!

### 4.3 `ctx.browser` SDK & JSON-RPC Contract
All methods run synchronously in the worker subprocess (`backend/code_flow_worker.py`) via existing loopback JSON-RPC to `CodeFlowRunner`, executing on the host's async `BrowserSession`:

1. **Navigation & Page Info**:
   - `goto(url, wait_until="domcontentloaded", timeout_ms=30000) -> {"url": str, "title": str, "status": int | None}`
   - `reload(wait_until="domcontentloaded", timeout_ms=30000)` / `back(timeout_ms=15000)`
   - `url() -> str`, `title() -> str`
   - `new_tab(url=None) -> {"index": int, "url": str}`, `switch_tab(index: int)`, `close_tab()`
2. **Waiting**:
   - `wait_for(selector, state="visible", timeout_ms=15000) -> bool`
   - `wait_for_url(pattern, timeout_ms=15000) -> str`
   - `sleep(ms)` (bounded, interruptible on stop/timeout)
3. **Interaction**:
   - `click(selector, timeout_ms=10000, force=False)`
   - `fill(selector, value, timeout_ms=10000)`
   - `type(selector, text, delay_ms=30, timeout_ms=10000)`
   - `press(key, selector=None)`
   - `select(selector, value)`
   - `hover(selector)`
   - `scroll(delta_y=800, selector=None, to_bottom=False)`
4. **Extraction & JS**:
   - `text(selector, timeout_ms=5000) -> str`
   - `html(selector=None) -> str`
   - `attr(selector, name, timeout_ms=5000) -> str | None`
   - `query_all(selector, fields: dict[str, str] | None = None, limit: int = 200) -> list[dict[str, Any]]`  
     (each field spec supports `"text"`, `"html"`, `"@href"` / `"@src"` attribute, or `"sub_selector::text"` / `"sub_selector::@attr"`, making list extraction concise and reliable)
   - `eval(expression: str, arg: Any = None) -> Any`
5. **Network Capture, Session State & Redaction Boundary** *(builder-check call)*:
   - `start_capture(url_pattern: str, *, methods: list[str] | None = None, json_only: bool = True) -> str` (returns `capture_id`, attaches response listener on host `BrowserSession` capturing URL, method, status, sanitized headers, and body)
   - `read_captured(capture_id: str, *, clear: bool = True, limit: int = 100) -> list[dict[str, Any]]`: strips sensitive HTTP headers (`Authorization`, `Cookie`, `Set-Cookie`, `X-Api-Key`, `Proxy-Authorization`) while keeping `body` intact for the worker script (so flows extracting pagination/API fields from XHR JSON keep working); registered secrets/auth cookies are scrubbed by `SecretRedactor` at log, trace, and `ctx.emit()` Data Center boundaries.
   - `stop_capture(capture_id: str)`
   - `wait_response(url_pattern: str, *, timeout_ms: int = 15000, json_only: bool = True) -> dict[str, Any]`
   - `cookies(urls: list[str] | None = None) -> list[dict[str, Any]]`: registers ONLY high-risk auth cookies (`httpOnly=True`, or cookie names matching sensitive auth/session/token/csrf/clearance patterns, or opaque values >= 20 chars) in `SecretRedactor`, never registering trivial UI cookies (e.g., `lang=zh-CN`, `theme=default`) so scraped Data Center output is never corrupted.
   - `set_cookies(cookies: list[dict[str, Any]])`
6. **Screenshot & Human-in-the-Loop**:
   - `screenshot(*, full_page: bool = False, selector: str | None = None, label: str = "") -> {"path": str, "bytes": int}` (saved under run artifact dir; dry-run cleans up ephemeral artifacts)
   - `wait_for_human(title: str, instructions: str = "", *, input_fields: list[dict] | None = None, timeout_seconds: int = 300) -> dict[str, Any]`  
     (creates a real `HumanCheckpoint` on `hub.human_checkpoints`, transitions task status/label to `waiting_human`, pauses worker RPC until user resolves via `PendingCheckpointCard` alongside `LiveBrowserPreview`, returns user inputs or raises on cancel/timeout!)
7. **Runtime & Anti-Bot Controls**:
   - `block_resources(types: list[str] = ["image", "media", "font"])`
   - `switch_proxy(profile: str | None = None)` (reuses `BrowserSession.switch_proxy`)
   - `rotate_identity(*, proxy_profile: str | None = None)` (CloakBrowser `recreate_cloak_identity`; clear error if runtime is not CloakBrowser)
8. **Controlled CDP Escape Hatch (Approach C)** *(builder-check call)*:
   - `cdp_endpoint() -> str`: returns local `ws://127.0.0.1:<port>/...` ONLY when `browserMode == "managed"` AND `browserCdpEnabled == True` AND runtime is a host-launched Chromium/CloakBrowser runtime (`connectionMode != "connect"`, not `rt_extension_bridge`). Registers URL with worker redactor so it cannot leak to logs/datasets.
   - Provide BOTH sync and async context managers in `code_flow_worker.py` (since worker supports both `def run(ctx)` and `async def run(ctx)`):
     - `with ctx.browser.playwright() as (browser, context, page):` (sync `sync_playwright().chromium.connect_over_cdp(...)`; raises a clear hint to use `async_playwright()` if called inside a running asyncio loop)
     - `async with ctx.browser.async_playwright() as (browser, context, page):` (for `async def run(ctx)`)
   - Because host binds directly to `browser.contexts[0]` when `browserCdpEnabled == True`, the worker shares the exact same context, cookies, proxy, and previewed page; exiting the context manager closes ONLY the worker's Playwright client connection, never host's browser process.
   - Calling `switch_proxy()` or `rotate_identity()` restarts the underlying browser/context and invalidates any open CDP connection (worker must re-enter `ctx.browser.playwright()` afterwards).
   - Host preview & teardown remain authoritative: when the run times out or is stopped, host terminates the worker process group AND closes the managed browser cleanly.

### 4.4 MCP Tools & Plugin Skill (`0.2.3`)
- **Extend existing Code Flow tools** (backward compatible, all new params optional):
  - `create_code_flow`: add `browserMode: Literal["none", "managed"] = "none"`, `runtimeId: str | None = None`, `browserCdpEnabled: bool = False`.
  - `update_code_flow`: add optional `browserMode`, `runtimeId`, `browserCdpEnabled` (partial update preserves existing values when omitted).
  - `dry_run_code_flow`: add optional `browserMode`, `runtimeId`, `browserCdpEnabled`, `headless` (for inline dry-run or saved-rule override).
- **Add 2 read-only browser recon tools** (total MCP surface: 38 → **40 tools**):
  1. `recon_browser_page(url, runtimeId=None, proxyProfile=None, waitUntil="domcontentloaded", settleMs=2000, headless=True)`
     - Backed by a dedicated backend endpoint `POST /desktop/browser/recon` that opens a short-lived managed `BrowserSession` (guaranteed close in `finally`, bounded 45s timeout), using a **read-only storage snapshot in an ephemeral profile** for Chromium/CloakBrowser (zero write-back, zero pool conflict; allows inspecting logged-in pages without mutating state) or read-only attach if `rt_extension_bridge` is explicitly chosen. Executes existing `BrowserSession.recon_page(...)` and returns strictly sanitized `{finalUrl, title, antiBotHints, listCandidates, apiCandidates, cookiesCount}` (query tokens stripped, `apiCandidates` returns only URL/method/status/top-level schema keys + redacted truncated sample, never raw cookie values or auth headers).
  2. `inspect_browser_dom(url, selector=None, actions=None, runtimeId=None, proxyProfile=None, headless=True, limit=10)`
     - Backed by `POST /desktop/browser/inspect` using the same ephemeral read-only snapshot isolation (guaranteed close in `finally`, bounded 45s timeout), executing existing `BrowserSession.inspect_dom` and optional `interact_probe` actions (click/scroll/wait) so the Agent verifies selectors and pagination DOM before writing code.
- **Skill & Plugin Sync**:
  - Update `plugins/shared/skills/product-hub-dataflow/SKILL.md` with:
    - Clear decision order: `probe_http_api` first → if JS rendering / anti-bot / login required, run `recon_browser_page` → if clean XHR API found, still prefer fast `browserMode="none"` HTTP flow; otherwise author `browserMode="managed"` Code Flow with `ctx.browser.*` (and explain `browserCdpEnabled` escape hatch + `wait_for_human` + `ctx.browser.start_capture` / `wait_response`).
  - Bump Codex & Claude plugins to `0.2.3` via single-source sync.

### 4.5 Web UI Changes
Follow「页面与交互实现规范」(Portal modals, wide/narrow + dark/light browser QA, AbortController/race guards, crisp empty/loading/error states):
1. **`CodeFlowDetailView.tsx` (契约配置 & 运行与试跑)**:
   - Add「浏览器模式」toggle/select（无浏览器 / 托管浏览器）+「运行环境」select（only shown when 托管浏览器; lists non-`rt_none` runtimes with status badge, defaulting to platform default runtime）+ advanced toggle「允许原生 Playwright CDP 逃生舱」（collapsed/secondary option inside 浏览器配置, disabled with one-line reason when GeeFox 插件连接 is selected）.
   - Pass `runtimeId`, `browserMode`, `browserCdpEnabled` on save, dry-run, and task submit.
   - Generate `previewSessionId` (`dry_<uuid>`) for managed-browser dry-runs and mount `LiveBrowserPreview` beside/above the stage timeline while running.
2. **New `LiveBrowserPreview.tsx`**:
   - Connects to **`/ws/actuator/preview/{sessionId}`** (matching Vite dev proxy `/ws/actuator`, `backend/server.py` `/ws/actuator/*` rewrite, and `india` nginx `location ~ ^/ws(?:/|$)` with signed HttpOnly WS session cookie — zero nginx changes needed!).
   - Renders: compact toolbar (live status dot, current URL, Back/Forward/Reload, interactive takeover toggle「接管操作」— enabled when paused at `wait_for_human` checkpoint — and collapse toggle) + scaled JPEG viewport canvas.
   - In interactive takeover mode (`awaiting_human == True`), translates pointer clicks, keyboard input, and wheel scroll to existing `POST /api/actuator/sessions/{sessionId}/preview-action` and navigation to `/preview-navigate` (with `create=False` on managed sessions).
   - Clean disconnect / reconnect backoff (stops automatically once task reaches terminal status; never hangs in "connecting" after run finishes).
   - In `CodeFlowDetailView.tsx`, also mount `PendingCheckpointCard` when the preview WebSocket emits `checkpoint.waiting` during a Web UI dry-run.
3. **`TaskDetailView.tsx`**:
   - When `detail.sessionId` is present and runtime is not `rt_none` (and task is running or waiting for human checkpoint), render `LiveBrowserPreview` cleanly alongside `PendingCheckpointCard` and `StageTimeline` (responsive layout: side-by-side on wide screens, stacked collapsible panel on narrow screens).
4. **`ScheduleEditorModal.tsx` (Timezone Preservation Bugfix)**:
   - Replace hardcoded `timezone: "local"` in preview (line 337) and submit (line 437) with `const resolvedTimezone = editingSchedule?.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone || "local"` so renaming/editing an `Asia/Shanghai` schedule NEVER overwrites it to server-local UTC!

## 5. Verification & Rollout Criteria
- **Backend & MCP Tests**:
  - Schema validation tests (`browserMode`, `browserCdpEnabled`, rejection on `browserMode="none"` or `rt_extension_bridge` + CDP).
  - `CodeFlowRunner` managed browser tests: `ctx.browser` navigation/extract/network-capture/cookie/screenshot/human-checkpoint RPCs, lazy start, guaranteed teardown on error & hard timeout, CDP escape hatch connection + URL redaction.
  - MCP tests: 40 tools count, `create_code_flow`/`update_code_flow`/`dry_run_code_flow` with `browserMode="managed"`, `recon_browser_page` & `inspect_browser_dom` read-only execution and secret redaction.
- **Web UI Visual & Functional Verification**:
  - Real Chromium browser verification across wide (1440px), medium (1024px), narrow (768px) and light/dark themes: Code Flow contract browser controls, `LiveBrowserPreview` states, and `ScheduleEditorModal` timezone preservation on edit.
- **Live Acceptance on India**:
  - Verify a real `rt_cloakbrowser` managed-browser Code Flow dry-run + live preview on `india` (`CloakBrowser` Chromium 146 is already installed at `/home/ubuntu/.cloakbrowser/chromium-146.0.7680.177.5/chrome`), confirm zero leftover Chrome processes after finish/timeout, and sync Colab Codex plugin to `0.2.3`.

## 6. Left to the Builder
- Exact internal RPC method naming (`browser.goto`, `browser.query_all`, etc.) and batching/serialization details.
- Exact CSS layout breakpoints and styling tokens for `LiveBrowserPreview` matching `desktop.css`.
- Reuse vs helper extraction between `DesktopServer` task runner and `CodeFlowRunner` browser session lifecycle.
