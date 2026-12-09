import { useCallback, useEffect, useState } from "react";
import type { ArtifactJob, LibraryApi } from "../../api/types";
import { usePolling } from "../../hooks/use-polling";
import { isTerminal, phaseOf } from "../../lib/artifact-job";
import { humanizeIdentifier } from "../library/library-technical-details";
import { StatusPill, Time } from "../ui/primitives";
import { JobCard, jobTone } from "./artifact-job-output";

/**
 * The run's durable jobs: read when the run or job interface changes, again every 2 seconds while any
 * job is unfinished, and on request. A failed read keeps the jobs shown and says why.
 */
export function useJobHistory(
  api: LibraryApi,
  activeRun: { run_id: string } | undefined,
  jobInterface: object | undefined,
) {
  const [jobs, setJobs] = useState<ArtifactJob[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const load = useCallback(
    async (signal?: AbortSignal, announce = false) => {
      if (!activeRun) return;
      if (announce) setLoading(true);
      try {
        const value = await api.artifactJobsForRun(activeRun.run_id, signal);
        if (!signal?.aborted) {
          setJobs(value.jobs);
          setError("");
        }
      } catch (value) {
        if (!signal?.aborted)
          setError(
            value instanceof Error ? value.message.slice(0, 256) : "Unable to load artifact jobs",
          );
      } finally {
        if (!signal?.aborted && announce) setLoading(false);
      }
    },
    [activeRun, api],
  );
  useEffect(() => {
    if (!jobInterface || !activeRun) return;
    const controller = new AbortController();
    void load(controller.signal, true);
    return () => controller.abort();
  }, [activeRun, jobInterface, load]);
  // `jobs` restarts the poll on every write, local ones included (create, upload, submit, cancel): the
  // read in flight is aborted, so an older reply never puts back a state the page has moved past.
  const poll = useCallback((signal: AbortSignal) => load(signal), [load, jobs]);
  usePolling(poll, 2000, {
    enabled: Boolean(activeRun) && jobs.some((job) => !isTerminal(job)),
    immediate: false,
  });
  return { jobs, setJobs, loading, error, load };
}

export type JobHistoryState = ReturnType<typeof useJobHistory>;

/** Recent jobs, newest first: unfinished ones and the latest finished one open, older ones folded on a phone. */
export function ArtifactJobHistory({
  api,
  history,
  busyJobId,
  cancelCandidate,
  onCancel,
  onConfirmCancel,
  onPrepareRetry,
}: {
  api: LibraryApi;
  history: JobHistoryState;
  busyJobId: string | undefined;
  cancelCandidate: string | undefined;
  onCancel(jobId?: string): void;
  onConfirmCancel(job: ArtifactJob): void;
  onPrepareRetry(job: ArtifactJob): void;
}) {
  const [compactMobile, setCompactMobile] = useState(
    () =>
      typeof window !== "undefined" && window.matchMedia?.("(max-width: 520px)").matches === true,
  );
  const [expandedArchiveIds, setExpandedArchiveIds] = useState<Set<string>>(() => new Set());
  useEffect(() => {
    if (typeof window === "undefined" || !window.matchMedia) return;
    const media = window.matchMedia("(max-width: 520px)");
    const update = () => setCompactMobile(media.matches);
    update();
    media.addEventListener("change", update);
    return () => media.removeEventListener("change", update);
  }, []);
  const featuredTerminalId = history.jobs.find((job) => isTerminal(job))?.id;
  return (
    <section className="artifact-job-history" aria-label="Artifact job history">
      <header>
        <h5>Recent jobs</h5>
        <button
          type="button"
          className="button secondary"
          disabled={history.loading}
          onClick={() => void history.load(undefined, true)}
        >
          {history.loading ? "Refreshing…" : "Refresh"}
        </button>
      </header>
      {history.loading && history.jobs.length === 0 && (
        <div className="artifact-job-history-empty" role="status">
          <span className="loading-orb" aria-hidden="true" />
          <p>Loading durable job history…</p>
        </div>
      )}
      {history.error && (
        <div className="artifact-job-error" role="alert">
          <strong>Job history unavailable</strong>
          <p>{history.error}</p>
          <button
            type="button"
            className="button secondary"
            onClick={() => void history.load(undefined, true)}
          >
            Retry history
          </button>
        </div>
      )}
      {!history.loading && !history.error && history.jobs.length === 0 && (
        <div className="artifact-job-history-empty">
          <strong>No artifact jobs yet</strong>
          <p>
            Your first submitted job will stay here across refreshes, including its progress and
            outputs.
          </p>
        </div>
      )}
      {history.jobs.map((job) => {
        const card = (
          <JobCard
            api={api}
            busyJobId={busyJobId}
            cancelCandidate={cancelCandidate}
            job={job}
            onCancel={onCancel}
            onConfirmCancel={onConfirmCancel}
            onPrepareRetry={onPrepareRetry}
          />
        );
        if (!isTerminal(job) || job.id === featuredTerminalId)
          return (
            <div className="artifact-job-featured" key={job.id}>
              {card}
            </div>
          );
        const archiveOpen = !compactMobile || expandedArchiveIds.has(job.id);
        return (
          <details
            className="artifact-job-archive"
            key={job.id}
            open={archiveOpen}
            onToggle={(event) => {
              const open = event.currentTarget.open;
              if (!compactMobile || open === expandedArchiveIds.has(job.id)) return;
              setExpandedArchiveIds((current) => {
                const next = new Set(current);
                open ? next.add(job.id) : next.delete(job.id);
                return next;
              });
            }}
          >
            <summary>
              <span>
                <StatusPill tone={jobTone(phaseOf(job))}>
                  {humanizeIdentifier(phaseOf(job))}
                </StatusPill>
                <strong>{humanizeIdentifier(job.interface)}</strong>
              </span>
              <span>
                <Time value={job.created_at} />
                <svg
                  aria-hidden="true"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2"
                >
                  <path d="m6 9 6 6 6-6" strokeLinecap="round" strokeLinejoin="round" />
                </svg>
              </span>
            </summary>
            {card}
          </details>
        );
      })}
    </section>
  );
}
