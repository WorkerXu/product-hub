import { useEffect, useState } from "react";
import { Modal, Switch } from "@arco-design/web-react";
import { CheckCircle2, Globe, LoaderCircle, Plus, Radio, Send, Share2, Trash2, XCircle } from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import { StudioSelect } from "@/components/ui/StudioSelect";
import { useI18n } from "@/i18n";
import type { OperationNotice } from "./DesktopNotice";
import {
  OUTPUT_TARGET_KIND_LABELS,
  type OutputTargetKind,
  type OutputTargetProfile,
} from "./dataCenterTypes";
import { csrfFetch } from "./csrfClient";

const KIND_ITEMS: Array<{
  kind: OutputTargetKind;
  label: string;
  Icon: typeof Radio;
}> = [
  { kind: "kafka", label: "Kafka", Icon: Radio },
  { kind: "rabbitmq", label: "RabbitMQ", Icon: Share2 },
  { kind: "redis_stream", label: "Redis Stream", Icon: Send },
  { kind: "webhook", label: "HTTP Webhook", Icon: Globe },
];

function defaultConfigForKind(kind: OutputTargetKind): Record<string, any> {
  switch (kind) {
    case "kafka":
      return {
        bootstrapServers: "127.0.0.1:9092",
        topic: "",
        acks: "all",
        compressionType: "none",
        securityProtocol: "PLAINTEXT",
        saslMechanism: "PLAIN",
        saslUsername: "",
        saslPassword: "",
        clearSaslPassword: false,
      };
    case "rabbitmq":
      return {
        url: "",
        host: "127.0.0.1",
        port: 5672,
        virtualHost: "/",
        username: "guest",
        password: "",
        clearPassword: false,
        ssl: false,
        exchange: "",
        routingKey: "",
        queue: "geefox_records",
        persistent: true,
      };
    case "redis_stream":
      return {
        host: "127.0.0.1",
        port: 6379,
        db: 0,
        username: "",
        password: "",
        clearPassword: false,
        ssl: false,
        streamKey: "geefox:records",
        maxLen: "",
      };
    case "webhook":
      return {
        url: "",
        method: "POST",
        authType: "none",
        authHeaderName: "X-API-Key",
        authToken: "",
        clearAuthToken: false,
        headersText: "{}",
        timeoutSec: 15,
      };
  }
}

function hydrateConfigFromProfile(profile: OutputTargetProfile): Record<string, any> {
  const base = defaultConfigForKind(profile.kind);
  const cfg = profile.config || {};
  const merged = { ...base, ...cfg };
  if (profile.kind === "webhook") {
    merged.headersText = JSON.stringify(cfg.headers || {}, null, 2);
  }
  merged.clearSaslPassword = false;
  merged.clearPassword = false;
  merged.clearAuthToken = false;
  return merged;
}

export function OutputTargetsModal({
  visible,
  initialKind,
  targets,
  onClose,
  onTargetsChange,
  onNotice,
}: {
  visible: boolean;
  initialKind?: OutputTargetKind;
  targets: OutputTargetProfile[];
  onClose: () => void;
  onTargetsChange: (nextTargets: OutputTargetProfile[]) => void;
  onNotice: (notice: OperationNotice) => void;
}) {
  const { t, translateRuntimeMessage } = useI18n();
  const [filterKind, setFilterKind] = useState<OutputTargetKind | "all">(initialKind ?? "all");
  const [editingId, setEditingId] = useState<string | null>(null);
  const [draftKind, setDraftKind] = useState<OutputTargetKind>(initialKind ?? "kafka");
  const [draftName, setDraftName] = useState("");
  const [draftDefault, setDraftDefault] = useState(true);
  const [draftCfg, setDraftCfg] = useState<Record<string, any>>(() => defaultConfigForKind(initialKind ?? "kafka"));
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [testBanner, setTestBanner] = useState<{ ok: boolean; text: string } | null>(null);

  const resetCreateForm = (kind: OutputTargetKind) => {
    setEditingId(null);
    setDraftKind(kind);
    setDraftName("");
    setDraftDefault(targets.filter((target) => target.kind === kind).length === 0);
    setDraftCfg(defaultConfigForKind(kind));
    setTestBanner(null);
  };

  useEffect(() => {
    if (!visible) return;
    const targetKind = initialKind ?? "kafka";
    setFilterKind(initialKind ?? "all");
    const firstMatch = targets.find((target) => (initialKind ? target.kind === initialKind : true)) ?? null;
    if (firstMatch) {
      setEditingId(firstMatch.id);
      setDraftKind(firstMatch.kind);
      setDraftName(firstMatch.name);
      setDraftDefault(firstMatch.isDefault);
      setDraftCfg(hydrateConfigFromProfile(firstMatch));
      setTestBanner(null);
    } else {
      resetCreateForm(targetKind);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [visible, initialKind]);

  const reloadTargets = async (): Promise<OutputTargetProfile[]> => {
    const resp = await csrfFetch("/api/actuator/desktop/output-targets", { cache: "no-store" });
    const data = await resp.json();
    const list: OutputTargetProfile[] = Array.isArray(data?.targets) ? data.targets : [];
    onTargetsChange(list);
    window.dispatchEvent(new Event("geefox:output-targets-updated"));
    return list;
  };

  const buildPayloadConfig = (): Record<string, any> => {
    const out: Record<string, any> = { ...draftCfg };
    if (draftKind === "webhook") {
      let parsedHeaders: Record<string, string> = {};
      const rawText = String(out.headersText ?? "{}").trim();
      if (rawText) {
        let parsed: unknown;
        try {
          parsed = JSON.parse(rawText);
        } catch {
          throw new Error(t("Webhook 自定义请求头必须为有效的 JSON 对象。"));
        }
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
          throw new Error(t("Webhook 自定义请求头必须为 JSON 对象格式。"));
        }
        parsedHeaders = Object.fromEntries(
          Object.entries(parsed).map(([k, v]) => [k, String(v ?? "")]),
        );
      }
      delete out.headersText;
      out.headers = parsedHeaders;
    }
    return out;
  };

  const handleSelectProfile = (p: OutputTargetProfile) => {
    setEditingId(p.id);
    setDraftKind(p.kind);
    setDraftName(p.name);
    setDraftDefault(p.isDefault);
    setDraftCfg(hydrateConfigFromProfile(p));
    setTestBanner(null);
  };

  const handleKindChange = (kind: OutputTargetKind) => {
    if (editingId) return;
    setDraftKind(kind);
    if (filterKind !== "all" && filterKind !== kind) {
      setFilterKind(kind);
    }
    setDraftCfg(defaultConfigForKind(kind));
    setDraftDefault(targets.filter((target) => target.kind === kind).length === 0);
    setTestBanner(null);
  };

  const handleTest = async () => {
    setTesting(true);
    setTestBanner(null);
    try {
      const config = buildPayloadConfig();
      const resp = await csrfFetch("/api/actuator/desktop/output-targets/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          kind: draftKind,
          targetId: editingId,
          config,
        }),
      });
      const body = await resp.json();
      if (!resp.ok) {
        throw new Error(body?.detail ? translateRuntimeMessage(body.detail) : t("测试连接失败"));
      }
      setTestBanner({ ok: true, text: `${translateRuntimeMessage(body.detail)} · ${body.latencyMs} ms` });
    } catch (err) {
      setTestBanner({ ok: false, text: translateRuntimeMessage(err instanceof Error ? err.message : String(err)) });
    } finally {
      setTesting(false);
    }
  };

  const handleSave = async () => {
    if (!draftName.trim()) {
      setTestBanner({ ok: false, text: t("请填写连接器名称。") });
      return;
    }
    setSaving(true);
    setTestBanner(null);
    try {
      const config = buildPayloadConfig();
      const resp = await csrfFetch(
        editingId
          ? `/api/actuator/desktop/output-targets/${encodeURIComponent(editingId)}`
          : "/api/actuator/desktop/output-targets",
        {
          method: editingId ? "PUT" : "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(
            editingId
              ? { name: draftName.trim(), config, isDefault: draftDefault }
              : { name: draftName.trim(), kind: draftKind, config, isDefault: draftDefault },
          ),
        },
      );
      const body = await resp.json();
      if (!resp.ok) {
        throw new Error(body?.detail ? translateRuntimeMessage(body.detail) : t("保存连接器失败"));
      }
      const next = await reloadTargets();
      if (body?.target?.id) {
        const saved = next.find((target) => target.id === body.target.id) ?? body.target;
        if (filterKind !== "all" && saved.kind !== filterKind) {
          setFilterKind(saved.kind);
        }
        handleSelectProfile(saved);
      }
      onNotice({ state: "success", title: editingId ? t("连接器已更新") : t("连接器已创建") });
    } catch (err) {
      setTestBanner({ ok: false, text: translateRuntimeMessage(err instanceof Error ? err.message : String(err)) });
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (target: OutputTargetProfile) => {
    setDeletingId(target.id);
    try {
      const resp = await csrfFetch(`/api/actuator/desktop/output-targets/${encodeURIComponent(target.id)}`, {
        method: "DELETE",
      });
      const body = await resp.json();
      if (!resp.ok) {
        throw new Error(body?.detail ? translateRuntimeMessage(body.detail) : t("删除连接器失败"));
      }
      const next = await reloadTargets();
      if (editingId === target.id) {
        const nextCandidate = next.find((item) => (filterKind === "all" ? true : item.kind === filterKind)) ?? null;
        if (nextCandidate) handleSelectProfile(nextCandidate);
        else resetCreateForm(filterKind === "all" ? "kafka" : filterKind);
      }
      onNotice({ state: "success", title: t("已删除连接器「{name}」", { name: target.name }) });
    } catch (err) {
      onNotice({
        state: "error",
        title: t("删除连接器失败"),
        detail: translateRuntimeMessage(err instanceof Error ? err.message : String(err)),
      });
    } finally {
      setDeletingId(null);
    }
  };

  const visibleList = targets.filter((target) => filterKind === "all" || target.kind === filterKind);
  const currentEditingProfile = editingId ? targets.find((target) => target.id === editingId) ?? null : null;

  return (
    <Modal
      visible={visible}
      alignCenter
      mountOnEnter
      unmountOnExit
      className="workbench-modal desktop-connectors-modal"
      wrapClassName="desktop-connectors-modal-wrap"
      wrapStyle={{ zIndex: 1121 }}
      maskStyle={{ zIndex: 1120 }}
      title={t("外部输出连接器管理")}
      getChildrenPopupContainer={() => document.body}
      onCancel={onClose}
      footer={
        <div className="workflow-delete-actions">
          <StudioButton className="studio-button" onClick={onClose}>{t("关闭")}</StudioButton>
        </div>
      }
    >
      <div className="desktop-connectors-shell">
        <div className="desktop-connectors-tabs" role="tablist" aria-label={t("连接器类型筛选")}>
          <button
            type="button"
            className={`desktop-connector-tab ${filterKind === "all" ? "is-active" : ""}`}
            onClick={() => setFilterKind("all")}
          >
            {t("全部 ({count})", { count: targets.length })}
          </button>
          {KIND_ITEMS.map(({ kind, label, Icon }) => {
            const count = targets.filter((target) => target.kind === kind).length;
            return (
              <button
                key={kind}
                type="button"
                className={`desktop-connector-tab ${filterKind === kind ? "is-active" : ""}`}
                onClick={() => {
                  setFilterKind(kind);
                  if (!editingId) handleKindChange(kind);
                }}
              >
                <Icon size={13} />
                <span>{t(label)} ({count})</span>
              </button>
            );
          })}
        </div>

        <div className="desktop-connectors-grid">
          <div className="desktop-connectors-list-col">
            <div className="desktop-connectors-list-head">
              <strong>{t("已配置连接器")}</strong>
              <StudioButton
                className="studio-button primary-button"
                onClick={() => resetCreateForm(filterKind === "all" ? draftKind : filterKind)}
              >
                <Plus size={13} /><span>{t("新建")}</span>
              </StudioButton>
            </div>
            <div className="desktop-connectors-items">
              {visibleList.map((item) => (
                <div
                  key={item.id}
                  className={`desktop-connector-item ${editingId === item.id ? "is-selected" : ""}`}
                  onClick={() => handleSelectProfile(item)}
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-1.5 flex-wrap">
                      <strong className="text-xs truncate">{item.name}</strong>
                      <span className="desktop-badge desktop-badge-neutral">{t(OUTPUT_TARGET_KIND_LABELS[item.kind])}</span>
                      {item.isDefault && <span className="desktop-badge desktop-badge-accent">{t("默认")}</span>}
                    </div>
                    <div className="text-[11px] text-[var(--muted)] truncate mt-0.5">{item.summary || item.id}</div>
                  </div>
                  <StudioButton
                    className="studio-icon-button desktop-action-danger"
                    title={t("删除连接器")}
                    aria-label={t("删除连接器 {name}", { name: item.name })}
                    disabled={deletingId === item.id}
                    onClick={(e) => {
                      e.stopPropagation();
                      void handleDelete(item);
                    }}
                  >
                    <Trash2 size={13} />
                  </StudioButton>
                </div>
              ))}
              {visibleList.length === 0 && (
                <div className="desktop-connector-empty">
                  {filterKind === "all"
                    ? t("暂无连接器，点击右上角「新建」添加。")
                    : t("暂无{kind}连接器，点击右上角「新建」添加。", {
                        kind: t(OUTPUT_TARGET_KIND_LABELS[filterKind]),
                      })}
                </div>
              )}
            </div>
          </div>

          <div className="desktop-connectors-form-col">
            <div className="desktop-connectors-form-head">
              <strong>
                {editingId
                  ? t("编辑连接器 · {kind}", { kind: t(OUTPUT_TARGET_KIND_LABELS[draftKind]) })
                  : t("新建连接器")}
              </strong>
              {currentEditingProfile && (
                <span className="text-[11px] text-[var(--muted)]">ID: {currentEditingProfile.id}</span>
              )}
            </div>

            <div className="desktop-connectors-fields">
              {!editingId && (
                <div className="desktop-connector-field">
                  <label>{t("连接器类型")}</label>
                  <StudioSelect
                    value={draftKind}
                    onChange={(val: OutputTargetKind) => handleKindChange(val)}
                  >
                    {KIND_ITEMS.map((k) => (
                      <StudioSelect.Option key={k.kind} value={k.kind}>{t(k.label)}</StudioSelect.Option>
                    ))}
                  </StudioSelect>
                </div>
              )}

              <div className="desktop-connector-field">
                <label htmlFor="connector-name-input">{t("连接器名称")}</label>
                <input
                  id="connector-name-input"
                  className="desktop-field-input"
                  placeholder={t("例如：生产环境 {kind}", { kind: t(OUTPUT_TARGET_KIND_LABELS[draftKind]) })}
                  value={draftName}
                  onChange={(e) => setDraftName(e.target.value)}
                />
              </div>

              {draftKind === "kafka" && (
                <>
                  <div className="desktop-connector-field">
                    <label>Bootstrap Servers</label>
                    <input
                      className="desktop-field-input"
                      placeholder="127.0.0.1:9092,127.0.0.2:9092"
                      value={draftCfg.bootstrapServers ?? ""}
                      onChange={(e) => setDraftCfg((c) => ({ ...c, bootstrapServers: e.target.value }))}
                    />
                  </div>
                  <div className="desktop-connector-two-col">
                    <div className="desktop-connector-field">
                      <label>{t("默认 Topic (可选)")}</label>
                      <input
                        className="desktop-field-input"
                        placeholder="geefox_records"
                        value={draftCfg.topic ?? ""}
                        onChange={(e) => setDraftCfg((c) => ({ ...c, topic: e.target.value }))}
                      />
                    </div>
                    <div className="desktop-connector-field">
                      <label>{t("安全协议")}</label>
                      <StudioSelect
                        value={draftCfg.securityProtocol ?? "PLAINTEXT"}
                        onChange={(val: string) => setDraftCfg((c) => ({ ...c, securityProtocol: val }))}
                      >
                        <StudioSelect.Option value="PLAINTEXT">PLAINTEXT</StudioSelect.Option>
                        <StudioSelect.Option value="SSL">SSL</StudioSelect.Option>
                        <StudioSelect.Option value="SASL_PLAINTEXT">SASL_PLAINTEXT</StudioSelect.Option>
                        <StudioSelect.Option value="SASL_SSL">SASL_SSL</StudioSelect.Option>
                      </StudioSelect>
                    </div>
                  </div>
                  <div className="desktop-connector-two-col">
                    <div className="desktop-connector-field">
                      <label>{t("ACKs 确认模式")}</label>
                      <StudioSelect
                        value={String(draftCfg.acks ?? "all")}
                        onChange={(val: string) => setDraftCfg((c) => ({ ...c, acks: val }))}
                      >
                        <StudioSelect.Option value="all">{t("all (-1, 强一致)")}</StudioSelect.Option>
                        <StudioSelect.Option value="1">{t("1 (Leader 确认)")}</StudioSelect.Option>
                        <StudioSelect.Option value="0">{t("0 (最高吞吐)")}</StudioSelect.Option>
                      </StudioSelect>
                    </div>
                    <div className="desktop-connector-field">
                      <label>{t("压缩算法")}</label>
                      <StudioSelect
                        value={draftCfg.compressionType ?? "none"}
                        onChange={(val: string) => setDraftCfg((c) => ({ ...c, compressionType: val }))}
                      >
                        <StudioSelect.Option value="none">{t("不压缩")}</StudioSelect.Option>
                        <StudioSelect.Option value="gzip">gzip</StudioSelect.Option>
                        <StudioSelect.Option value="snappy">snappy</StudioSelect.Option>
                        <StudioSelect.Option value="lz4">lz4</StudioSelect.Option>
                        <StudioSelect.Option value="zstd">zstd</StudioSelect.Option>
                      </StudioSelect>
                    </div>
                  </div>
                  {String(draftCfg.securityProtocol || "").includes("SASL") && (
                    <div className="desktop-connector-two-col">
                      <div className="desktop-connector-field">
                        <label>{t("SASL 用户名")}</label>
                        <input
                          className="desktop-field-input"
                          value={draftCfg.saslUsername ?? ""}
                          onChange={(e) => setDraftCfg((c) => ({ ...c, saslUsername: e.target.value }))}
                        />
                      </div>
                      <div className="desktop-connector-field">
                        <label>{t("SASL 密码")}</label>
                        <input
                          type="password"
                          className="desktop-field-input"
                          placeholder={draftCfg.hasSaslPassword ? t("已保存密钥，留空保持不变") : t("请输入密码")}
                          value={draftCfg.saslPassword ?? ""}
                          onChange={(e) => setDraftCfg((c) => ({ ...c, saslPassword: e.target.value }))}
                        />
                      </div>
                    </div>
                  )}
                </>
              )}

              {draftKind === "rabbitmq" && (
                <>
                  <div className="desktop-connector-field">
                    <label>{t("AMQP URL (可选，填写则覆盖下方主机/端口)")}</label>
                    <input
                      className="desktop-field-input"
                      placeholder="amqp://guest:guest@127.0.0.1:5672/"
                      value={draftCfg.url ?? ""}
                      onChange={(e) => setDraftCfg((c) => ({ ...c, url: e.target.value }))}
                    />
                  </div>
                  <div className="desktop-connector-two-col">
                    <div className="desktop-connector-field">
                      <label>{t("主机地址")}</label>
                      <input
                        className="desktop-field-input"
                        value={draftCfg.host ?? "127.0.0.1"}
                        onChange={(e) => setDraftCfg((c) => ({ ...c, host: e.target.value }))}
                      />
                    </div>
                    <div className="desktop-connector-field">
                      <label>{t("端口")}</label>
                      <input
                        type="number"
                        className="desktop-field-input"
                        value={draftCfg.port ?? 5672}
                        onChange={(e) => setDraftCfg((c) => ({ ...c, port: Number(e.target.value || 5672) }))}
                      />
                    </div>
                  </div>
                  <div className="desktop-connector-two-col">
                    <div className="desktop-connector-field">
                      <label>Virtual Host</label>
                      <input
                        className="desktop-field-input"
                        value={draftCfg.virtualHost ?? "/"}
                        onChange={(e) => setDraftCfg((c) => ({ ...c, virtualHost: e.target.value }))}
                      />
                    </div>
                    <div className="desktop-connector-field">
                      <label>{t("用户名")}</label>
                      <input
                        className="desktop-field-input"
                        value={draftCfg.username ?? "guest"}
                        onChange={(e) => setDraftCfg((c) => ({ ...c, username: e.target.value }))}
                      />
                    </div>
                  </div>
                  <div className="desktop-connector-two-col">
                    <div className="desktop-connector-field">
                      <label>{t("密码")}</label>
                      <input
                        type="password"
                        className="desktop-field-input"
                        placeholder={draftCfg.hasPassword ? t("已保存密钥，留空保持不变") : t("默认 guest 密码")}
                        value={draftCfg.password ?? ""}
                        onChange={(e) => setDraftCfg((c) => ({ ...c, password: e.target.value }))}
                      />
                    </div>
                    <div className="desktop-connector-field">
                      <label>{t("默认 Queue (可选，自动持久化声明)")}</label>
                      <input
                        className="desktop-field-input"
                        value={draftCfg.queue ?? ""}
                        onChange={(e) => setDraftCfg((c) => ({ ...c, queue: e.target.value }))}
                      />
                    </div>
                  </div>
                  <div className="desktop-connector-two-col">
                    <div className="desktop-connector-field">
                      <label>{t("默认 Exchange (可选)")}</label>
                      <input
                        className="desktop-field-input"
                        placeholder={t("留空为默认交换机")}
                        value={draftCfg.exchange ?? ""}
                        onChange={(e) => setDraftCfg((c) => ({ ...c, exchange: e.target.value }))}
                      />
                    </div>
                    <div className="desktop-connector-field">
                      <label>{t("默认 Routing Key (可选)")}</label>
                      <input
                        className="desktop-field-input"
                        placeholder={t("留空则使用 Queue 名称")}
                        value={draftCfg.routingKey ?? ""}
                        onChange={(e) => setDraftCfg((c) => ({ ...c, routingKey: e.target.value }))}
                      />
                    </div>
                  </div>
                  <div className="desktop-schedule-toggle-row">
                    <span>{t("开启 SSL/TLS 传输加密 & 消息持久化")}</span>
                    <div className="flex items-center gap-3">
                      <label className="flex items-center gap-1.5 text-xs">
                        <span>SSL</span>
                        <Switch size="small" checked={Boolean(draftCfg.ssl)} onChange={(ssl) => setDraftCfg((c) => ({ ...c, ssl }))} />
                      </label>
                      <label className="flex items-center gap-1.5 text-xs">
                        <span>{t("持久化")}</span>
                        <Switch size="small" checked={draftCfg.persistent !== false} onChange={(persistent) => setDraftCfg((c) => ({ ...c, persistent }))} />
                      </label>
                    </div>
                  </div>
                </>
              )}

              {draftKind === "redis_stream" && (
                <>
                  <div className="desktop-connector-two-col">
                    <div className="desktop-connector-field">
                      <label>{t("主机地址")}</label>
                      <input
                        className="desktop-field-input"
                        value={draftCfg.host ?? "127.0.0.1"}
                        onChange={(e) => setDraftCfg((c) => ({ ...c, host: e.target.value }))}
                      />
                    </div>
                    <div className="desktop-connector-field">
                      <label>{t("端口")}</label>
                      <input
                        type="number"
                        className="desktop-field-input"
                        value={draftCfg.port ?? 6379}
                        onChange={(e) => setDraftCfg((c) => ({ ...c, port: Number(e.target.value || 6379) }))}
                      />
                    </div>
                  </div>
                  <div className="desktop-connector-two-col">
                    <div className="desktop-connector-field">
                      <label>{t("DB 索引")}</label>
                      <input
                        type="number"
                        min={0}
                        className="desktop-field-input"
                        value={draftCfg.db ?? 0}
                        onChange={(e) => setDraftCfg((c) => ({ ...c, db: Number(e.target.value || 0) }))}
                      />
                    </div>
                    <div className="desktop-connector-field">
                      <label>{t("默认 Stream Key")}</label>
                      <input
                        className="desktop-field-input"
                        value={draftCfg.streamKey ?? ""}
                        onChange={(e) => setDraftCfg((c) => ({ ...c, streamKey: e.target.value }))}
                      />
                    </div>
                  </div>
                  <div className="desktop-connector-two-col">
                    <div className="desktop-connector-field">
                      <label>{t("用户名 (ACL 可选)")}</label>
                      <input
                        className="desktop-field-input"
                        value={draftCfg.username ?? ""}
                        onChange={(e) => setDraftCfg((c) => ({ ...c, username: e.target.value }))}
                      />
                    </div>
                    <div className="desktop-connector-field">
                      <label>{t("密码 (可选)")}</label>
                      <input
                        type="password"
                        className="desktop-field-input"
                        placeholder={draftCfg.hasPassword ? t("已保存密钥，留空保持不变") : t("无密码则留空")}
                        value={draftCfg.password ?? ""}
                        onChange={(e) => setDraftCfg((c) => ({ ...c, password: e.target.value }))}
                      />
                    </div>
                  </div>
                  <div className="desktop-connector-two-col">
                    <div className="desktop-connector-field">
                      <label>{t("默认 MaxLen 上限 (可选)")}</label>
                      <input
                        type="number"
                        min={1}
                        className="desktop-field-input"
                        placeholder={t("留空不限制")}
                        value={draftCfg.maxLen ?? ""}
                        onChange={(e) => setDraftCfg((c) => ({ ...c, maxLen: e.target.value ? Number(e.target.value) : "" }))}
                      />
                    </div>
                    <div className="desktop-schedule-toggle-row mt-auto">
                      <span>{t("启用 TLS 加密")}</span>
                      <Switch size="small" checked={Boolean(draftCfg.ssl)} onChange={(ssl) => setDraftCfg((c) => ({ ...c, ssl }))} />
                    </div>
                  </div>
                </>
              )}

              {draftKind === "webhook" && (
                <>
                  <div className="desktop-connector-field">
                    <label htmlFor="connector-webhook-url">{t("接收地址 URL")}</label>
                    <input
                      id="connector-webhook-url"
                      className="desktop-field-input"
                      placeholder="https://your-service.example.com/geefox-hook"
                      value={draftCfg.url ?? ""}
                      onChange={(e) => setDraftCfg((c) => ({ ...c, url: e.target.value }))}
                    />
                  </div>
                  <div className="desktop-connector-two-col">
                    <div className="desktop-connector-field">
                      <label>{t("请求方法")}</label>
                      <StudioSelect
                        value={draftCfg.method ?? "POST"}
                        onChange={(val: string) => setDraftCfg((c) => ({ ...c, method: val }))}
                      >
                        <StudioSelect.Option value="POST">POST</StudioSelect.Option>
                        <StudioSelect.Option value="PUT">PUT</StudioSelect.Option>
                      </StudioSelect>
                    </div>
                    <div className="desktop-connector-field">
                      <label>{t("超时时间 (秒)")}</label>
                      <input
                        type="number"
                        min={1}
                        max={120}
                        className="desktop-field-input"
                        value={draftCfg.timeoutSec ?? 15}
                        onChange={(e) => setDraftCfg((c) => ({ ...c, timeoutSec: Number(e.target.value || 15) }))}
                      />
                    </div>
                  </div>
                  <div className="desktop-connector-two-col">
                    <div className="desktop-connector-field">
                      <label>{t("鉴权方式")}</label>
                      <StudioSelect
                        value={draftCfg.authType ?? "none"}
                        onChange={(val: string) => setDraftCfg((c) => ({ ...c, authType: val }))}
                      >
                        <StudioSelect.Option value="none">{t("无鉴权")}</StudioSelect.Option>
                        <StudioSelect.Option value="bearer">Bearer Token</StudioSelect.Option>
                        <StudioSelect.Option value="header">{t("自定义 Header")}</StudioSelect.Option>
                      </StudioSelect>
                    </div>
                    {draftCfg.authType === "header" && (
                      <div className="desktop-connector-field">
                        <label>{t("Header 名称")}</label>
                        <input
                          className="desktop-field-input"
                          value={draftCfg.authHeaderName ?? "X-API-Key"}
                          onChange={(e) => setDraftCfg((c) => ({ ...c, authHeaderName: e.target.value }))}
                        />
                      </div>
                    )}
                  </div>
                  {draftCfg.authType && draftCfg.authType !== "none" && (
                    <div className="desktop-connector-field">
                      <label>{t("鉴权密钥 Token")}</label>
                      <input
                        type="password"
                        className="desktop-field-input"
                        placeholder={draftCfg.hasAuthToken ? t("已保存密钥，留空保持不变") : t("请输入 Token")}
                        value={draftCfg.authToken ?? ""}
                        onChange={(e) => setDraftCfg((c) => ({ ...c, authToken: e.target.value }))}
                      />
                    </div>
                  )}
                  <div className="desktop-connector-field">
                    <label>{t("自定义请求头 (JSON)")}</label>
                    <textarea
                      rows={2}
                      className="desktop-field-input tabular-nums"
                      value={draftCfg.headersText ?? "{}"}
                      onChange={(e) => setDraftCfg((c) => ({ ...c, headersText: e.target.value }))}
                    />
                  </div>
                </>
              )}

              <div className="desktop-schedule-toggle-row">
                <span>{t("设为 {kind} 默认连接器", { kind: t(OUTPUT_TARGET_KIND_LABELS[draftKind]) })}</span>
                <Switch size="small" checked={draftDefault} onChange={setDraftDefault} />
              </div>

              {testBanner && (
                <div className={`desktop-connector-test-banner ${testBanner.ok ? "is-ok" : "is-error"}`} role="status">
                  {testBanner.ok ? <CheckCircle2 size={14} /> : <XCircle size={14} />}
                  <span>{testBanner.text}</span>
                </div>
              )}

              <div className="flex items-center justify-end gap-2 pt-2">
                <StudioButton className="studio-button" disabled={testing || saving} onClick={() => void handleTest()}>
                  {testing ? <LoaderCircle size={13} className="animate-spin" /> : null}
                  <span>{testing ? t("测试中…") : t("测试连接")}</span>
                </StudioButton>
                <StudioButton className="studio-button primary-button" disabled={saving || testing} onClick={() => void handleSave()}>
                  {saving ? <LoaderCircle size={13} className="animate-spin" /> : null}
                  <span>{saving ? t("保存中…") : editingId ? t("保存修改") : t("创建连接器")}</span>
                </StudioButton>
              </div>
            </div>
          </div>
        </div>
      </div>
    </Modal>
  );
}
