import { t } from "@/i18n";

export type ProxyProtocol = "http" | "https" | "socks5" | "socks5h" | "socks4";
export type ProxyDispatchMode = "inherit" | "default" | "profile" | "direct";

export interface ProxyTestResult {
  ok: boolean;
  ipv4?: string | null;
  ipv6?: string | null;
  ipv4LatencyMs?: number | null;
  ipv6LatencyMs?: number | null;
  latencyMs?: number | null;
  countryCode?: string | null;
  region?: string | null;
  city?: string | null;
  timezone?: string | null;
  checkedAt?: string | null;
  error?: string | null;
}

export interface DesktopProxyProfile {
  id: string;
  name: string;
  protocol: ProxyProtocol;
  host: string;
  port: number;
  username: string;
  hasPassword: boolean;
  passwordMasked: string;
  bypass: string;
  groupName: string;
  enabled: boolean;
  isDefault: boolean;
  lastTest?: ProxyTestResult | null;
  createdAt: string;
  updatedAt: string;
}

export const PROXY_PROTOCOL_OPTIONS: ReadonlyArray<{ value: ProxyProtocol; label: string }> = [
  { value: "http", label: "HTTP" },
  { value: "https", label: "HTTPS" },
  { value: "socks5", label: "SOCKS5" },
  { value: "socks5h", label: "SOCKS5H (远程DNS)" },
  { value: "socks4", label: "SOCKS4" },
];

export const PROXY_DISPATCH_MODE_OPTIONS: ReadonlyArray<{ value: ProxyDispatchMode; label: string }> = [
  { value: "inherit", label: "跟随流程配置" },
  { value: "default", label: "使用默认代理" },
  { value: "profile", label: "指定代理网络" },
  { value: "direct", label: "强制直连（跳过代理）" },
];

export interface ParsedProxyDraft {
  name?: string;
  protocol: ProxyProtocol;
  host: string;
  port: number;
  username: string;
  password: string;
}

function normalizeProtocol(raw: string): ProxyProtocol {
  const clean = raw.trim().toLowerCase();
  if (clean === "socks") return "socks5";
  if (clean === "http" || clean === "https" || clean === "socks5" || clean === "socks5h" || clean === "socks4") {
    return clean;
  }
  throw new Error(t("不支持的代理协议：{protocol}").replace("{protocol}", () => raw));
}

function validHostPort(host: string, port: number) {
  if (!host || /\s/.test(host)) {
    throw new Error(t("代理主机地址无效。"));
  }
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error(t("代理端口必须在 1–65535 之间。"));
  }
}

export function parseSingleProxyLine(
  raw: string,
  defaultProtocol: ProxyProtocol = "http",
): ParsedProxyDraft {
  let text = raw.trim();
  if (!text) {
    throw new Error(t("请输入代理地址或连接串。"));
  }
  let name: string | undefined;
  const pipeIdx = text.indexOf("|");
  if (pipeIdx > 0) {
    const aliasPart = text.slice(0, pipeIdx);
    const restPart = text.slice(pipeIdx + 1).trim();
    if (restPart && !aliasPart.includes("://") && !aliasPart.includes("@")) {
      name = aliasPart.trim() || undefined;
      text = restPart;
    }
  }

  if (text.includes("://")) {
    const schemeEnd = text.indexOf("://");
    const proto = normalizeProtocol(text.slice(0, schemeEnd));
    let parsedUrl: URL;
    try {
      parsedUrl = new URL(`http://${text.slice(schemeEnd + 3)}`);
    } catch {
      throw new Error(t("无法解析代理 URL 格式。"));
    }
    const host = parsedUrl.hostname.replace(/^\[|\]$/g, "");
    const port = Number(parsedUrl.port || 0);
    validHostPort(host, port);
    return {
      name,
      protocol: proto,
      host,
      port,
      username: decodeURIComponent(parsedUrl.username || ""),
      password: decodeURIComponent(parsedUrl.password || ""),
    };
  }

  if (text.includes("@")) {
    let parsedUrl: URL;
    try {
      parsedUrl = new URL(`http://${text}`);
    } catch {
      throw new Error(t("无法解析 user:pass@host:port 格式。"));
    }
    const host = parsedUrl.hostname.replace(/^\[|\]$/g, "");
    const port = Number(parsedUrl.port || 0);
    validHostPort(host, port);
    return {
      name,
      protocol: defaultProtocol,
      host,
      port,
      username: decodeURIComponent(parsedUrl.username || ""),
      password: decodeURIComponent(parsedUrl.password || ""),
    };
  }

  const ipv6Match = text.match(/^\[([0-9a-fA-F:]+)\]:(\d{1,5})(?::([^:]*):(.*))?$/);
  if (ipv6Match) {
    const host = ipv6Match[1];
    const port = Number(ipv6Match[2]);
    validHostPort(host, port);
    return {
      name,
      protocol: defaultProtocol,
      host,
      port,
      username: ipv6Match[3] || "",
      password: ipv6Match[4] || "",
    };
  }

  const parts = text.split(":");
  if (parts.length === 2) {
    const host = parts[0].trim();
    const port = Number(parts[1].trim());
    validHostPort(host, port);
    return { name, protocol: defaultProtocol, host, port, username: "", password: "" };
  }
  if (parts.length >= 4) {
    const host = parts[0].trim();
    const port = Number(parts[1].trim());
    const username = parts[2].trim();
    const password = parts.slice(3).join(":");
    validHostPort(host, port);
    return { name, protocol: defaultProtocol, host, port, username, password };
  }
  throw new Error(t("无法识别的代理格式，支持 protocol://user:pass@host:port 或 host:port:user:pass。"));
}

export function formatProxyGeo(test?: ProxyTestResult | null): string {
  if (!test) return "—";
  const parts = [test.countryCode, test.region, test.city].filter(Boolean);
  if (parts.length > 0) return parts.join(" · ");
  if (test.timezone) return test.timezone;
  return "—";
}
