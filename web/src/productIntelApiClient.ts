const API_BASE = "/api/actuator/desktop/product-intel";

interface ErrorDetail {
  code?: string;
  message?: string;
  candidateId?: string;
  rowVersion?: number;
  blockedItems?: { candidateId: string; rawSurface: string; reason: string; code: string; meta?: { missingTokens?: string[] } }[];
  maintenanceJobId?: string;
}

const messages: Record<string, string> = {
  csrf_token_invalid: "会话令牌失效，请刷新页面后重试",
  csrf_subject_mismatch: "登录身份已变化，请刷新页面后重试",
  authentication_required: "请重新登录",
  forbidden_review_permission: "当前账号没有审核权限",
  forbidden_release_permission: "当前账号没有发布权限",
  ai_spot_check_forbidden: "抽查需由人工确认",
  ai_approval_restricted_section: "这些候选需要人工审批",
  candidate_version_conflict: "候选已被其他人修改，请刷新后核对",
  already_published_immutable: "候选已发布，无法再修改",
  same_key_multi_target_conflict: "同一写法已指定到其他概念",
  candidate_scope_mismatch: "请选择相同属性与品牌的候选",
  duplicate_concept_exists: "标准名或别名已存在，请指定到已有概念",
  retired_concept_resurrection_blocked: "该名称已停用，请换用其他标准名",
  disallowed_new_concept_attr: "该品类或属性不支持新建概念",
  idempotency_conflict: "提交内容已变化，请重新核对",
  batch_size_exceeded: "单次最多审核 500 条",
  reason_required: "请填写新建理由",
  r65_non_series_blocked: "该写法属于标志、花纹或泛称，不能作为系列",
  "Missing profile concept brand.": "该属性需要指定品牌",
  "Invalid profile concept brand.": "请核对品牌范围",
  "Invalid profile concept identity.": "标准名无效，请换用其他名称",
  "Invalid profile concept attribute, category or granularity.": "请核对属性和适用品类",
  maintenance_already_running: "方案维护中，请稍后再试",
  profile_maintenance: "方案维护中，暂时只读",
  stale_base_release: "生效版本已变化，请刷新后重试",
  preview_stale: "预览已过期，请重新预览",
  not_found: "记录不存在，请刷新后重试",
};

export function blockedReason(item: { code: string; reason: string }) {
  return messages[item.code] || item.reason;
}

export class ProductIntelError extends Error {
  constructor(readonly status: number, readonly detail: ErrorDetail) {
    const message = detail.message !== detail.code ? detail.message : undefined;
    const known = messages[detail.code ?? ""] || messages[message ?? ""];
    super(known || message || `请求失败（HTTP ${status}）`);
  }
}

function cookieToken() {
  return document.cookie.match(/(?:^|;\s*)ph_csrf_token=([^;]+)/)?.[1];
}

let renewal: Promise<void> | undefined;

async function ensureToken(rejected?: string) {
  // Other tabs and ordinary GETs may rotate the cookie while a 403 is in flight.
  const needsToken = () => {
    const current = cookieToken();
    return !current || current === rejected;
  };
  if (needsToken() && !renewal) {
    const refresh = async () => {
      if (needsToken()) await apiJson("/csrf-token");
    };
    async function renew() {
      try {
        if (navigator.locks) await navigator.locks.request("product-hub-csrf", refresh);
        else await refresh();
      } finally {
        renewal = undefined;
      }
    }
    renewal = renew();
  }
  await renewal;
}

export async function apiJson<T>(path: string, init: RequestInit = {}): Promise<T> {
  const write = !["GET", "HEAD"].includes((init.method ?? "GET").toUpperCase());
  const headers = new Headers(init.headers);
  if (init.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  let rejected: string | undefined;
  for (;;) {
    let token: string | undefined;
    if (write) {
      await ensureToken(rejected);
      // Only the browser's current cookie can match the header, never a cached response body.
      token = cookieToken();
      if (!token) throw new Error("无法读取会话令牌，请允许本站使用 Cookie");
      headers.set("X-Product-Hub-CSRF", token);
      headers.set("X-Requested-With", "fetch");
    }
    const response = await fetch(API_BASE + path, {
      ...init, headers, credentials: "same-origin", cache: "no-store", redirect: "error",
    });
    const text = await response.text();
    let data;
    try {
      data = text ? JSON.parse(text) : null;
    } catch {
      throw new Error(`服务响应异常（HTTP ${response.status}）`);
    }
    if (response.ok) {
      if (data === null && response.status !== 204) throw new Error("服务未返回处理结果");
      return data as T;
    }
    const raw = data?.detail;
    const detail: ErrorDetail = typeof raw === "string" ? { message: raw } : raw ?? {};
    // Only these two rejections occur before the handler can mutate anything.
    if (token && !rejected && response.status === 403 &&
        (detail.code === "csrf_token_invalid" || detail.code === "csrf_subject_mismatch")) {
      rejected = token;
      continue;
    }
    throw new ProductIntelError(response.status, detail);
  }
}
