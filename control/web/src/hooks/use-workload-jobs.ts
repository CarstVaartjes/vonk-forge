import { useCallback, useEffect, useRef, useState } from "react";
import type { ArtifactJob, ArtifactJobInterface, ControlApi } from "../api/types";
import { jobInterfacesOf } from "../lib/artifact-job";
import { safeErrorText } from "../lib/error-display";
import { usePolling } from "./use-polling";

/** What the Overview reads for a workload: its recipe revision, and the jobs of its run. */
export type JobWorkloadApi = Pick<ControlApi, "recipeDetail" | "artifactJobsForRun">;

const POLL_MS = 5000;
const RECENT = 5;

/**
 * What a workload serves: unread until its recipe has been read (it is read again every few seconds until
 * it is, and `error` says why not), chat for a model recipe, jobs for a recipe that takes jobs.
 */
export const WorkloadKind = { UNREAD: "unread", CHAT: "chat", JOBS: "jobs" } as const;

export type JobWorkload =
  | { kind: typeof WorkloadKind.UNREAD; error?: string }
  | { kind: typeof WorkloadKind.CHAT }
  | {
      kind: typeof WorkloadKind.JOBS;
      /** The running recipe revision, for its page. */
      revision: string;
      interface: ArtifactJobInterface;
      /** The run's latest jobs: undefined while they load, the message of a read that failed. */
      jobs: ArtifactJob[] | string | undefined;
    };

function canRead(api: Partial<JobWorkloadApi> | undefined): api is JobWorkloadApi {
  return Boolean(api?.recipeDetail && api.artifactJobsForRun);
}

/**
 * A recipe takes jobs when it declares interfaces and none is the chat one; the typed interface decides,
 * never a name. Without `api` (or a revision to read) the workload is a model.
 */
export function useJobWorkload(
  api: Partial<JobWorkloadApi> | undefined,
  unit: { runId: string; recipeRevisionId: string | null },
): JobWorkload {
  const { runId, recipeRevisionId } = unit;
  const [state, setState] = useState<JobWorkload>({ kind: WorkloadKind.UNREAD });
  // The recipe's job interface once read; a new run or revision reads the recipe again.
  const job = useRef<{ interface: ArtifactJobInterface } | undefined>(undefined);
  const reads = canRead(api) && recipeRevisionId ? api : undefined;
  useEffect(() => {
    job.current = undefined;
    setState({ kind: WorkloadKind.UNREAD });
  }, [api, runId, recipeRevisionId]);
  const tick = useCallback(
    async (signal: AbortSignal) => {
      if (!reads || !recipeRevisionId) return;
      try {
        if (!job.current) {
          const detail = await reads.recipeDetail(recipeRevisionId, signal);
          const jobs = jobInterfacesOf(detail.document);
          const [firstJob] = jobs;
          if (!firstJob || jobs.length < detail.document.interfaces.length) {
            // A model recipe: polling ends with this state.
            if (!signal.aborted) setState({ kind: WorkloadKind.CHAT });
            return;
          }
          job.current = { interface: firstJob.adapter };
        }
        let jobs: ArtifactJob[] | string;
        try {
          jobs = (await reads.artifactJobsForRun(runId, signal, RECENT)).jobs;
        } catch (cause) {
          if (signal.aborted) return;
          jobs = safeErrorText(cause instanceof Error ? cause.message : "Jobs unavailable");
        }
        if (!signal.aborted)
          setState({
            kind: WorkloadKind.JOBS,
            revision: recipeRevisionId,
            ...job.current,
            jobs,
          });
      } catch (cause) {
        if (!signal.aborted)
          setState({
            kind: WorkloadKind.UNREAD,
            error: safeErrorText(cause instanceof Error ? cause.message : "Recipe unavailable"),
          });
      }
    },
    [reads, runId, recipeRevisionId],
  );
  usePolling(tick, POLL_MS, { enabled: Boolean(reads) && state.kind !== WorkloadKind.CHAT });
  // Without a way to read the recipe the workload shows as a model, as before.
  if (!canRead(api) || !recipeRevisionId) return { kind: WorkloadKind.CHAT };
  return state;
}
