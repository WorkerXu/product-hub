import { StudioButton } from "@/components/ui/StudioButton";
import { StudioSelect as Select } from "@/components/ui/StudioSelect";
import { Switch } from "@arco-design/web-react";
import React, { useCallback, useEffect, useState } from "react";
import { Globe, Info, Settings2 } from "lucide-react";
import { t, useI18n } from "@/i18n";
import type { GFlowNode } from "@/protocol/types";
import { csrfFetch } from "@desktop/csrfClient";

interface ProxyProfileSummary {
  id: string;
  name: string;
  protocol: string;
  host: string;
  port: number;
  groupName?: string;
  enabled: boolean;
  isDefault: boolean;
  lastTest?: {
    ok?: boolean;
    ipv4?: string | null;
    countryCode?: string | null;
    latencyMs?: number | null;
  } | null;
}

function getFlowHttpProxyModes() {
  return [
    { value: "inherit", label: t("跟随运行环境默认（默认直连）") },
    { value: "profile", label: t("选用已配置代理网络") },
    { value: "custom", label: t("自定义代理地址 / 变量") },
    { value: "direct", label: t("强制本节点直连") },
  ] as const;
}

function getNetProxyActions() {
  return [
    { value: "profile", label: t("切换至指定代理配置") },
    { value: "rotate", label: t("从启用代理池轮换下一条") },
    { value: "custom", label: t("自定义代理地址 / 变量") },
    { value: "direct", label: t("切回本机直连") },
  ] as const;
}

function getRotateStrategies() {
  return [
    { value: "round_robin", label: t("顺序轮询 (Round Robin)") },
    { value: "random", label: t("随机选取 (Random)") },
  ] as const;
}

function getApplyScopes() {
  return [
    { value: "all", label: t("浏览器与 HTTP 请求同步切换") },
    { value: "http_only", label: t("仅后续 HTTP / API 请求") },
    { value: "browser_only", label: t("仅后续浏览器上下文") },
  ] as const;
}

function formatProxyOptionLabel(p: ProxyProfileSummary): string {
  const tags: string[] = [String(p.protocol || "http").toUpperCase()];
  if (p.lastTest?.countryCode) tags.push(p.lastTest.countryCode);
  if (p.lastTest?.ok && p.lastTest.latencyMs != null) tags.push(`${p.lastTest.latencyMs}ms`);
  return `${p.name}${p.isDefault ? t(" (默认)") : ""} · ${tags.join(" · ")}`;
}

export function useAvailableProxies() {
  const [proxies, setProxies] = useState<ProxyProfileSummary[] | null>(null);
  const [apiAvailable, setApiAvailable] = useState(true);

  const load = useCallback(async () => {
    try {
      const resp = await csrfFetch("/api/actuator/desktop/proxies?enabledOnly=true", {
        cache: "no-store",
        signal: AbortSignal.timeout(2500),
      });
      if (!resp.ok) {
        setApiAvailable(false);
        return;
      }
      const data = await resp.json();
      setProxies(Array.isArray(data?.proxies) ? data.proxies : []);
      setApiAvailable(true);
    } catch {
      setApiAvailable(false);
    }
  }, []);

  useEffect(() => {
    void load();
    const onUpdated = () => void load();
    window.addEventListener("geefox:proxies-updated", onUpdated);
    return () => window.removeEventListener("geefox:proxies-updated", onUpdated);
  }, [load]);

  return { proxies, apiAvailable };
}

export function openDesktopProxyManager() {
  window.dispatchEvent(new CustomEvent("geefox:open-proxies"));
}

function ProxyProfileSelect({
  value,
  proxies,
  apiAvailable,
  onChange,
  label,
}: {
  value: string;
  proxies: ProxyProfileSummary[] | null;
  apiAvailable: boolean;
  onChange: (nextId: string) => void;
  label?: string;
}) {
  const { t } = useI18n();
  const hasEnabled = Boolean(proxies && proxies.length > 0);
  const resolvedLabel = label ?? t("选择代理网络");
  return (
    <div className="emit-field">
      <div className="flex items-center justify-between gap-2">
        <label>{resolvedLabel}</label>
        {apiAvailable && (
          <StudioButton
            type="button"
            className="studio-button emit-go-config-btn"
            onClick={openDesktopProxyManager}
          >
            <Settings2 size={12} />
            <span>{t("管理代理网络")}</span>
          </StudioButton>
        )}
      </div>
      {apiAvailable ? (
        <Select
          value={value || undefined}
          placeholder={hasEnabled ? t("请选择已启用的代理或默认代理") : t("暂无已启用代理，点击右上角去配置")}
          onChange={(v: string) => onChange(v)}
          getPopupContainer={() => document.body}
          showSearch
          allowClear
        >
          <Select.Option value="__default__">{t("使用默认代理（按桌面端当前默认项动态解析）")}</Select.Option>
          {(proxies ?? []).map((p) => (
            <Select.Option key={p.id} value={p.id}>
              {formatProxyOptionLabel(p)}
            </Select.Option>
          ))}
        </Select>
      ) : (
        <input
          type="text"
          value={value}
          placeholder={t("输入 proxyProfileId 或 __default__")}
          onChange={(e) => onChange(e.target.value)}
        />
      )}
    </div>
  );
}

export function ProxyConfigEditor({
  node,
  onChangeConfig,
  renderParamByKey,
}: {
  node: GFlowNode;
  onChangeConfig: (patch: Record<string, any>) => void;
  renderParamByKey?: (key: string) => React.ReactNode;
}) {
  const { t } = useI18n();
  const { proxies, apiAvailable } = useAvailableProxies();
  const cfg = node.config || {};

  if (node.type === "flow.start" || node.type === "net.http_request" || node.type === "cloak.profile_scope") {
    const mode = String(cfg.proxyMode || (cfg.proxyUrl ? "custom" : "inherit"));
    const profileId = String(cfg.proxyProfileId || "");
    const syncTz = Boolean(cfg.syncProxyTimezone);
    const groups = Array.from(new Set((proxies ?? []).map((p) => p.groupName).filter(Boolean))) as string[];
    const selectedProxy = (proxies ?? []).find((p) => p.id === profileId);

    return (
      <div className="proxy-config-card">
        <div className="proxy-config-head">
          <Globe size={13} />
          <span>{node.type === "cloak.profile_scope" ? t("作用域独立代理策略") : t("代理网络策略")}</span>
          {selectedProxy && mode === "profile" && (
            <span className="emit-badge is-ready">{selectedProxy.protocol.toUpperCase()}</span>
          )}
        </div>
        <div className="emit-field">
          <label>{t("网络出口方式")}</label>
          <Select
            value={mode}
            onChange={(val: string) => onChangeConfig({ proxyMode: val })}
            getPopupContainer={() => document.body}
          >
            {(node.type === "cloak.profile_scope"
              ? [
                  { value: "inherit", label: t("继承外层会话代理") },
                  { value: "profile", label: t("选用已配置代理网络") },
                  { value: "custom", label: t("自定义代理地址 / 变量") },
                  { value: "direct", label: t("强制本作用域直连") },
                ]
              : getFlowHttpProxyModes()
            ).map((opt) => (
              <Select.Option key={opt.value} value={opt.value}>
                {opt.label}
              </Select.Option>
            ))}
          </Select>
        </div>

        {mode === "profile" && (
          <ProxyProfileSelect
            value={profileId}
            proxies={proxies}
            apiAvailable={apiAvailable}
            onChange={(nextId) => onChangeConfig({ proxyProfileId: nextId || "" })}
            label={
              node.type === "flow.start"
                ? t("起始代理配置")
                : node.type === "cloak.profile_scope"
                  ? t("作用域代理配置")
                  : t("节点代理配置")
            }
          />
        )}

        {mode === "custom" && (
          renderParamByKey ? renderParamByKey("proxyUrl") : (
            <div className="emit-field">
              <label>{t("代理地址")}</label>
              <input
                type="text"
                value={String(cfg.proxyUrl || "")}
                placeholder={t("http://127.0.0.1:7890 或 socks5://user:pass@host:port")}
                onChange={(e) => onChangeConfig({ proxyUrl: e.target.value })}
              />
            </div>
          )
        )}

        {node.type === "flow.start" && (mode === "profile" || mode === "custom") && (
          <div className="emit-envelope-row">
            <span>{t("同步代理出口所在时区")}</span>
            <Switch
              size="small"
              checked={syncTz}
              onChange={(checked) => onChangeConfig({ syncProxyTimezone: checked })}
            />
          </div>
        )}

        {node.type === "flow.start" && mode === "inherit" && groups.length >= 0 && (
          <div className="emit-runtime-note">
            <Info size={13} />
            <span>{t("默认仅在任务或计划中显式指定代理时生效；未指定时保持本机直连。")}</span>
          </div>
        )}
      </div>
    );
  }

  // net.proxy node inspector
  const action = String(cfg.action || "profile");
  const profileId = String(cfg.proxyProfileId || "");
  const groupName = String(cfg.groupName || "");
  const rotateStrategy = String(cfg.rotateStrategy || "round_robin");
  const applyScope = String(cfg.applyScope || "all");
  const preserveBrowserState = cfg.preserveBrowserState !== false;
  const reopenCurrentUrl = Boolean(cfg.reopenCurrentUrl);
  const syncGeo = cfg.syncGeoFingerprint !== undefined ? Boolean(cfg.syncGeoFingerprint) : Boolean(cfg.syncTimezone);
  const fpAction = String(cfg.fingerprintAction || "keep");
  const groups = Array.from(new Set((proxies ?? []).map((p) => p.groupName).filter(Boolean))) as string[];
  const needsBrowserOpts = applyScope === "all" || applyScope === "browser_only";

  return (
    <div className="proxy-config-card">
      <div className="proxy-config-head">
        <Globe size={13} />
        <span>{t("动态代理切换")}</span>
      </div>

      <div className="emit-field">
        <label>{t("切换方式")}</label>
        <Select
          value={action}
          onChange={(val: string) => onChangeConfig({ action: val })}
          getPopupContainer={() => document.body}
        >
          {getNetProxyActions().map((opt) => (
            <Select.Option key={opt.value} value={opt.value}>{opt.label}</Select.Option>
          ))}
        </Select>
      </div>

      {action === "profile" && (
        <ProxyProfileSelect
          value={profileId}
          proxies={proxies}
          apiAvailable={apiAvailable}
          onChange={(nextId) => onChangeConfig({ proxyProfileId: nextId || "" })}
          label={t("目标代理配置")}
        />
      )}

      {action === "rotate" && (
        <>
          <div className="emit-field">
            <label>{t("限定代理分组（可选）")}</label>
            {apiAvailable && groups.length > 0 ? (
              <Select
                value={groupName || undefined}
                placeholder={t("全部已启用代理")}
                allowClear
                allowCreate
                showSearch
                onChange={(val: string) => onChangeConfig({ groupName: val || "" })}
                getPopupContainer={() => document.body}
              >
                {groups.map((g) => (
                  <Select.Option key={g} value={g}>{g}</Select.Option>
                ))}
              </Select>
            ) : (
              <input
                type="text"
                value={groupName}
                placeholder={t("留空则从全部已启用代理中轮换")}
                onChange={(e) => onChangeConfig({ groupName: e.target.value })}
              />
            )}
          </div>
          <div className="emit-field">
            <label>{t("轮换策略")}</label>
            <Select
              value={rotateStrategy}
              onChange={(val: string) => onChangeConfig({ rotateStrategy: val })}
              getPopupContainer={() => document.body}
            >
              {getRotateStrategies().map((opt) => (
                <Select.Option key={opt.value} value={opt.value}>{opt.label}</Select.Option>
              ))}
            </Select>
          </div>
        </>
      )}

      {action === "custom" && (
        renderParamByKey ? renderParamByKey("proxyUrl") : (
          <div className="emit-field">
            <label>{t("代理地址（支持 {{ 变量 }}）")}</label>
            <input
              type="text"
              value={String(cfg.proxyUrl || "")}
              placeholder={t("http://127.0.0.1:7890 或 {{ fetch_ip.data.proxy }}")}
              onChange={(e) => onChangeConfig({ proxyUrl: e.target.value })}
            />
          </div>
        )
      )}

      <div className="emit-field">
        <label>{t("生效范围")}</label>
        <Select
          value={applyScope}
          onChange={(val: string) => onChangeConfig({ applyScope: val })}
          getPopupContainer={() => document.body}
        >
          {getApplyScopes().map((opt) => (
            <Select.Option key={opt.value} value={opt.value}>{opt.label}</Select.Option>
          ))}
        </Select>
      </div>

      {needsBrowserOpts && (
        <div className="emit-policy-box">
          <div className="emit-envelope-row">
            <span>{t("保留当前登录态 (Cookies / Storage)")}</span>
            <Switch
              size="small"
              checked={preserveBrowserState}
              onChange={(checked) => onChangeConfig({ preserveBrowserState: checked })}
            />
          </div>
          <div className="emit-envelope-row">
            <span>{t("切换后自动重开当前网页")}</span>
            <Switch
              size="small"
              checked={reopenCurrentUrl}
              onChange={(checked) => onChangeConfig({ reopenCurrentUrl: checked })}
            />
          </div>
          <div className="emit-envelope-row">
            <span>{t("同步出口地理指纹 (时区 / 语言 / WebRTC)")}</span>
            <Switch
              size="small"
              checked={syncGeo}
              onChange={(checked) => onChangeConfig({ syncGeoFingerprint: checked, syncTimezone: checked })}
            />
          </div>
          <div className="emit-field mt-1">
            <label>{t("CloakBrowser 指纹联动")}</label>
            <Select
              value={fpAction}
              onChange={(val: string) => onChangeConfig({ fingerprintAction: val })}
              getPopupContainer={() => document.body}
            >
              <Select.Option value="keep">{t("保持当前指纹种子（仅换代理与地理环境）")}</Select.Option>
              <Select.Option value="rotate_random">{t("连带随机切换新指纹种子")}</Select.Option>
              <Select.Option value="fixed">{t("切换到指定固定种子")}</Select.Option>
            </Select>
          </div>
          {fpAction === "fixed" && (
            renderParamByKey ? renderParamByKey("fingerprintSeed") : (
              <div className="emit-field">
                <label>{t("指定指纹种子 (10000-99999)")}</label>
                <input
                  type="text"
                  value={String(cfg.fingerprintSeed || "")}
                  placeholder={t("10000 - 99999，支持 {{ 变量 }}")}
                  onChange={(e) => onChangeConfig({ fingerprintSeed: e.target.value })}
                />
              </div>
            )
          )}
        </div>
      )}
    </div>
  );
}
