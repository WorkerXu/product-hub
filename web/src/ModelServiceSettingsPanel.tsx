import { useCallback, useEffect, useState } from "react";
import { Switch } from "@arco-design/web-react";
import { Check, CheckCircle2, ChevronDown, ChevronRight, Eye, LoaderCircle, RefreshCw, XCircle } from "lucide-react";
import { StudioButton } from "@/components/ui/StudioButton";
import type { OperationNotice } from "./DesktopNotice";
import type { PiModelSettings } from "./productIntelTypes";

const API_BASE = "/desktop/product-intel";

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
  const [showAdvanced, setShowAdvanced] = useState(false);

  const loadSettings = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const data = await piApiJson<PiModelSettings>("/settings");
      setSettings(data);
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : "加载模型配置失败");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadSettings();
  }, [loadSettings]);

  const handleSave = async () => {
    if (!settings) return;
    setSaving(true);
    try {
      const updated = await piApiJson<PiModelSettings>("/settings", {
        method: "PUT",
        body: JSON.stringify({
          defaultModel: {
            baseUrl: settings.defaultModel.baseUrl,
            ...(defaultApiKeyInput.trim() ? { apiKey: defaultApiKeyInput.trim() } : {}),
            model: settings.defaultModel.model,
            maxCompletionTokens: Number(settings.defaultModel.maxCompletionTokens) || 4096,
            enablePrefixCacheOrdering: settings.defaultModel.enablePrefixCacheOrdering !== false,
          },
          advancedModel: {
            enabled: Boolean(settings.advancedModel.enabled),
            baseUrl: settings.advancedModel.baseUrl,
            ...(advApiKeyInput.trim() ? { apiKey: advApiKeyInput.trim() } : {}),
            model: settings.advancedModel.model,
            enableThinking: settings.advancedModel.enableThinking !== false,
            maxCompletionTokens: Number(settings.advancedModel.maxCompletionTokens) || 8192,
          },
          embeddingModel: {
            enabled: Boolean(settings.embeddingModel.enabled),
            baseUrl: settings.embeddingModel.baseUrl,
            ...(embApiKeyInput.trim() ? { apiKey: embApiKeyInput.trim() } : {}),
            model: settings.embeddingModel.model,
            dimensions: settings.embeddingModel.dimensions ? Number(settings.embeddingModel.dimensions) : 512,
          },
          imageBudget: settings.imageBudget,
        }),
      });
      setSettings(updated);
      setDefaultApiKeyInput("");
      setAdvApiKeyInput("");
      setEmbApiKeyInput("");
      onNotice({ state: "success", title: "模型配置已保存" });
    } catch (err) {
      onNotice({ state: "error", title: err instanceof Error ? err.message : "保存模型配置失败" });
    } finally {
      setSaving(false);
    }
  };

  const handleTest = async (target: TestTarget) => {
    if (!settings) return;
    setTestingTarget(target);
    try {
      const override =
        target === "default"
          ? {
              baseUrl: settings.defaultModel.baseUrl,
              model: settings.defaultModel.model,
              ...(defaultApiKeyInput.trim() ? { apiKey: defaultApiKeyInput.trim() } : {}),
            }
          : target === "advanced"
            ? {
                enabled: true,
                baseUrl: settings.advancedModel.baseUrl,
                model: settings.advancedModel.model,
                ...(advApiKeyInput.trim() ? { apiKey: advApiKeyInput.trim() } : {}),
              }
            : {
                enabled: true,
                baseUrl: settings.embeddingModel.baseUrl,
                model: settings.embeddingModel.model,
                dimensions: settings.embeddingModel.dimensions ? Number(settings.embeddingModel.dimensions) : 512,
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
          <div className="settings-model-grid">
            <div className="pi-field">
              <label>Base URL</label>
              <input
                className="desktop-field-input"
                placeholder="http://127.0.0.1:8000/v1"
                value={settings.defaultModel.baseUrl}
                onChange={(e) =>
                  setSettings({
                    ...settings,
                    defaultModel: { ...settings.defaultModel, baseUrl: e.target.value },
                  })
                }
              />
            </div>
            <div className="pi-field">
              <label>Model</label>
              <input
                className="desktop-field-input"
                placeholder="tencent/WeMM-Ecom-2B"
                value={settings.defaultModel.model}
                onChange={(e) =>
                  setSettings({
                    ...settings,
                    defaultModel: { ...settings.defaultModel, model: e.target.value },
                  })
                }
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
                onChange={(e) => setDefaultApiKeyInput(e.target.value)}
              />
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
                onChange={(v) =>
                  setSettings({
                    ...settings,
                    advancedModel: { ...settings.advancedModel, enabled: v },
                  })
                }
              />
            </div>
          </div>
          {settings.advancedModel.enabled && (
            <>
              <div className="settings-model-grid">
                <div className="pi-field">
                  <label>Base URL</label>
                  <input
                    className="desktop-field-input"
                    placeholder="http://127.0.0.1:8001/v1"
                    value={settings.advancedModel.baseUrl}
                    onChange={(e) =>
                      setSettings({
                        ...settings,
                        advancedModel: { ...settings.advancedModel, baseUrl: e.target.value },
                      })
                    }
                  />
                </div>
                <div className="pi-field">
                  <label>Model</label>
                  <input
                    className="desktop-field-input"
                    placeholder="tencent/WeMM-Ecom-9B"
                    value={settings.advancedModel.model}
                    onChange={(e) =>
                      setSettings({
                        ...settings,
                        advancedModel: { ...settings.advancedModel, model: e.target.value },
                      })
                    }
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
                    onChange={(e) => setAdvApiKeyInput(e.target.value)}
                  />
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
                onChange={(v) =>
                  setSettings({
                    ...settings,
                    embeddingModel: { ...settings.embeddingModel, enabled: v },
                  })
                }
              />
            </div>
          </div>
          {settings.embeddingModel.enabled && (
            <>
              <div className="settings-model-grid settings-model-grid-4">
                <div className="pi-field">
                  <label>Base URL</label>
                  <input
                    className="desktop-field-input"
                    placeholder="http://127.0.0.1:8002/v1"
                    value={settings.embeddingModel.baseUrl}
                    onChange={(e) =>
                      setSettings({
                        ...settings,
                        embeddingModel: { ...settings.embeddingModel, baseUrl: e.target.value },
                      })
                    }
                  />
                </div>
                <div className="pi-field">
                  <label>Model</label>
                  <input
                    className="desktop-field-input"
                    placeholder="tencent/WeMM-Embedding"
                    value={settings.embeddingModel.model}
                    onChange={(e) =>
                      setSettings({
                        ...settings,
                        embeddingModel: { ...settings.embeddingModel, model: e.target.value },
                      })
                    }
                  />
                </div>
                <div className="pi-field">
                  <label>维度 (64~2048)</label>
                  <input
                    type="number"
                    min={64}
                    max={2048}
                    className="desktop-field-input"
                    value={settings.embeddingModel.dimensions ?? 512}
                    onChange={(e) =>
                      setSettings({
                        ...settings,
                        embeddingModel: {
                          ...settings.embeddingModel,
                          dimensions: Number(e.target.value) || 512,
                        },
                      })
                    }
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
                    onChange={(e) => setEmbApiKeyInput(e.target.value)}
                  />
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
                  onChange={(e) =>
                    setSettings({
                      ...settings,
                      imageBudget: { ...settings.imageBudget, maxImages: Number(e.target.value) || 4 },
                    })
                  }
                />
              </div>
              <div className="pi-field">
                <label>标准视觉像素上限</label>
                <input
                  type="number"
                  className="desktop-field-input"
                  value={settings.imageBudget.standardMaxPixels}
                  onChange={(e) =>
                    setSettings({
                      ...settings,
                      imageBudget: {
                        ...settings.imageBudget,
                        standardMaxPixels: Number(e.target.value) || 200704,
                      },
                    })
                  }
                />
              </div>
              <div className="pi-field">
                <label>OCR 像素上限</label>
                <input
                  type="number"
                  className="desktop-field-input"
                  value={settings.imageBudget.ocrMaxPixels}
                  onChange={(e) =>
                    setSettings({
                      ...settings,
                      imageBudget: {
                        ...settings.imageBudget,
                        ocrMaxPixels: Number(e.target.value) || 1003520,
                      },
                    })
                  }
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
                  onChange={(e) =>
                    setSettings({
                      ...settings,
                      defaultModel: {
                        ...settings.defaultModel,
                        maxCompletionTokens: Number(e.target.value) || 4096,
                      },
                    })
                  }
                />
              </div>
            </div>
          )}
        </div>
      </section>
    </div>
  );
}
