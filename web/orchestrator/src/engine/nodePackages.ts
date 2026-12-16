import { useSyncExternalStore } from "react";
import { t } from "@/i18n";
import {
  loadExtensionSpecs,
  type BundleV2TestResult,
  type ConfigProfileDetail,
  type NodeBundleV2,
  type NodeCatalog,
  type NodePackageMeta,
  type PackageInspectResult,
} from "@/protocol/types";
import { csrfFetch } from "@desktop/csrfClient";

let catalog: NodeCatalog | null = null;
const listeners = new Set<() => void>();

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export function useNodeCatalog() {
  return useSyncExternalStore(subscribe, () => catalog);
}

export function getLatestNodeCatalog() {
  return catalog;
}

function updateCatalog(next: NodeCatalog) {
  if (JSON.stringify(catalog) === JSON.stringify(next)) return;
  loadExtensionSpecs(next);
  catalog = next;
  listeners.forEach(listener => listener());
}

const API = "/api/actuator";

export async function checkedResponse(response: Response) {
  if (!response.ok) {
    const data = await response.json().catch(() => null);
    const detail = data?.detail;
    throw new Error(typeof detail === "string" ? detail
      : Array.isArray(detail) ? detail.map(item => [item.loc?.slice(1).join("."), item.msg].filter(Boolean).join(" · ")).join("\n")
      : t("Actuator 暂未提供节点管理服务。"));
  }
  return response;
}

export async function refreshNodeCatalog(signal?: AbortSignal) {
  const current = catalog;
  const response = await checkedResponse(await csrfFetch(`${API}/protocol/node-specs`, { signal, cache: "no-store" }));
  const next: NodeCatalog = await response.json();
  if (!signal?.aborted && current === catalog) updateCatalog(next);
}

export async function fetchNodeManagerPackages(signal?: AbortSignal): Promise<NodeCatalog> {
  const response = await checkedResponse(await csrfFetch(`${API}/node-manager/packages`, { signal, cache: "no-store" }));
  const data = await response.json();
  const next: NodeCatalog = data.catalog ?? data;
  if (!signal?.aborted) updateCatalog(next);
  return next;
}

export async function setPackageEnabled(packageId: string, enabled: boolean): Promise<NodeCatalog> {
  const response = await checkedResponse(await csrfFetch(`${API}/node-manager/packages/${encodeURIComponent(packageId)}/enabled`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled }),
  }));
  const data: { catalog: NodeCatalog } = await response.json();
  updateCatalog(data.catalog);
  return data.catalog;
}

export async function setNodeEnabled(nodeType: string, enabled: boolean): Promise<NodeCatalog> {
  const response = await checkedResponse(await csrfFetch(`${API}/node-manager/nodes/${encodeURIComponent(nodeType)}/enabled`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled }),
  }));
  const data: { catalog: NodeCatalog } = await response.json();
  updateCatalog(data.catalog);
  return data.catalog;
}

export interface SaveProfilePayload {
  name: string;
  values: Record<string, any>;
  isDefault?: boolean;
  enableAfterSave?: boolean;
  clearSecrets?: string[];
  testResult?: { status: "ok" | "error"; error?: string | null } | null;
}

export async function saveConfigProfile(
  targetId: string,
  profileId: string,
  payload: SaveProfilePayload,
): Promise<{ profile: ConfigProfileDetail; catalog: NodeCatalog }> {
  const response = await checkedResponse(await csrfFetch(
    `${API}/node-manager/configs/${encodeURIComponent(targetId)}/profiles/${encodeURIComponent(profileId || "new")}`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  ));
  const data: { profile: ConfigProfileDetail; catalog: NodeCatalog } = await response.json();
  updateCatalog(data.catalog);
  return data;
}

export async function deleteConfigProfile(targetId: string, profileId: string): Promise<NodeCatalog> {
  const response = await checkedResponse(await csrfFetch(
    `${API}/node-manager/configs/${encodeURIComponent(targetId)}/profiles/${encodeURIComponent(profileId)}`,
    { method: "DELETE" },
  ));
  const data: { catalog: NodeCatalog } = await response.json();
  updateCatalog(data.catalog);
  return data.catalog;
}

export async function testConfigProfile(
  targetId: string,
  values: Record<string, any>,
  profileId?: string | null,
  clearSecrets?: string[],
): Promise<{ ok: boolean; status: "ok" | "error"; detail: string; error?: string | null; latencyMs: number; catalog: NodeCatalog }> {
  const response = await checkedResponse(await csrfFetch(
    `${API}/node-manager/configs/${encodeURIComponent(targetId)}/test`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        values,
        profileId: profileId || null,
        clearSecrets: clearSecrets ?? [],
      }),
    },
  ));
  const data = await response.json();
  if (data.catalog) updateCatalog(data.catalog);
  return data;
}

export async function installNodePackage(blob: Blob) {
  const response = await checkedResponse(await csrfFetch(`${API}/node-packages`, {
    method: "POST", body: blob, headers: { "Content-Type": "application/zip" },
  }));
  const result: { type: string; catalog: NodeCatalog } = await response.json();
  updateCatalog(result.catalog);
  return result.type;
}

export async function inspectNodePackage(blob: Blob): Promise<PackageInspectResult> {
  const response = await checkedResponse(await csrfFetch(`${API}/node-packages/inspect`, { method: "POST", body: blob }));
  return response.json();
}

export async function removeNodePackage(type: string) {
  const response = await checkedResponse(await csrfFetch(`${API}/node-packages/${encodeURIComponent(type)}`, { method: "DELETE" }));
  updateCatalog(await response.json());
}

export async function removeCustomBundle(packageId: string): Promise<NodeCatalog> {
  const response = await checkedResponse(await csrfFetch(`${API}/node-packages/bundle/${encodeURIComponent(packageId)}`, {
    method: "DELETE",
  }));
  const data: { deleted: string; catalog: NodeCatalog } = await response.json();
  updateCatalog(data.catalog);
  return data.catalog;
}

export async function fetchCustomBundleV2(packageId: string): Promise<NodeBundleV2> {
  const response = await checkedResponse(await csrfFetch(`${API}/node-packages/v2/${encodeURIComponent(packageId)}`, {
    cache: "no-store",
  }));
  return response.json();
}

export async function installCustomBundleV2(
  bundle: NodeBundleV2,
  allowOverwrite = false,
): Promise<{ packageId: string; version: string; nodeTypes: string[]; catalog: NodeCatalog }> {
  const response = await checkedResponse(await csrfFetch(`${API}/node-packages/v2/install`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ bundle, allowOverwrite }),
  }));
  const data = await response.json();
  updateCatalog(data.catalog);
  return data;
}

export async function exportCustomBundleV2(bundle: NodeBundleV2): Promise<Blob> {
  const response = await checkedResponse(await csrfFetch(`${API}/node-packages/v2/export`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(bundle),
  }));
  return response.blob();
}

export async function downloadInstalledPackageGfn(packageId: string, filenameFallback?: string) {
  const response = await checkedResponse(await csrfFetch(`${API}/node-packages/bundle/${encodeURIComponent(packageId)}/export`, {
    cache: "no-store",
  }));
  const blob = await response.blob();
  const disp = response.headers.get("content-disposition") || "";
  const matched = /filename="?([^"]+)"?/i.exec(disp);
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = matched?.[1] || filenameFallback || `${packageId}.gfn`;
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export async function testCustomBundleV2(payload: {
  bundle: NodeBundleV2;
  nodeId: string;
  inputs?: Record<string, any>;
  configValues?: Record<string, any> | null;
  sessionId?: string | null;
}): Promise<BundleV2TestResult> {
  const response = await checkedResponse(await csrfFetch(`${API}/node-packages/v2/test`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  }));
  return response.json();
}

export async function postNodeDraft(action: "export" | "test", payload: unknown) {
  return checkedResponse(await csrfFetch(`${API}/node-packages/${action}`, {
    method: "POST", body: JSON.stringify(payload), headers: { "Content-Type": "application/json" },
  }));
}

export function findPackageForTarget(packages: NodePackageMeta[] | undefined, target?: string | null): NodePackageMeta | undefined {
  if (!packages?.length || !target) return undefined;
  return packages.find((p) => p.id === target || p.nodeTypes.includes(target));
}

export interface CloakProfileRecord {
  slug: string;
  name: string;
  seed: number;
  platform: string;
  note?: string;
  path: string;
  createdAt?: string | null;
  lastUsedAt?: string | null;
  sizeBytes?: number;
  locked?: boolean;
}

export interface CloakProfileListResponse {
  vaultDir: string;
  profiles: CloakProfileRecord[];
}

export async function fetchCloakProfiles(signal?: AbortSignal): Promise<CloakProfileListResponse> {
  const response = await checkedResponse(await csrfFetch(`${API}/node-manager/cloak/profiles`, {
    signal,
    cache: "no-store",
  }));
  return response.json();
}

export async function createCloakProfile(payload: {
  name: string;
  seed?: number | null;
  platform?: string;
  note?: string;
}): Promise<CloakProfileListResponse & { profile: CloakProfileRecord }> {
  const response = await checkedResponse(await csrfFetch(`${API}/node-manager/cloak/profiles`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  }));
  return response.json();
}

export async function resetCloakProfileSeed(
  slug: string,
  seed?: number | null,
): Promise<CloakProfileListResponse & { profile: CloakProfileRecord }> {
  const response = await checkedResponse(await csrfFetch(
    `${API}/node-manager/cloak/profiles/${encodeURIComponent(slug)}/reset-seed`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(seed != null ? { seed } : {}),
    },
  ));
  return response.json();
}

export async function deleteCloakProfile(slug: string): Promise<CloakProfileListResponse> {
  const response = await checkedResponse(await csrfFetch(
    `${API}/node-manager/cloak/profiles/${encodeURIComponent(slug)}`,
    { method: "DELETE" },
  ));
  return response.json();
}
