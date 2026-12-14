import { useCallback, useEffect, useRef, useState } from "react";
import { apiJson } from "./productIntelApiClient";
import type { Candidate, Decision, Preview, ReleaseScope } from "./productIntelReviewTypes";

type Query = Record<string, string | number | boolean | undefined>;

export function reviewPath(endpoint: string, profileId: string, filters: Query = {}) {
  const query = new URLSearchParams({ profileId, allowDuringMaintenance: "true" });
  for (const [key, value] of Object.entries(filters)) {
    if (value !== undefined) query.set(key, String(value));
  }
  return `/review/${endpoint}?${query}`;
}

function key() {
  return Array.from(crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16).padStart(8, "0")).join("");
}

export function decide(profileId: string, baseReleaseId: string | null, rows: Candidate[], decision: Decision, reason: string) {
  const batch = {
    profileId, baseReleaseId, reason, idempotencyKey: key(),
    candidateIds: rows.map(row => row.id),
    expectedRowVersions: Object.fromEntries(rows.map(row => [row.id, row.rowVersion])),
  };
  let path = "/review/decisions";
  let body: object = { ...batch, ...decision };
  if (decision.action === "create") {
    path = "/review/concepts";
    const { attrCode, brandScope } = rows[0];
    const { canonicalName, applicableCategories, allowedFields } = decision;
    body = { ...batch, attrCode, brandScope, canonicalName, applicableCategories, allowedFields };
  } else if (decision.action === "spot-check") {
    path = "/review/spot-check";
    body = batch;
  }
  return apiJson<{ updatedCount: number }>(path, { method: "POST", body: JSON.stringify(body) });
}

export function startRelease(scope: ReleaseScope, preview: Preview, reason: string) {
  const { mode, profileId, baseReleaseId, candidateIds, targetReleaseId } = scope;
  const args = { profileId, baseReleaseId, reason, previewFingerprint: preview.previewFingerprint, idempotencyKey: key() };
  const rollback = mode === "rollback";
  const path = rollback ? `/review/releases/${encodeURIComponent(targetReleaseId!)}/rollback` : "/review/releases";
  const payload = rollback ? args : { ...args, releaseId: preview.toReleaseId, candidateIds };
  return apiJson<{ jobId: string }>(path, { method: "POST", body: JSON.stringify(payload) });
}

export function useDebounced(value: string) {
  const [text, setText] = useState(value);
  useEffect(() => {
    if (!value) {
      setText("");
      return;
    }
    const timer = window.setTimeout(() => setText(value), 150);
    return () => window.clearTimeout(timer);
  }, [value]);
  // Reset clears the query and the other filters in the same render.
  return value ? text : "";
}

export type ReviewCache = Map<string, unknown>;
interface Result<T> {
  key: string;
  cache?: ReviewCache;
  data?: T;
  error?: Error;
}

// Paths include the scope and filters. Replace the cache on a release change or explicit refresh.
export function useReviewRequest<T>(path: string | null, options: {
  cache?: ReviewCache;
  revision?: number;
  body?: string;
} = {}) {
  const { cache, revision, body } = options;
  const [attempt, setAttempt] = useState(0);
  const generation = useRef(0);
  const requestKey = JSON.stringify([path, body, revision, attempt]);
  const [result, setResult] = useState<Result<T>>();
  useEffect(() => {
    if (!path) return;
    const controller = new AbortController();
    const seq = ++generation.current;
    const signal = controller.signal;
    const init = body ? { method: "POST", body, signal } : { signal };
    apiJson<T>(path, init).then(data => {
      if (signal.aborted || seq !== generation.current) return;
      if (cache) {
        cache.delete(path);
        cache.set(path, data);
        if (cache.size > 100) cache.delete(cache.keys().next().value!);
      }
      setResult({ key: requestKey, cache, data });
    }, error => {
      if (!signal.aborted && seq === generation.current) setResult({ key: requestKey, cache, error });
    });
    return () => controller.abort();
  }, [path, body, requestKey, cache]);

  const current = result?.key === requestKey && result.cache === cache ? result : undefined;
  const cached = path ? cache?.get(path) as T | undefined : undefined;
  return {
    data: current?.data ?? cached,
    pending: Boolean(path && !current),
    error: current?.error,
    retry: useCallback(() => setAttempt(n => n + 1), []),
  };
}
