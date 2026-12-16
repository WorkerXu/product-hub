export const CSRF_COOKIE_NAME = "ph_csrf_token";
export const CSRF_HEADER_NAME = "X-Product-Hub-CSRF";
export const CSRF_TOKEN_ENDPOINT = "/api/actuator/desktop/csrf-token";

const CSRF_LOCK_NAME = "product-hub-csrf";
const WRITE_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);
const RETRYABLE_CSRF_CODES = new Set(["csrf_token_invalid", "csrf_subject_mismatch"]);

let inFlightRenewal: Promise<void> | undefined;

export function readCsrfCookie(): string | undefined {
  if (typeof document === "undefined") return undefined;
  return document.cookie.match(/(?:^|;\s*)ph_csrf_token=([^;]+)/)?.[1];
}

function resolveRequestMethod(input: RequestInfo | URL, init?: RequestInit): string {
  if (init?.method) return init.method.toUpperCase();
  if (typeof Request !== "undefined" && input instanceof Request && input.method) {
    return input.method.toUpperCase();
  }
  return "GET";
}

function isSameOriginInput(input: RequestInfo | URL): boolean {
  if (typeof window === "undefined") return true;
  const raw =
    typeof input === "string"
      ? input
      : input instanceof URL
        ? input.href
        : input.url;
  try {
    return new URL(raw, window.location.href).origin === window.location.origin;
  } catch {
    return false;
  }
}

async function readCsrfErrorCode(response: Response): Promise<string | undefined> {
  if (response.status !== 403) return undefined;
  try {
    const data = await response.clone().json();
    const code = data?.detail?.code;
    return typeof code === "string" ? code : undefined;
  } catch {
    return undefined;
  }
}

function isReplayableBody(body: BodyInit | null | undefined): boolean {
  if (body == null) return true;
  if (typeof ReadableStream !== "undefined" && body instanceof ReadableStream) {
    return false;
  }
  return true;
}

export async function ensureCsrfToken(rejected?: string): Promise<void> {
  // Other tabs and ordinary GETs may rotate the cookie while a 403 is in flight.
  const needsToken = () => {
    const current = readCsrfCookie();
    return !current || current === rejected;
  };
  if (!needsToken()) return;
  if (!inFlightRenewal) {
    const refresh = async () => {
      if (!needsToken()) return;
      const response = await fetch(CSRF_TOKEN_ENDPOINT, {
        method: "GET",
        credentials: "same-origin",
        cache: "no-store",
        redirect: "error",
      });
      if (!response.ok) {
        if (response.status === 401) {
          throw new Error("请重新登录");
        }
        throw new Error(`无法获取会话令牌（HTTP ${response.status}）`);
      }
    };
    const renew = async () => {
      try {
        if (typeof navigator !== "undefined" && navigator.locks) {
          await navigator.locks.request(CSRF_LOCK_NAME, refresh);
        } else {
          await refresh();
        }
      } finally {
        inFlightRenewal = undefined;
      }
    };
    inFlightRenewal = renew();
  }
  await inFlightRenewal;
}

/**
 * Low-level same-origin fetch wrapper that transparently attaches the
 * double-submit CSRF header (`X-Product-Hub-CSRF`) for all mutating requests
 * and retries once on `csrf_token_invalid` / `csrf_subject_mismatch`.
 *
 * When a valid `ph_csrf_token` cookie is already present in `document.cookie`,
 * this function invokes `fetch` synchronously (zero extra async round-trips),
 * keeping unload `keepalive: true` requests reliable.
 */
export async function csrfFetch(input: RequestInfo | URL, init: RequestInit = {}): Promise<Response> {
  if (!isSameOriginInput(input)) {
    return fetch(input, init);
  }

  const method = resolveRequestMethod(input, init);
  const credentials = init.credentials ?? "same-origin";
  if (!WRITE_METHODS.has(method)) {
    return fetch(input, { ...init, credentials });
  }

  const baseHeaders = new Headers(
    init.headers ?? (typeof Request !== "undefined" && input instanceof Request ? input.headers : undefined),
  );
  const canRetry = !init.keepalive && isReplayableBody(init.body);
  let rejected: string | undefined;

  for (;;) {
    let token = readCsrfCookie();
    if (!token || token === rejected) {
      if (init.keepalive && !token) {
        // Page unload/visibilitychange cannot block on async renewal; proceed best-effort.
        return fetch(input, { ...init, headers: baseHeaders, credentials });
      }
      await ensureCsrfToken(rejected);
      // Only the browser's current cookie can match the header, never a cached response body.
      token = readCsrfCookie();
      if (!token) {
        throw new Error("无法读取会话令牌，请允许本站使用 Cookie");
      }
    }

    const headers = new Headers(baseHeaders);
    headers.set(CSRF_HEADER_NAME, token);
    if (!headers.has("X-Requested-With")) {
      headers.set("X-Requested-With", "fetch");
    }

    const response = await fetch(input, { ...init, headers, credentials });
    if (canRetry && !rejected && response.status === 403) {
      const code = await readCsrfErrorCode(response);
      if (code && RETRYABLE_CSRF_CODES.has(code)) {
        rejected = token;
        continue;
      }
    }
    return response;
  }
}
