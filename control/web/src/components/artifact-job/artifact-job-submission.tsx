import type {
  ArtifactJob,
  ArtifactJobCreateInput,
  ArtifactJobInputRequest,
  LibraryApi,
} from "../../api/types";
import { isTerminal, phaseOf } from "../../lib/artifact-job";
import { hashArtifactBlob } from "./artifact-hash";

/** A cancel was accepted and the job has not settled: it completes by itself, so nobody has to act. */
export function isCancelling(job: ArtifactJob): boolean {
  return job.cancel_requested_at != null && !isTerminal(job);
}

export type InputPayload = { declaration: ArtifactJobInputRequest; blob: Blob };
export type CancelRecovery = {
  jobId: string;
  runId: string;
  reason: string;
  requestId: string;
  source: "upload" | "history";
  message: string;
};

export function responseStatus(value: unknown): number | undefined {
  if (typeof value !== "object" || value === null || !("status" in value)) return undefined;
  return typeof value.status === "number" ? value.status : undefined;
}

export function mayHaveBeenAccepted(value: unknown): boolean {
  const status = responseStatus(value);
  return status === undefined || status === 0 || status >= 500;
}

export function isDefinitiveHttpRefusal(value: unknown): boolean {
  const status = responseStatus(value);
  return status !== undefined && status >= 400 && status < 500;
}

export function isAbort(value: unknown): boolean {
  return (
    (typeof DOMException !== "undefined" &&
      value instanceof DOMException &&
      value.name === "AbortError") ||
    (value instanceof Error && value.name === "AbortError")
  );
}

export function assertJobIdentity(
  job: ArtifactJob,
  expectedJobId: string | undefined,
  expectedRunId: string,
  source: string,
): void {
  if (expectedJobId && job.id !== expectedJobId) {
    throw new Error(`${source} returned another artifact job; expected ${expectedJobId}`);
  }
  if (job.run_id !== expectedRunId) {
    throw new Error(`${source} belongs to another recipe run; expected ${expectedRunId}`);
  }
}

export function errorText(value: unknown, fallback: string): string {
  return value instanceof Error ? value.message.slice(0, 256) : fallback;
}

/** The request identities this page holds, so a retried create, submit or cancel reuses its first id. */
export class RequestIntents {
  private create: { fingerprint: string; requestId: string } | undefined;
  private readonly submits = new Map<string, string>();
  private readonly cancels = new Map<string, string>();

  createId(runId: string, body: unknown): string {
    const fingerprint = JSON.stringify({ runId, body });
    if (this.create?.fingerprint !== fingerprint) {
      this.create = { fingerprint, requestId: crypto.randomUUID() };
    }
    return this.create.requestId;
  }

  /** Forget the create intent, or only the one with this request id. */
  forgetCreate(requestId?: string): void {
    if (requestId === undefined || this.create?.requestId === requestId) this.create = undefined;
  }

  submitIntent(jobId: string): string | undefined {
    return this.submits.get(jobId);
  }

  submitId(job: ArtifactJob): string {
    const existing = this.submits.get(job.id);
    if (job.submit_request_id) {
      if (existing && existing !== job.submit_request_id) {
        throw new Error(`Job ${job.id} carries a submit receipt for a different request identity`);
      }
      if (!existing && job.operation_id) {
        throw new Error(
          `Job ${job.id} is already submitted, but this page has no matching submit intent to recover`,
        );
      }
      return job.submit_request_id;
    }
    if (existing) return existing;
    const requestId = crypto.randomUUID();
    this.submits.set(job.id, requestId);
    return requestId;
  }

  forgetSubmit(jobId: string): void {
    this.submits.delete(jobId);
  }

  cancelId(job: ArtifactJob, reason: string): string {
    const receipt = cancelReceipt(job);
    if (receipt?.reason === reason) return receipt.requestId;
    const identity = `${job.id}\n${reason}`;
    const existing = this.cancels.get(identity);
    if (existing) return existing;
    const requestId = crypto.randomUUID();
    this.cancels.set(identity, requestId);
    return requestId;
  }

  forgetCancel(jobId: string, reason: string): void {
    this.cancels.delete(`${jobId}\n${reason}`);
  }
}

export function cancelReceipt(job: ArtifactJob): { requestId: string; reason: string } | undefined {
  const evidence = job.result_evidence;
  if (!evidence || typeof evidence !== "object") return undefined;
  const requestId = evidence.cancel_request_id;
  const reason = evidence.cancel_reason;
  return typeof requestId === "string" && typeof reason === "string"
    ? { requestId, reason }
    : undefined;
}

export function isCancelReceipt(job: ArtifactJob, requestId: string, reason: string): boolean {
  const receipt = cancelReceipt(job);
  return (
    receipt?.requestId === requestId &&
    receipt.reason === reason &&
    (isCancelling(job) || job.state === "cancelled")
  );
}

export function recoveredInputIndexes(job: ArtifactJob, prepared: InputPayload[]): Set<number> {
  const matched = new Set<number>();
  for (const uploaded of job.input_files) {
    const index = prepared.findIndex(
      ({ declaration }) => declaration.slot === uploaded.slot && declaration.name === uploaded.name,
    );
    const expected = index < 0 ? undefined : prepared[index]?.declaration;
    if (
      !expected ||
      matched.has(index) ||
      expected.size_bytes !== uploaded.size_bytes ||
      expected.sha256 !== uploaded.sha256
    ) {
      throw new Error(
        `Durable job ${job.id} has an input that does not match the selected files; its exact draft cannot be reused.`,
      );
    }
    matched.add(index);
  }
  return matched;
}

export function abortError(): DOMException {
  return new DOMException("Artifact job submission was cancelled", "AbortError");
}

/** Hashes each source in order, reporting bytes hashed across all of them. */
export async function preparePayloads(
  sources: Array<{ slot: string; name: string; blob: Blob }>,
  signal: AbortSignal,
  onProgress: (transfer: { loaded: number; total: number }) => void,
): Promise<InputPayload[]> {
  if (new Set(sources.map((source) => source.name)).size !== sources.length)
    throw new Error("Input filenames must be unique after removing unsupported characters.");
  const total = sources.reduce((sum, source) => sum + source.blob.size, 0);
  let completed = 0;
  const prepared: InputPayload[] = [];
  for (const source of sources) {
    const sha256 = await hashArtifactBlob(source.blob, {
      signal,
      onProgress: (progress) => onProgress({ loaded: completed + progress.loaded, total }),
    });
    prepared.push({
      declaration: {
        slot: source.slot,
        name: source.name,
        size_bytes: source.blob.size,
        sha256,
      },
      blob: source.blob,
    });
    completed += source.blob.size;
  }
  return prepared;
}

export async function createWithRecovery(
  api: LibraryApi,
  runId: string,
  body: ArtifactJobCreateInput,
  requestId: string,
  signal: AbortSignal,
): Promise<ArtifactJob> {
  let created: ArtifactJob | undefined;
  try {
    created = await api.createArtifactJob(runId, body, requestId, signal);
  } catch (error) {
    if (!mayHaveBeenAccepted(error)) throw error;
    let existing: ArtifactJob | undefined;
    try {
      existing = await api.artifactJobByRequestId(requestId);
    } catch (lookupError) {
      if (responseStatus(lookupError) !== 404) {
        if (isDefinitiveHttpRefusal(lookupError)) throw lookupError;
        throw new Error(
          `Create outcome for request ${requestId} is unknown: ${errorText(lookupError, "the request lookup failed")}`,
        );
      }
    }
    if (existing) assertJobIdentity(existing, undefined, runId, "Create request lookup");
    if (signal.aborted || isAbort(error)) {
      if (existing) return existing;
      throw abortError();
    }
    // Replaying the exact body with the original key asks the owner to verify
    // the stored intent as well as returning its durable draft identity.
    try {
      created = await api.createArtifactJob(runId, body, requestId);
    } catch (replayError) {
      if (isDefinitiveHttpRefusal(replayError)) throw replayError;
      throw new Error(
        `Create request ${requestId} could not be recovered: ${errorText(replayError, "the exact request replay failed")}`,
      );
    }
  }
  if (!created) throw new Error(`Create request ${requestId} returned no artifact job`);
  assertJobIdentity(created, undefined, runId, "Create response");
  return created;
}

async function readJobForRecovery(
  api: LibraryApi,
  jobId: string,
  runId: string,
  action: string,
): Promise<ArtifactJob> {
  let observed: ArtifactJob;
  try {
    observed = await api.artifactJob(jobId);
  } catch (error) {
    if (isDefinitiveHttpRefusal(error)) throw error;
    throw new Error(
      `${action} outcome for job ${jobId} is unknown: ${errorText(error, "the job receipt lookup failed")}`,
    );
  }
  assertJobIdentity(observed, jobId, runId, `${action} receipt lookup`);
  return observed;
}

export async function submitWithRecovery(
  api: LibraryApi,
  job: ArtifactJob,
  expectedRunId: string,
  requestId: string,
  signal: AbortSignal,
): Promise<ArtifactJob> {
  try {
    const submitted = await api.submitArtifactJob(job.id, requestId, signal);
    assertJobIdentity(submitted, job.id, expectedRunId, "Submit response");
    if (!submitted.operation_id || submitted.submit_request_id !== requestId) {
      throw new Error("Submit response does not carry this request's operation receipt");
    }
    return submitted;
  } catch (error) {
    if (!mayHaveBeenAccepted(error)) throw error;
    const observed = await readJobForRecovery(api, job.id, expectedRunId, "Submit");
    if (observed.operation_id) {
      if (observed.submit_request_id === requestId) return observed;
      throw new Error(`Job ${job.id} was submitted under a different request identity`);
    }
    if (observed.preparation !== "ready") throw error;
    if (signal.aborted || isAbort(error)) throw abortError();
    try {
      const replayed = await api.submitArtifactJob(job.id, requestId, signal);
      assertJobIdentity(replayed, job.id, expectedRunId, "Submit replay");
      if (!replayed.operation_id || replayed.submit_request_id !== requestId) {
        throw new Error("Submit replay does not carry this request's operation receipt");
      }
      return replayed;
    } catch (replayError) {
      if (!mayHaveBeenAccepted(replayError)) throw replayError;
      const latest = await readJobForRecovery(api, job.id, expectedRunId, "Submit");
      if (latest.operation_id && latest.submit_request_id === requestId) return latest;
      if (latest.operation_id)
        throw new Error(`Job ${job.id} was submitted under a different request identity`);
      if (signal.aborted || isAbort(replayError)) throw abortError();
      throw new Error(
        `Submit request for job ${job.id} could not be recovered: ${errorText(replayError, "the exact request replay failed")}`,
      );
    }
  }
}

export async function cancelWithRecovery(
  api: LibraryApi,
  jobId: string,
  expectedRunId: string,
  reason: string,
  requestId: string,
): Promise<ArtifactJob> {
  try {
    const cancelled = await api.cancelArtifactJob(jobId, reason, requestId);
    assertJobIdentity(cancelled, jobId, expectedRunId, "Cancel response");
    if (!isCancelReceipt(cancelled, requestId, reason)) {
      throw new Error("Cancel response does not carry this request's cancellation receipt");
    }
    return cancelled;
  } catch (error) {
    if (!mayHaveBeenAccepted(error)) throw error;
    const observed = await readJobForRecovery(api, jobId, expectedRunId, "Cancellation");
    if (isCancelReceipt(observed, requestId, reason)) return observed;
    if (isCancelling(observed) || isTerminal(observed)) {
      throw new Error(
        `Controller reports job ${jobId} as ${phaseOf(observed)}, without this cancellation receipt`,
      );
    }
    try {
      const replayed = await api.cancelArtifactJob(jobId, reason, requestId);
      assertJobIdentity(replayed, jobId, expectedRunId, "Cancel replay");
      if (isCancelReceipt(replayed, requestId, reason)) return replayed;
    } catch (replayError) {
      if (!mayHaveBeenAccepted(replayError)) throw replayError;
    }
    const latest = await readJobForRecovery(api, jobId, expectedRunId, "Cancellation");
    if (isCancelReceipt(latest, requestId, reason)) return latest;
    throw new Error(
      `Controller reports job ${jobId} as ${latest.state}, without this cancellation receipt`,
    );
  }
}

/**
 * Creates the durable job (or recovers it by request identity), uploads each declared input it does not
 * hold yet, finalizes the inputs and submits the job. Every Controller answer is checked against this
 * run and request; `report` hears each step so the page can show it.
 */
export async function sendArtifactJob(
  api: LibraryApi,
  runId: string,
  body: ArtifactJobCreateInput,
  prepared: InputPayload[],
  signal: AbortSignal,
  report: {
    createKey: string;
    submitIntent(jobId: string): string | undefined;
    submitRequestId(job: ArtifactJob): string;
    phase(text: string): void;
    transfer(value: { loaded: number; total: number }): void;
    created(job: ArtifactJob): void;
    accepted(job: ArtifactJob): void;
    uploaded(job: ArtifactJob): void;
  },
): Promise<ArtifactJob> {
  report.phase("Creating durable job…");
  let job = await createWithRecovery(api, runId, body, report.createKey, signal);
  report.created(job);
  if (signal.aborted) throw abortError();
  const uploadedIndexes = recoveredInputIndexes(job, prepared);
  if (job.operation_id) {
    const submitIntent = report.submitIntent(job.id);
    if (!submitIntent || job.submit_request_id !== submitIntent) {
      throw new Error(
        `Job ${job.id} is already submitted under a request identity this page cannot verify`,
      );
    }
  } else if (job.preparation == null) {
    throw new Error(`Job ${job.id} is ${phaseOf(job)}; its inputs cannot be resumed safely`);
  }
  report.accepted(job);
  const uploadTotal = prepared.reduce((total, current) => total + current.blob.size, 0);
  let completed = prepared.reduce(
    (total, item, index) => total + (uploadedIndexes.has(index) ? item.blob.size : 0),
    0,
  );
  report.transfer({ loaded: completed, total: uploadTotal });
  for (const [index, item] of prepared.entries()) {
    if (uploadedIndexes.has(index)) continue;
    if (job.preparation !== "draft") {
      throw new Error(
        `Job ${job.id} is ${phaseOf(job)} but is missing a declared input; it cannot be resumed safely`,
      );
    }
    report.phase(`Uploading input ${index + 1} of ${prepared.length}…`);
    const alreadyUploaded = completed;
    const uploadJobId = job.id;
    // The Controller derived the media type at create; the upload carries it.
    const accepted = job.input_declarations?.find(
      (declared) =>
        declared.slot === item.declaration.slot && declared.name === item.declaration.name,
    );
    if (!accepted) throw new Error(`Job ${job.id} did not declare input ${item.declaration.name}`);
    const uploadedJob = await api.uploadArtifactJobInput(
      uploadJobId,
      accepted,
      item.blob,
      signal,
      (progress) =>
        report.transfer({ loaded: alreadyUploaded + progress.loaded, total: uploadTotal }),
    );
    assertJobIdentity(uploadedJob, uploadJobId, runId, "Input upload");
    job = uploadedJob;
    if (signal.aborted) throw abortError();
    completed += item.blob.size;
    if (!recoveredInputIndexes(job, prepared).has(index)) {
      throw new Error(
        `Controller did not confirm that input ${item.declaration.name} was attached to job ${job.id}`,
      );
    }
    uploadedIndexes.add(index);
    report.transfer({ loaded: completed, total: uploadTotal });
    report.uploaded(job);
  }
  if (job.preparation === "draft") {
    report.phase("Finalizing immutable inputs…");
    const finalizeJobId = job.id;
    const finalizedJob = await api.finalizeArtifactJob(finalizeJobId, signal);
    assertJobIdentity(finalizedJob, finalizeJobId, runId, "Finalize response");
    job = finalizedJob;
    if (signal.aborted) throw abortError();
    if (job.preparation !== "ready")
      throw new Error(`Controller did not confirm that job ${job.id} is ready for submission`);
  }
  report.phase("Submitting to the Spark…");
  const submitKey = report.submitRequestId(job);
  job = await submitWithRecovery(api, job, runId, submitKey, signal);
  if (signal.aborted) throw abortError();
  return job;
}
