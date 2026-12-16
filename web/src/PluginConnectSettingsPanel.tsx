import { useEffect, useState } from "react";
import { Check, CheckCircle2, Copy, Download, LoaderCircle, Plug, XCircle } from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import type { OperationNotice } from "./DesktopNotice";
import { csrfFetch } from "./csrfClient";

interface PluginTargetInfo {
  available: boolean;
  version: string;
  marketplace: string;
  pluginSpec: string;
}

interface PluginInfoResponse {
  installRoot: string;
  repository: string;
  githubRepo: string;
  mcpPath: string;
  version: string;
  plugins: {
    claude: PluginTargetInfo;
    codex: PluginTargetInfo;
  };
}

type PluginTarget = "codex" | "claude";

function defaultOrigin(): string {
  if (typeof window !== "undefined" && window.location?.origin) {
    return window.location.origin.replace(/\/+$/, "");
  }
  return "http://127.0.0.1:8765";
}

function normalizeUrlInput(raw: string): string {
  const trimmed = raw.trim().replace(/\/+$/, "");
  return trimmed || "http://127.0.0.1:8765";
}

export function PluginConnectSettingsPanel({
  onNotice,
}: {
  onNotice: (notice: OperationNotice) => void;
}) {
  const [info, setInfo] = useState<PluginInfoResponse | null>(null);
  const [target, setTarget] = useState<PluginTarget>("codex");
  const [backendUrl, setBackendUrl] = useState<string>(() => defaultOrigin());
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [testingMcp, setTestingMcp] = useState(false);
  const [mcpCheck, setMcpCheck] = useState<{ ok: boolean; message: string } | null>(null);

  useEffect(() => {
    let active = true;
    csrfFetch("/desktop/plugins/info")
      .then((res) => (res.ok ? res.json() : null))
      .then((data: PluginInfoResponse | null) => {
        if (active && data) setInfo(data);
      })
      .catch(() => {
        // Fallback defaults keep commands usable if metadata fetch fails.
      });
    return () => {
      active = false;
    };
  }, []);

  const installRoot = info?.installRoot || "/opt/product-hub";
  const githubRepo = info?.githubRepo || "WorkerXu/product-hub";
  const pluginSpec = info?.plugins?.[target]?.pluginSpec || "product-hub@product-hub-local";
  const version = info?.plugins?.[target]?.version || info?.version || "0.1.0";
  const effectiveUrl = normalizeUrlInput(backendUrl);
  const mcpUrl = `${effectiveUrl}${info?.mcpPath || "/mcp"}`;
  const downloadHref = `/desktop/plugins/download/${target}?url=${encodeURIComponent(effectiveUrl)}`;

  const officialCliInstall =
    target === "claude"
      ? [
          `claude plugin marketplace add ${githubRepo}`,
          `claude plugin install ${pluginSpec} --config product_hub_url=${effectiveUrl}`,
        ].join("\n")
      : [
          `codex plugin marketplace add ${githubRepo}`,
          `codex plugin add ${pluginSpec}`,
        ].join("\n");

  const claudeSlashInstall = [
    `/plugin marketplace add ${githubRepo}`,
    `/plugin install ${pluginSpec}`,
  ].join("\n");

  const localPathInstall =
    target === "claude"
      ? [
          `claude plugin marketplace add ${installRoot}`,
          `claude plugin install ${pluginSpec} --config product_hub_url=${effectiveUrl}`,
        ].join("\n")
      : [
          `codex plugin marketplace add ${installRoot}`,
          `codex plugin add ${pluginSpec}`,
        ].join("\n");

  const directMcpAddCmd =
    target === "claude"
      ? `claude mcp add --transport http product-hub ${mcpUrl}`
      : `codex mcp add product-hub --url ${mcpUrl}`;

  const offlineZipInstall =
    target === "claude"
      ? [
          "unzip product-hub-claude-plugin.zip",
          "claude plugin marketplace add ./product-hub",
          `claude plugin install ${pluginSpec} --config product_hub_url=${effectiveUrl}`,
        ].join("\n")
      : [
          "unzip product-hub-codex-plugin.zip",
          "codex plugin marketplace add ./product-hub",
          `codex plugin add ${pluginSpec}`,
        ].join("\n");

  const copyText = async (id: string, content: string) => {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(content);
      } else {
        const el = document.createElement("textarea");
        el.value = content;
        el.style.position = "fixed";
        el.style.opacity = "0";
        document.body.appendChild(el);
        el.select();
        const ok = document.execCommand("copy");
        document.body.removeChild(el);
        if (!ok) throw new Error("浏览器拒绝复制");
      }
      setCopiedId(id);
      window.setTimeout(() => {
        setCopiedId((cur) => (cur === id ? null : cur));
      }, 1800);
    } catch (err) {
      onNotice({
        state: "error",
        title: err instanceof Error ? `复制失败：${err.message}` : "复制失败，请手动选中复制",
      });
    }
  };

  const testMcpEndpoint = async () => {
    setTestingMcp(true);
    setMcpCheck(null);
    try {
      const targetEndpoint =
        effectiveUrl === defaultOrigin() ? "/mcp" : mcpUrl;
      const res = await csrfFetch(targetEndpoint, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Accept: "application/json, text/event-stream",
        },
        body: JSON.stringify({
          jsonrpc: "2.0",
          id: 1,
          method: "initialize",
          params: {
            protocolVersion: "2024-11-05",
            capabilities: {},
            clientInfo: { name: "product-hub-web", version: "0.1.0" },
          },
        }),
      });
      const text = await res.text();
      if (!res.ok) {
        throw new Error(`HTTP ${res.status}`);
      }
      const parsed = JSON.parse(text) as { result?: { serverInfo?: { name?: string; version?: string } } };
      const name = parsed?.result?.serverInfo?.name || "product-hub";
      setMcpCheck({ ok: true, message: `MCP 握手成功（${name} · ${mcpUrl}）` });
    } catch (err) {
      const msg = err instanceof Error ? err.message : "连接失败";
      setMcpCheck({ ok: false, message: `MCP 连通测试失败：${msg}` });
    } finally {
      setTestingMcp(false);
    }
  };

  const renderCodeBlock = (id: string, label: string, code: string) => (
    <div className="settings-plugin-block">
      <div className="settings-plugin-block-head">
        <span>{label}</span>
        <StudioButton className="studio-button" onClick={() => void copyText(id, code)}>
          {copiedId === id ? <Check size={12} /> : <Copy size={12} />}
          <span>{copiedId === id ? "已复制" : "复制"}</span>
        </StudioButton>
      </div>
      <pre className="settings-plugin-code">
        <code>{code}</code>
      </pre>
    </div>
  );

  return (
    <div className="desktop-settings-groups">
      <section aria-labelledby="settings-plugin-endpoint">
        <div className="settings-section-bar">
          <h3 id="settings-plugin-endpoint">远程 MCP 服务</h3>
          <StudioButton className="studio-button" disabled={testingMcp} onClick={() => void testMcpEndpoint()}>
            {testingMcp ? <LoaderCircle size={13} className="desktop-studio-spin" /> : <Plug size={13} />}
            <span>{testingMcp ? "测试中…" : "测试 /mcp 连通"}</span>
          </StudioButton>
        </div>
        <div className="desktop-settings-group">
          <div className="desktop-settings-row">
            <div style={{ flex: 1, minWidth: 240 }}>
              <strong>服务地址</strong>
              <p>MCP 地址：{mcpUrl}（Streamable HTTP，客户端零本地依赖）</p>
            </div>
            <div className="settings-plugin-url-bar">
              <input
                className="desktop-field-input"
                placeholder="https://product-hub.xtmzb127896.space"
                value={backendUrl}
                onChange={(e) => setBackendUrl(e.target.value)}
              />
              <StudioButton className="studio-button" onClick={() => setBackendUrl(defaultOrigin())}>
                当前地址
              </StudioButton>
              <StudioButton className="studio-button" onClick={() => setBackendUrl("http://127.0.0.1:8765")}>
                本机 8765
              </StudioButton>
            </div>
          </div>
          {mcpCheck && (
            <div className={`settings-inline-status ${mcpCheck.ok ? "is-ok" : "is-error"}`}>
              {mcpCheck.ok ? <CheckCircle2 size={14} /> : <XCircle size={14} />}
              <span>{mcpCheck.message}</span>
            </div>
          )}
        </div>
      </section>

      <section aria-labelledby="settings-plugin-client">
        <div className="settings-section-bar">
          <h3 id="settings-plugin-client">官方插件安装</h3>
          <div className="settings-plugin-switcher" role="tablist" aria-label="选择客户端">
            <button
              type="button"
              role="tab"
              aria-selected={target === "codex"}
              className={`settings-plugin-pill ${target === "codex" ? "is-active" : ""}`}
              onClick={() => setTarget("codex")}
            >
              Codex
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={target === "claude"}
              className={`settings-plugin-pill ${target === "claude" ? "is-active" : ""}`}
              onClick={() => setTarget("claude")}
            >
              Claude Code
            </button>
          </div>
        </div>

        <div className="desktop-settings-group">
          <div className="desktop-settings-row">
            <div>
              <strong>
                {target === "codex" ? "Codex 插件" : "Claude Code 插件"}{" "}
                <span className="desktop-badge desktop-badge-accent">v{version}</span>
              </strong>
              <p>含 40 个代码流 MCP 工具与编排技能；离线包已预填当前 MCP 地址，无需 Python/uv</p>
            </div>
            <a className="studio-button primary-button settings-download-link" href={downloadHref} download>
              <Download size={14} />
              <span>下载官方插件包 (.zip)</span>
            </a>
          </div>

          <div className="settings-plugin-body">
            {renderCodeBlock("official-cli", "GitHub Marketplace 安装（官方 CLI）", officialCliInstall)}
            {target === "claude" &&
              renderCodeBlock("claude-slash", "或在 Claude Code 对话中安装", claudeSlashInstall)}
            {renderCodeBlock("direct-mcp", "仅接入 MCP（单行命令，适用于任意自定义地址）", directMcpAddCmd)}
            {renderCodeBlock("offline-zip", "从下载包离线安装（官方 CLI）", offlineZipInstall)}
            {renderCodeBlock("local-path", "本机部署目录直装（服务端所在机器）", localPathInstall)}
          </div>
        </div>
      </section>
    </div>
  );
}
