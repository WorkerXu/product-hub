import { useCallback, useEffect, useRef, useState } from "react";
import { Switch } from "@arco-design/web-react";
import { Check, CheckCircle2, ChevronDown, ChevronRight, Eye, LoaderCircle, RefreshCw, XCircle } from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import type { OperationNotice } from "./DesktopNotice";
import type { PiModelSettings } from "./productIntelTypes";

const API_BASE = "/desktop/product-intel";
const TIMEOUT_MIN_SEC = 5;
const TIMEOUT_MAX_SEC = 600;
const DEFAULT_TIMEOUTS: Record<TestTarget, number> = {
  default: 90,
  advanced: 120,
  embedding: 45,
};

function formatTimeoutValue(value: number | undefined, fallback: number): string {
  const num = typeof value === "number" && Number.isFinite(value) ? value : fallback;
  return String(num);
}

function parseTimeoutInput(
  raw: string,
  label: string,
): { ok: true; value: number } | { ok: false; error: string } {
  const trimmed = raw.trim();
  if (!trimmed) {
    return { ok: false, error: `${label}超时时间不能为空（${TIMEOUT_MIN_SEC}–${TIMEOUT_MAX_SEC} 秒）` };
  }
  const num = Number(trimmed);
  if (!Number.isFinite(num) || num < TIMEOUT_MIN_SEC || num > TIMEOUT_MAX_SEC) {
    return { ok: false, error: `${label}超时时间需在 ${TIMEOUT_MIN_SEC}–${TIMEOUT_MAX_SEC} 秒之间` };
  }
  return { ok: true, value: num };
}

async function piApiJson<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...(init?.headers ?? {}),
    },
  });
  const text = await res.text();
  let data: unknown = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = { detail: text };
  }
  if (!res.ok) {
    const detail =
      data && typeof data === "object" && "detail" in data
        ? String((data as { detail: unknown }).detail ?? "")
        : "";
    throw new Error(detail || `请求失败 (${res.status})`);
  }
  return data as T;
}

type TestTarget = "default" | "advanced" | "embedding";

export function ModelServiceSettingsPanel({
  onNotice,
}: {
  onNotice: (notice: OperationNotice) => void;
}) {
  const [settings, setSettings] = useState<PiModelSettings | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [testingTarget, setTestingTarget] = useState<TestTarget | null>(null);
  const [testResults, setTestResults] = useState<Partial<Record<TestTarget, { ok: boolean; message: string }>>>({});
  const [defaultApiKeyInput, setDefaultApiKeyInput] = useState("");
  const [advApiKeyInput, setAdvApiKeyInput] = useState("");
  const [embApiKeyInput, setEmbApiKeyInput] = useState("");
  const [defaultTimeoutInput, setDefaultTimeoutInput] = useState(String(DEFAULT_TIMEOUTS.default));
  const [advTimeoutInput, setAdvTimeoutInput] = useState(String(DEFAULT_TIMEOUTS.advanced));
  const [embTimeoutInput, setEmbTimeoutInput] = useState(String(DEFAULT_TIMEOUTS.embedding));
  const [timeoutErrors, setTimeoutErrors] = useState<Partial<Record<TestTarget, string>>>({});
  const [showAdvanced, setShowAdvanced] = useState(false);

  const editRevRef = useRef(0);
  const loadSeqRef = useRef(0);
  const loadCtrlRef = useRef<AbortController | null>(null);
  const apiKeysRef = useRef({ default: "", advanced: "", embedding: "" });

  const markEdited = () => {
    editRevRef.current += 1;
  };

  const syncTimeoutInputs = (data: PiModelSettings) => {
    setDefaultTimeoutInput(formatTimeoutValue(data.defaultModel.timeoutSeconds, DEFAULT_TIMEOUTS.default));
    setAdvTimeoutInput(formatTimeoutValue(data.advancedModel.timeoutSeconds, DEFAULT_TIMEOUTS.advanced));
    setEmbTimeoutInput(formatTimeoutValue(data.embeddingModel.timeoutSeconds, DEFAULT_TIMEOUTS.embedding));
    setTimeoutErrors({});
  };

  const loadSettings = useCallback(async () => {
    loadCtrlRef.current?.abort();
    const ctrl = new AbortController();
    loadCtrlRef.current = ctrl;
    const seq = ++loadSeqRef.current;
    setLoading(true);
    setLoadError(null);
    try {
      const data = await piApiJson<PiModelSettings>("/settings", { signal: ctrl.signal });
      if (seq !== loadSeqRef.current) return;
      setSettings(data);
      syncTimeoutInputs(data);
    } catch (err) {
      if (ctrl.signal.aborted || seq !== loadSeqRef.current) return;
      setLoadError(err instanceof Error ? err.message : "加载模型配置失败");
    } finally {
      if (seq === loadSeqRef.current) {
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    void loadSettings();
    return () => {
      loadCtrlRef.current?.abort();
    };
  }, [loadSettings]);

  const handleSave = async () => {
    if (!settings) return;
    const nextErrors: Partial<Record<TestTarget, string>> = {};

    const defaultTimeoutRes = parseTimeoutInput(defaultTimeoutInput, "默认模型");
    if (!defaultTimeoutRes.ok) nextErrors.default = defaultTimeoutRes.error;

    const advTimeoutRes = settings.advancedModel.enabled
      ? parseTimeoutInput(advTimeoutInput, "进阶模型")
      : {
          ok: true as const,
          value: settings.advancedModel.timeoutSeconds ?? DEFAULT_TIMEOUTS.advanced,
        };
    if (!advTimeoutRes.ok) nextErrors.advanced = advTimeoutRes.error;

    const embTimeoutRes = settings.embeddingModel.enabled
      ? parseTimeoutInput(embTimeoutInput, "向量模型")
      : {
          ok: true as const,
          value: settings.embeddingModel.timeoutSeconds ?? DEFAULT_TIMEOUTS.embedding,
        };
    if (!embTimeoutRes.ok) nextErrors.embedding = embTimeoutRes.error;

    setTimeoutErrors(nextErrors);
    const firstError = nextErrors.default || nextErrors.advanced || nextErrors.embedding;
    if (firstError || !defaultTimeoutRes.ok || !advTimeoutRes.ok || !embTimeoutRes.ok) {
      onNotice({ state: "error", title: firstError || "请检查模型超时时间配置" });
      return;
    }

    const revAtSave = editRevRef.current;
    const submittedDefaultKey = defaultApiKeyInput;
    const submittedAdvKey = advApiKeyInput;
    const submittedEmbKey = embApiKeyInput;

    setSaving(true);
    try {
      const updated = await piApiJson<PiModelSettings>("/settings", {
        method: "PUT",
        body: JSON.stringify({
          defaultModel: {
            baseUrl: settings.defaultModel.baseUrl,
            ...(submittedDefaultKey.trim() ? { apiKey: submittedDefaultKey.trim() } : {}),
            model: settings.defaultModel.model,
            maxCompletionTokens: Number(settings.defaultModel.maxCompletionTokens) || 4096,
            enablePrefixCacheOrdering: settings.defaultModel.enablePrefixCacheOrdering !== false,
            timeoutSeconds: defaultTimeoutRes.value,
          },
          advancedModel: {
            enabled: Boolean(settings.advancedModel.enabled),
            baseUrl: settings.advancedModel.baseUrl,
            ...(submittedAdvKey.trim() ? { apiKey: submittedAdvKey.trim() } : {}),
            model: settings.advancedModel.model,
            enableThinking: settings.advancedModel.enableThinking !== false,
            maxCompletionTokens: Number(settings.advancedModel.maxCompletionTokens) || 8192,
            timeoutSeconds: advTimeoutRes.value,
          },
          embeddingModel: {
            enabled: Boolean(settings.embeddingModel.enabled),
            baseUrl: settings.embeddingModel.baseUrl,
            ...(submittedEmbKey.trim() ? { apiKey: submittedEmbKey.trim() } : {}),
            model: settings.embeddingModel.model,
            dimensions: settings.embeddingModel.dimensions ? Number(settings.embeddingModel.dimensions) : 512,
            timeoutSeconds: embTimeoutRes.value,
          },
          imageBudget: settings.imageBudget,
        }),
      });
      if (editRevRef.current === revAtSave) {
        setSettings(updated);
        syncTimeoutInputs(updated);
      } else {
        setSettings((prev) =>
          prev
            ? {
                ...prev,
                updatedAt: updated.updatedAt,
                defaultModel: {
                  ...prev.defaultModel,
                  hasApiKey: updated.defaultModel.hasApiKey,
                  apiKeyMasked: updated.defaultModel.apiKeyMasked,
                },
                advancedModel: {
                  ...prev.advancedModel,
                  hasApiKey: updated.advancedModel.hasApiKey,
                  apiKeyMasked: updated.advancedModel.apiKeyMasked,
                },
                embeddingModel: {
                  ...prev.embeddingModel,
                  hasApiKey: updated.embeddingModel.hasApiKey,
                  apiKeyMasked: updated.embeddingModel.apiKeyMasked,
                },
              }
            : updated,
        );
      }
      if (apiKeysRef.current.default === submittedDefaultKey) {
        apiKeysRef.current.default = "";
        setDefaultApiKeyInput("");
      }
      if (apiKeysRef.current.advanced === submittedAdvKey) {
        apiKeysRef.current.advanced = "";
        setAdvApiKeyInput("");
      }
      if (apiKeysRef.current.embedding === submittedEmbKey) {
        apiKeysRef.current.embedding = "";
        setEmbApiKeyInput("");
      }
      onNotice({ state: "success", title: "模型配置已保存" });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "保存模型配置失败" });
    } finally {
      setSaving(false);
    }
  };

  const handleTest = async (target: TestTarget) => {
    if (!settings) return;
    const labelMap: Record<TestTarget, string> = {
      default: "默认模型",
      advanced: "进阶模型",
      embedding: "向量模型",
    };
    const rawTimeout =
      target === "default" ? defaultTimeoutInput : target === "advanced" ? advTimeoutInput : embTimeoutInput;
    const timeoutRes = parseTimeoutInput(rawTimeout, labelMap[target]);
    if (!timeoutRes.ok) {
      setTimeoutErrors((prev) => ({ ...prev, [target]: timeoutRes.error }));
      onNotice({ state: "error", title: timeoutRes.error });
      return;
    }
    setTimeoutErrors((prev) => {
      if (!prev[target]) return prev;
      const next = { ...prev };
      delete next[target];
      return next;
    });

    setTestingTarget(target);
    try {
      const override =
        target === "default"
          ? {
              baseUrl: settings.defaultModel.baseUrl,
              model: settings.defaultModel.model,
              timeoutSeconds: timeoutRes.value,
              ...(defaultApiKeyInput.trim() ? { apiKey: defaultApiKeyInput.trim() } : {}),
            }
          : target === "advanced"
            ? {
                enabled: true,
                baseUrl: settings.advancedModel.baseUrl,
                model: settings.advancedModel.model,
                timeoutSeconds: timeoutRes.value,
                ...(advApiKeyInput.trim() ? { apiKey: advApiKeyInput.trim() } : {}),
              }
            : {
                enabled: true,
                baseUrl: settings.embeddingModel.baseUrl,
                model: settings.embeddingModel.model,
                dimensions: settings.embeddingModel.dimensions ? Number(settings.embeddingModel.dimensions) : 512,
                timeoutSeconds: timeoutRes.value,
                ...(embApiKeyInput.trim() ? { apiKey: embApiKeyInput.trim() } : {}),
              };
      const res = await piApiJson<{ ok: boolean; message: string }>("/settings/test", {
        method: "POST",
        body: JSON.stringify({ target, override }),
      });
      setTestResults((prev) => ({ ...prev, [target]: res }));
      onNotice({ state: res.ok ? "success" : "error", title: res.message });
    } catch (err) {
      const msg = err instanceof Error ? err.message : "连通性测试失败";
      setTestResults((prev) => ({ ...prev, [target]: { ok: false, message: msg } }));
      onNotice({ state: "error", title: msg });
    } finally {
      setTestingTarget(null);
    }
  };

  if (loading) {
    return (
      <div className="desktop-view-loading" role="status" aria-live="polite">
        <LoaderCircle size={16} className="desktop-studio-spin" aria-hidden="true" />
        <span>正在加载模型配置…</span>
      </div>
    );
  }

  if (loadError || !settings) {
    return (
      <div className="desktop-settings-group">
        <div className="desktop-settings-row">
          <div>
            <strong>加载模型配置失败</strong>
            <p>{loadError ?? "无法连接后端接口"}</p>
          </div>
          <StudioButton className="studio-button" onClick={() => void loadSettings()}>
            <RefreshCw size={13} />
            <span>重试</span>
          </StudioButton>
        </div>
      </div>
    );
  }

  const renderTestStatus = (target: TestTarget) => {
    const r = testResults[target];
    if (!r) return null;
    return (
      <div className={`settings-inline-status ${r.ok ? "is-ok" : "is-error"}`}>
        {r.ok ? <CheckCircle2 size={14} /> : <XCircle size={14} />}
        <span>{r.message}</span>
      </div>
    );
  };

  return (
    <div className="desktop-settings-groups">
      <section aria-labelledby="settings-wemm-default">
        <div className="settings-section-bar">
          <h3 id="settings-wemm-default">默认多模态模型（WeMM-Ecom）</h3>
          <div className="flex items-center gap-2">
            <StudioButton
              className="studio-button"
              disabled={testingTarget !== null}
              onClick={() => void handleTest("default")}
            >
              {testingTarget === "default" ? <LoaderCircle size={13} className="desktop-studio-spin" /> : <Eye size={13} />}
              <span>{testingTarget === "default" ? "测试中…" : "连通性测试"}</span>
            </StudioButton>
            <StudioButton
              className="studio-button primary-button"
              disabled={saving}
              onClick={() => void handleSave()}
            >
              {saving ? <LoaderCircle size={13} className="desktop-studio-spin" /> : <Check size={13} />}
              <span>{saving ? "保存中…" : "保存配置"}</span>
            </StudioButton>
          </div>
        </div>
        <div className="desktop-settings-group">
          <div className="settings-model-grid settings-model-grid-endpoint">
            <div className="pi-field">
              <label>Base URL</label>
              <input
                className="desktop-field-input"
                placeholder="http://127.0.0.1:8000/v1"
                value={settings.defaultModel.baseUrl}
                onChange={(e) => {
                  markEdited();
                  setSettings({
                    ...settings,
                    defaultModel: { ...settings.defaultModel, baseUrl: e.target.value },
                  });
                }}
              />
            </div>
            <div className="pi-field">
              <label>Model</label>
              <input
                className="desktop-field-input"
                placeholder="tencent/WeMM-Ecom-2B"
                value={settings.defaultModel.model}
                onChange={(e) => {
                  markEdited();
                  setSettings({
                    ...settings,
                    defaultModel: { ...settings.defaultModel, model: e.target.value },
                  });
                }}
              />
            </div>
            <div className="pi-field">
              <label>
                API Key {settings.defaultModel.hasApiKey ? `（已保存 ${settings.defaultModel.apiKeyMasked}）` : ""}
              </label>
              <input
                type="password"
                className="desktop-field-input"
                placeholder={settings.defaultModel.hasApiKey ? "留空保持不变" : "EMPTY 或密钥"}
                value={defaultApiKeyInput}
                onChange={(e) => {
                  markEdited();
                  apiKeysRef.current.default = e.target.value;
                  setDefaultApiKeyInput(e.target.value);
                }}
              />
            </div>
            <div className="pi-field">
              <label htmlFor="settings-default-timeout">超时时间（秒）</label>
              <input
                id="settings-default-timeout"
                type="number"
                min={TIMEOUT_MIN_SEC}
                max={TIMEOUT_MAX_SEC}
                step={1}
                placeholder={String(DEFAULT_TIMEOUTS.default)}
                aria-invalid={Boolean(timeoutErrors.default)}
                className={`desktop-field-input tabular-nums${timeoutErrors.default ? " is-invalid" : ""}`}
                value={defaultTimeoutInput}
                onChange={(e) => {
                  markEdited();
                  setDefaultTimeoutInput(e.target.value);
                  if (timeoutErrors.default) {
                    setTimeoutErrors((prev) => {
                      const next = { ...prev };
                      delete next.default;
                      return next;
                    });
                  }
                }}
              />
              {timeoutErrors.default && <span className="pi-field-error">{timeoutErrors.default}</span>}
            </div>
          </div>
          {renderTestStatus("default")}
        </div>
      </section>

      <section aria-labelledby="settings-wemm-advanced">
        <h3 id="settings-wemm-advanced">进阶模型（Thinking / OCR）</h3>
        <div className="desktop-settings-group">
          <div className="desktop-settings-row">
            <div>
              <strong>启用进阶模型</strong>
              <p>用于复杂吊牌 OCR 与疑难归组裁决</p>
            </div>
            <div className="flex items-center gap-2">
              {settings.advancedModel.enabled && (
                <StudioButton
                  className="studio-button"
                  disabled={testingTarget !== null}
                  onClick={() => void handleTest("advanced")}
                >
                  {testingTarget === "advanced" ? <LoaderCircle size={13} className="desktop-studio-spin" /> : <Eye size={13} />}
                  <span>{testingTarget === "advanced" ? "测试中…" : "连通性测试"}</span>
                </StudioButton>
              )}
              <Switch
                checked={Boolean(settings.advancedModel.enabled)}
                onChange={(v) => {
                  markEdited();
                  setSettings({
                    ...settings,
                    advancedModel: { ...settings.advancedModel, enabled: v },
                  });
                  if (!v && timeoutErrors.advanced) {
                    setTimeoutErrors((prev) => {
                      const next = { ...prev };
                      delete next.advanced;
                      return next;
                    });
                  }
                }}
              />
            </div>
          </div>
          {settings.advancedModel.enabled && (
            <>
              <div className="settings-model-grid settings-model-grid-endpoint">
                <div className="pi-field">
                  <label>Base URL</label>
                  <input
                    className="desktop-field-input"
                    placeholder="http://127.0.0.1:8001/v1"
                    value={settings.advancedModel.baseUrl}
                    onChange={(e) => {
                      markEdited();
                      setSettings({
                        ...settings,
                        advancedModel: { ...settings.advancedModel, baseUrl: e.target.value },
                      });
                    }}
                  />
                </div>
                <div className="pi-field">
                  <label>Model</label>
                  <input
                    className="desktop-field-input"
                    placeholder="tencent/WeMM-Ecom-9B"
                    value={settings.advancedModel.model}
                    onChange={(e) => {
                      markEdited();
                      setSettings({
                        ...settings,
                        advancedModel: { ...settings.advancedModel, model: e.target.value },
                      });
                    }}
                  />
                </div>
                <div className="pi-field">
                  <label>
                    API Key {settings.advancedModel.hasApiKey ? `（已保存 ${settings.advancedModel.apiKeyMasked}）` : ""}
                  </label>
                  <input
                    type="password"
                    className="desktop-field-input"
                    placeholder={settings.advancedModel.hasApiKey ? "留空保持不变" : "EMPTY 或密钥"}
                    value={advApiKeyInput}
                    onChange={(e) => {
                      markEdited();
                      apiKeysRef.current.advanced = e.target.value;
                      setAdvApiKeyInput(e.target.value);
                    }}
                  />
                </div>
                <div className="pi-field">
                  <label htmlFor="settings-advanced-timeout">超时时间（秒）</label>
                  <input
                    id="settings-advanced-timeout"
                    type="number"
                    min={TIMEOUT_MIN_SEC}
                    max={TIMEOUT_MAX_SEC}
                    step={1}
                    placeholder={String(DEFAULT_TIMEOUTS.advanced)}
                    aria-invalid={Boolean(timeoutErrors.advanced)}
                    className={`desktop-field-input tabular-nums${timeoutErrors.advanced ? " is-invalid" : ""}`}
                    value={advTimeoutInput}
                    onChange={(e) => {
                      markEdited();
                      setAdvTimeoutInput(e.target.value);
                      if (timeoutErrors.advanced) {
                        setTimeoutErrors((prev) => {
                          const next = { ...prev };
                          delete next.advanced;
                          return next;
                        });
                      }
                    }}
                  />
                  {timeoutErrors.advanced && <span className="pi-field-error">{timeoutErrors.advanced}</span>}
                </div>
              </div>
              {renderTestStatus("advanced")}
            </>
          )}
        </div>
      </section>

      <section aria-labelledby="settings-wemm-embedding">
        <h3 id="settings-wemm-embedding">向量模型（WeMM-Embedding）</h3>
        <div className="desktop-settings-group">
          <div className="desktop-settings-row">
            <div>
              <strong>启用向量召回</strong>
              <p>增强跨语言与长尾属性值的候选召回</p>
            </div>
            <div className="flex items-center gap-2">
              {settings.embeddingModel.enabled && (
                <StudioButton
                  className="studio-button"
                  disabled={testingTarget !== null}
                  onClick={() => void handleTest("embedding")}
                >
                  {testingTarget === "embedding" ? <LoaderCircle size={13} className="desktop-studio-spin" /> : <Eye size={13} />}
                  <span>{testingTarget === "embedding" ? "测试中…" : "连通性测试"}</span>
                </StudioButton>
              )}
              <Switch
                checked={Boolean(settings.embeddingModel.enabled)}
                onChange={(v) => {
                  markEdited();
                  setSettings({
                    ...settings,
                    embeddingModel: { ...settings.embeddingModel, enabled: v },
                  });
                  if (!v && timeoutErrors.embedding) {
                    setTimeoutErrors((prev) => {
                      const next = { ...prev };
                      delete next.embedding;
                      return next;
                    });
                  }
                }}
              />
            </div>
          </div>
          {settings.embeddingModel.enabled && (
            <>
              <div className="settings-model-grid settings-model-grid-embedding">
                <div className="pi-field">
                  <label>Base URL</label>
                  <input
                    className="desktop-field-input"
                    placeholder="http://127.0.0.1:8002/v1"
                    value={settings.embeddingModel.baseUrl}
                    onChange={(e) => {
                      markEdited();
                      setSettings({
                        ...settings,
                        embeddingModel: { ...settings.embeddingModel, baseUrl: e.target.value },
                      });
                    }}
                  />
                </div>
                <div className="pi-field">
                  <label>Model</label>
                  <input
                    className="desktop-field-input"
                    placeholder="tencent/WeMM-Embedding"
                    value={settings.embeddingModel.model}
                    onChange={(e) => {
                      markEdited();
                      setSettings({
                        ...settings,
                        embeddingModel: { ...settings.embeddingModel, model: e.target.value },
                      });
                    }}
                  />
                </div>
                <div className="pi-field">
                  <label>
                    API Key {settings.embeddingModel.hasApiKey ? `（已保存 ${settings.embeddingModel.apiKeyMasked}）` : ""}
                  </label>
                  <input
                    type="password"
                    className="desktop-field-input"
                    placeholder={settings.embeddingModel.hasApiKey ? "留空保持不变" : "EMPTY 或密钥"}
                    value={embApiKeyInput}
                    onChange={(e) => {
                      markEdited();
                      apiKeysRef.current.embedding = e.target.value;
                      setEmbApiKeyInput(e.target.value);
                    }}
                  />
                </div>
                <div className="pi-field">
                  <label>维度 (64~2048)</label>
                  <input
                    type="number"
                    min={64}
                    max={2048}
                    className="desktop-field-input tabular-nums"
                    value={settings.embeddingModel.dimensions ?? 512}
                    onChange={(e) => {
                      markEdited();
                      setSettings({
                        ...settings,
                        embeddingModel: {
                          ...settings.embeddingModel,
                          dimensions: Number(e.target.value) || 512,
                        },
                      });
                    }}
                  />
                </div>
                <div className="pi-field">
                  <label htmlFor="settings-embedding-timeout">超时时间（秒）</label>
                  <input
                    id="settings-embedding-timeout"
                    type="number"
                    min={TIMEOUT_MIN_SEC}
                    max={TIMEOUT_MAX_SEC}
                    step={1}
                    placeholder={String(DEFAULT_TIMEOUTS.embedding)}
                    aria-invalid={Boolean(timeoutErrors.embedding)}
                    className={`desktop-field-input tabular-nums${timeoutErrors.embedding ? " is-invalid" : ""}`}
                    value={embTimeoutInput}
                    onChange={(e) => {
                      markEdited();
                      setEmbTimeoutInput(e.target.value);
                      if (timeoutErrors.embedding) {
                        setTimeoutErrors((prev) => {
                          const next = { ...prev };
                          delete next.embedding;
                          return next;
                        });
                      }
                    }}
                  />
                  {timeoutErrors.embedding && <span className="pi-field-error">{timeoutErrors.embedding}</span>}
                </div>
              </div>
              {renderTestStatus("embedding")}
            </>
          )}
        </div>
      </section>

      <section aria-labelledby="settings-wemm-budget">
        <div className="desktop-settings-group">
          <div className="desktop-settings-row">
            <button
              type="button"
              className="pi-collapse-btn"
              id="settings-wemm-budget"
              onClick={() => setShowAdvanced((v) => !v)}
            >
              {showAdvanced ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
              <span>高级参数（图像像素预算与 Token 上限）</span>
            </button>
          </div>
          {showAdvanced && (
            <div className="settings-model-grid settings-model-grid-4">
              <div className="pi-field">
                <label>最大多图数</label>
                <input
                  type="number"
                  min={1}
                  max={16}
                  className="desktop-field-input"
                  value={settings.imageBudget.maxImages}
                  onChange={(e) => {
                    markEdited();
                    setSettings({
                      ...settings,
                      imageBudget: { ...settings.imageBudget, maxImages: Number(e.target.value) || 4 },
                    });
                  }}
                />
              </div>
              <div className="pi-field">
                <label>标准视觉像素上限</label>
                <input
                  type="number"
                  className="desktop-field-input"
                  value={settings.imageBudget.standardMaxPixels}
                  onChange={(e) => {
                    markEdited();
                    setSettings({
                      ...settings,
                      imageBudget: {
                        ...settings.imageBudget,
                        standardMaxPixels: Number(e.target.value) || 200704,
                      },
                    });
                  }}
                />
              </div>
              <div className="pi-field">
                <label>OCR 像素上限</label>
                <input
                  type="number"
                  className="desktop-field-input"
                  value={settings.imageBudget.ocrMaxPixels}
                  onChange={(e) => {
                    markEdited();
                    setSettings({
                      ...settings,
                      imageBudget: {
                        ...settings.imageBudget,
                        ocrMaxPixels: Number(e.target.value) || 1003520,
                      },
                    });
                  }}
                />
              </div>
              <div className="pi-field">
                <label>Max Completion Tokens</label>
                <input
                  type="number"
                  min={256}
                  max={32768}
                  className="desktop-field-input"
                  value={settings.defaultModel.maxCompletionTokens ?? 4096}
                  onChange={(e) => {
                    markEdited();
                    setSettings({
                      ...settings,
                      defaultModel: {
                        ...settings.defaultModel,
                        maxCompletionTokens: Number(e.target.value) || 4096,
                      },
                    });
                  }}
                />
              </div>
            </div>
          )}
        </div>
      </section>
    </div>
  );
}
