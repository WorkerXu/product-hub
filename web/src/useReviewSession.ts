import { useCallback, useEffect, useRef, useState } from "react";
import { apiJson, ProductIntelError } from "./productIntelApiClient";
import { reviewPath, useReviewRequest } from "./productIntelReviewApi";
import type { ReviewJob, ReviewStatus } from "./productIntelReviewTypes";

export function useReviewSession(profileId: string, active: boolean, knownLock: string | null | undefined, refreshProfiles: () => Promise<void>) {
  const [revision, setRevision] = useState(0);
  const [tracked, setTracked] = useState<{ profileId: string; job: ReviewJob }>();
  const [pollError, setPollError] = useState<Error>();
  const [attempt, setAttempt] = useState(0);
  const job = tracked?.profileId === profileId ? tracked.job : undefined;
  const cache = useRef(new Map<string, unknown>()).current;
  const refresh = useCallback(() => {
    cache.clear();
    setRevision(n => n + 1);
  }, [cache]);
  const observing = Boolean(profileId && (active || knownLock || (job && job.status !== "completed")));
  const status = useReviewRequest<ReviewStatus>(observing ? reviewPath("status", profileId, { reviewStatus: "pending" }) : null, { cache, revision });
  const maintenance = status.data?.maintenance;
  const runningId = job && (job.status === "running" || job.status === "queued") ? job.id : undefined;
  const locked = Boolean(runningId || maintenance || (!status.data && (knownLock || job?.status === "failed")));

  useEffect(() => {
    setTracked(undefined);
    setPollError(undefined);
    cache.clear();
  }, [profileId, cache]);

  useEffect(() => {
    if (!maintenance || runningId || job?.id === maintenance.id) return;
    setTracked({ profileId, job: maintenance });
    setPollError(undefined);
  }, [profileId, maintenance, runningId, job?.id]);

  useEffect(() => {
    if (!profileId || runningId) return;
    const check = () => {
      if (document.hidden) return;
      if (observing) status.retry();
      else void refreshProfiles().catch(() => {});
    };
    const timer = window.setInterval(check, 15000);
    window.addEventListener("focus", check);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener("focus", check);
    };
  }, [profileId, runningId, observing, refreshProfiles, status.retry]);

  useEffect(() => {
    if (!runningId) return;
    const jobPath = "/jobs/" + encodeURIComponent(runningId);
    const controller = new AbortController();
    let timer: number;
    async function poll() {
      try {
        const current = await apiJson<ReviewJob>(jobPath, { signal: controller.signal });
        if (controller.signal.aborted) return;
        setPollError(undefined);
        setTracked({ profileId, job: current });
        if (current.status === "running" || current.status === "queued") {
          timer = window.setTimeout(poll, 800);
        } else {
          // The next render owns these reads. Stopping the poll cannot cancel them.
          refresh();
          void refreshProfiles().catch(() => status.retry());
        }
      } catch (error) {
        if (!controller.signal.aborted) setPollError(error as Error);
      }
    }
    void poll();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [profileId, runningId, attempt, refresh, refreshProfiles, status.retry]);

  function track(id: string, operation: ReviewJob["operation"]) {
    setPollError(undefined);
    setTracked({ profileId, job: { id, operation, status: "running" } });
    refresh();
  }

  function checkLock(error: unknown) {
    if (error instanceof ProductIntelError && (error.status === 503 || error.status === 409)) refresh();
  }

  return {
    status, revision, refresh, locked, track, checkLock,
    job: runningId ? job : maintenance ?? job,
    pollError: runningId ? pollError : undefined,
    retryPoll: () => setAttempt(n => n + 1),
  };
}

export type ReviewSession = ReturnType<typeof useReviewSession>;
