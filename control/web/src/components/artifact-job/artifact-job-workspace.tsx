import type { LibraryApi, LibraryViewRecipeDetail } from "../../api/types";
import { createJobTitle } from "../../lib/artifact-job";
import { humanizeIdentifier } from "../library/library-technical-details";
import { StatusPill } from "../ui/status-pill";
import { ArtifactJobComposer } from "./artifact-job-composer";
import { ArtifactJobHistory } from "./artifact-job-history";
import { useArtifactJob } from "./use-artifact-job";
import "./artifact-job-workspace.css";

export function ArtifactJobWorkspace({
  api,
  detail,
  onBusyChange,
}: {
  api: LibraryApi;
  detail: LibraryViewRecipeDetail;
  onBusyChange?: ((busy: boolean) => void) | undefined;
}) {
  const job = useArtifactJob(api, detail, onBusyChange);
  if (!job) return null;
  const { activeRun, adapter } = job;
  return (
    <section className="artifact-job-workspace" aria-labelledby="artifact-job-heading">
      <header className="artifact-job-heading">
        <div>
          <h4 id="artifact-job-heading" ref={job.heading} tabIndex={-1}>
            {createJobTitle(adapter)}
          </h4>
          <p>
            Send a bounded, durable {humanizeIdentifier(adapter)} request to this running recipe.
          </p>
        </div>
        <StatusPill tone={activeRun ? "ok" : "warn"}>
          {activeRun ? "Run ready for jobs" : "Start this recipe first"}
        </StatusPill>
      </header>
      {job.cancellationNotice && (
        <p className="artifact-job-notice" role="status">
          {job.cancellationNotice}
        </p>
      )}
      {!activeRun && (
        <div className="artifact-job-empty">
          <strong>No running recipe</strong>
          <p>
            Install and load this recipe before submitting an artifact job. The form remains visible
            so you can inspect its exact contract.
          </p>
        </div>
      )}
      <div className="artifact-job-layout">
        <ArtifactJobComposer job={job} />
        <ArtifactJobHistory
          api={api}
          history={job.history}
          busyJobId={job.busyJobId}
          cancelCandidate={job.cancelCandidate}
          onCancel={job.setCancelCandidate}
          onConfirmCancel={(value) => void job.confirmCancel(value)}
          onPrepareRetry={job.prepareRetry}
        />
      </div>
    </section>
  );
}
