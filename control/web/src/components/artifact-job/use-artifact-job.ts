import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type {
  ArtifactJob,
  ArtifactJobCapabilities,
  ArtifactJobCreateInput,
  LibraryApi,
  LibraryViewRecipeDetail,
} from "../../api/types";
import { jobInterfacesOf } from "../../lib/artifact-job";
import {
  CONTROLLER_FILE_LIMIT,
  CONTROLLER_TOTAL_LIMIT,
  type ContractState,
  type RecipeInputSlot,
  type Scalar,
  boundedRequestInteger,
  filename,
  jobPreflight,
  parameterDefaults,
} from "./artifact-job-form";
import { useJobHistory } from "./artifact-job-history";
import {
  type CancelRecovery,
  cancelReceipt,
  cancelWithRecovery,
  errorText,
  isAbort,
  isCancelling,
  preparePayloads,
  sendArtifactJob,
} from "./artifact-job-submission";

type ActiveRun = { run_id: string; state: string };

export type ArtifactJobState = NonNullable<ReturnType<typeof useArtifactJob>>;

/**
 * One recipe run's artifact jobs: the form's inputs and preflight, the durable job history (read again
 * every 2 seconds while a job is unfinished), and submission and cancellation that recover by request
 * identity. Undefined while the recipe declares no job interface.
 */
export function useArtifactJob(
  api: LibraryApi,
  detail: LibraryViewRecipeDetail,
  onBusyChange: ((busy: boolean) => void) | undefined,
) {
  const document = detail.definition;
  const jobInterfaces = useMemo(() => jobInterfacesOf(document), [document]);
  const [interfaceIndex, setInterfaceIndex] = useState(0);
  const jobInterface = jobInterfaces[interfaceIndex];
  const activeRun = detail.operational_state.runs.find(
    (run): run is ActiveRun =>
      typeof run === "object" &&
      run !== null &&
      "run_id" in run &&
      typeof run.run_id === "string" &&
      "state" in run &&
      run.state === "running",
  );
  const [contract, setContract] = useState<ContractState>({ kind: "awaiting" });
  const parameters = useMemo(
    () => (contract.kind === "received" ? contract.parameters : []),
    [contract],
  );
  const input = jobInterface?.input ?? null;
  const inputSlots = useMemo<RecipeInputSlot[]>(() => {
    if (!input) return [];
    if (input.slots?.length) return input.slots;
    return [
      {
        id: "input",
        label: input.required ? "Source files" : "Optional source files",
        description: "Inputs accepted by this recipe revision.",
        media_types: input.media_types,
        extensions: [],
        min_files: input.required ? 1 : 0,
        max_files: 32,
        max_file_bytes: Math.min(input.max_bytes, CONTROLLER_FILE_LIMIT),
        max_total_bytes: Math.min(input.max_bytes * 32, CONTROLLER_TOTAL_LIMIT),
      },
    ];
  }, [input]);
  const textSlot = inputSlots.find((slot) => slot.media_types.includes("text/plain"));
  const [values, setValues] = useState<Record<string, Scalar>>(() => parameterDefaults(parameters));
  const [prompt, setPrompt] = useState("");
  const [filesBySlot, setFilesBySlot] = useState<Record<string, File[]>>({});
  const [timeoutSeconds, setTimeoutSeconds] = useState<number | string>(3600);
  const [capabilities, setCapabilities] = useState<ArtifactJobCapabilities>();
  const [capabilitiesLoading, setCapabilitiesLoading] = useState(true);
  const [capabilitiesError, setCapabilitiesError] = useState("");
  const [submitError, setSubmitError] = useState("");
  const [phase, setPhase] = useState("");
  const [transfer, setTransfer] = useState<{ loaded: number; total: number }>();
  const [busyJobId, setBusyJobId] = useState<string>();
  const [cancelCandidate, setCancelCandidate] = useState<string>();
  const [retryNotice, setRetryNotice] = useState("");
  const [cancellationNotice, setCancellationNotice] = useState("");
  const [cancelRecovery, setCancelRecovery] = useState<CancelRecovery>();
  const heading = useRef<HTMLHeadingElement>(null);
  const submissionController = useRef<AbortController | undefined>(undefined);
  const createIntent = useRef<{ fingerprint: string; requestId: string } | undefined>(undefined);
  const submitIntents = useRef(new Map<string, string>());
  const cancelIntents = useRef(new Map<string, string>());

  useEffect(() => {
    if (interfaceIndex >= jobInterfaces.length) setInterfaceIndex(0);
  }, [interfaceIndex, jobInterfaces.length]);
  useEffect(() => {
    setValues(parameterDefaults(parameters));
  }, [parameters]);
  useEffect(() => {
    setPrompt("");
    setFilesBySlot({});
    setSubmitError("");
    setRetryNotice("");
    setCancellationNotice("");
  }, [jobInterface]);
  const loadCapabilities = useCallback(
    async (signal?: AbortSignal) => {
      setCapabilitiesLoading(true);
      try {
        const value = await api.artifactJobCapabilities(signal);
        if (!signal?.aborted) {
          setCapabilities(value);
          setCapabilitiesError("");
        }
      } catch (value) {
        if (!signal?.aborted) {
          setCapabilities(undefined);
          setCapabilitiesError(
            value instanceof Error
              ? value.message.slice(0, 256)
              : "Unable to load artifact storage limits",
          );
        }
      } finally {
        if (!signal?.aborted) setCapabilitiesLoading(false);
      }
    },
    [api],
  );
  useEffect(() => {
    if (!jobInterface) return;
    const controller = new AbortController();
    void loadCapabilities(controller.signal);
    return () => controller.abort();
  }, [jobInterface, loadCapabilities]);
  const activeRunId = activeRun?.run_id;
  const loadContract = useCallback(
    async (signal?: AbortSignal) => {
      if (!activeRunId) return;
      setContract({ kind: "awaiting" });
      try {
        const read = await api.artifactJobContract(activeRunId, signal);
        if (signal?.aborted) return;
        setContract(
          read.contract
            ? { kind: "received", parameters: read.contract.parameters }
            : { kind: "unreadable", detail: read.detail ?? read.state },
        );
      } catch (value) {
        if (signal?.aborted) return;
        setContract({
          kind: "unreadable",
          detail:
            value instanceof Error ? value.message.slice(0, 256) : "Unable to load recipe settings",
        });
      }
    },
    [api, activeRunId],
  );
  useEffect(() => {
    const controller = new AbortController();
    void loadContract(controller.signal);
    return () => controller.abort();
  }, [loadContract]);
  useEffect(() => () => submissionController.current?.abort(), []);
  const history = useJobHistory(api, activeRun, jobInterface);

  if (!jobInterface) return undefined;
  const adapter = jobInterface.adapter;
  const preflight = jobPreflight({
    jobInterface,
    inputSlots,
    textSlot,
    filesBySlot,
    prompt,
    parameters,
    values,
    capabilities,
    timeoutSeconds,
  });
  const canSubmit =
    Boolean(activeRun && capabilities) &&
    contract.kind === "received" &&
    !phase &&
    preflight.preflightErrors.length === 0 &&
    cancelRecovery?.source !== "upload";

  function createRequestId(runId: string, body: ArtifactJobCreateInput): string {
    const fingerprint = JSON.stringify({ runId, body });
    if (!createIntent.current || createIntent.current.fingerprint !== fingerprint) {
      createIntent.current = { fingerprint, requestId: crypto.randomUUID() };
    }
    return createIntent.current.requestId;
  }

  function submitRequestId(job: ArtifactJob): string {
    const existing = submitIntents.current.get(job.id);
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
    submitIntents.current.set(job.id, requestId);
    return requestId;
  }

  function cancelRequestId(job: ArtifactJob, reason: string): string {
    const receipt = cancelReceipt(job);
    if (receipt?.reason === reason) return receipt.requestId;
    const identity = `${job.id}\n${reason}`;
    const existing = cancelIntents.current.get(identity);
    if (existing) return existing;
    const requestId = crypto.randomUUID();
    cancelIntents.current.set(identity, requestId);
    return requestId;
  }

  async function completeCancellation(
    jobId: string,
    runId: string,
    reason: string,
    requestId: string,
    source: CancelRecovery["source"],
  ): Promise<void> {
    if (activeRun?.run_id !== runId) {
      setCancelRecovery({
        jobId,
        runId,
        reason,
        requestId,
        source,
        message:
          "The active recipe run changed; select the original run before retrying cancellation",
      });
      return;
    }
    try {
      const updated = await cancelWithRecovery(api, jobId, runId, reason, requestId);
      history.setJobs((current) =>
        current.map((item) => (item.id === updated.id ? updated : item)),
      );
      setCancelRecovery(undefined);
      setCancelCandidate(undefined);
      cancelIntents.current.delete(`${jobId}\n${reason}`);
      if (source === "upload") {
        createIntent.current = undefined;
        setSubmitError("");
        setCancellationNotice(
          isCancelling(updated)
            ? `Local upload stopped. Cancellation is pending for draft ${updated.id}.`
            : `Local upload stopped. Controller cancelled draft ${updated.id}.`,
        );
      }
    } catch (value) {
      if (source === "upload") setSubmitError("");
      setCancelRecovery({
        jobId,
        runId,
        reason,
        requestId,
        source,
        message: errorText(value, "The Controller did not confirm cancellation"),
      });
    }
  }

  async function submit() {
    if (!activeRun || !canSubmit || typeof timeoutSeconds !== "number") return;
    setSubmitError("");
    setRetryNotice("");
    const controller = new AbortController();
    submissionController.current = controller;
    let createdJob: ArtifactJob | undefined;
    onBusyChange?.(true);
    try {
      setPhase("Checking input digests…");
      const sources = preflight.selectedFiles.map(({ slot, file }) => ({
        slot: slot.id,
        name: filename(file.name),
        blob: file as Blob,
      }));
      if (textSlot && prompt.trim())
        sources.push({
          slot: textSlot.id,
          name: "prompt.txt",
          blob: new Blob([prompt.trim()], { type: "text/plain" }),
        });
      const prepared = await preparePayloads(sources, controller.signal, setTransfer);
      const createParameters: ArtifactJobCreateInput["parameters"] = {};
      for (const parameter of parameters) {
        const value = values[parameter.name] ?? parameter.default;
        createParameters[parameter.name] =
          parameter.type === "float" && typeof value === "string" ? Number(value) : value;
      }
      const body: ArtifactJobCreateInput = {
        interface: adapter,
        parameters: createParameters,
        inputs: prepared.map((item) => item.declaration),
        output_limits: preflight.outputLimits,
        timeout_seconds: boundedRequestInteger(timeoutSeconds, preflight.maximumTimeout),
      };
      const createKey = createRequestId(activeRun.run_id, body);
      const job = await sendArtifactJob(api, activeRun.run_id, body, prepared, controller.signal, {
        createKey,
        submitIntent: (jobId) => submitIntents.current.get(jobId),
        submitRequestId,
        phase: setPhase,
        transfer: setTransfer,
        created: (created) => {
          createdJob = created;
        },
        accepted: (accepted) =>
          history.setJobs((current) => [
            accepted,
            ...current.filter((item) => item.id !== accepted.id),
          ]),
        uploaded: (uploaded) =>
          history.setJobs((current) =>
            current.map((existing) => (existing.id === uploaded.id ? uploaded : existing)),
          ),
      });
      submitIntents.current.delete(job.id);
      if (createIntent.current?.requestId === createKey) createIntent.current = undefined;
      history.setJobs((current) => [job, ...current.filter((existing) => existing.id !== job.id)]);
      setFilesBySlot({});
      setPhase("");
      setTransfer(undefined);
      setCancellationNotice("");
      queueMicrotask(() => heading.current?.focus());
    } catch (value) {
      setPhase("");
      setTransfer(undefined);
      if (isAbort(value)) {
        setFilesBySlot({});
        if (createdJob) {
          const reason = "Cancelled by operator during browser transfer";
          const requestId = cancelRequestId(createdJob, reason);
          setSubmitError(
            `Local transfer stopped. Checking cancellation of durable draft ${createdJob.id}…`,
          );
          void completeCancellation(createdJob.id, activeRun.run_id, reason, requestId, "upload");
        } else {
          setSubmitError(
            "Input preparation was cancelled before a durable artifact job was created.",
          );
        }
      } else
        setSubmitError(
          value instanceof Error ? value.message.slice(0, 256) : "Unable to submit artifact job",
        );
      void history.load(undefined);
    } finally {
      onBusyChange?.(false);
      if (submissionController.current === controller) submissionController.current = undefined;
    }
  }

  async function confirmCancel(job: ArtifactJob) {
    setBusyJobId(job.id);
    const reason = "Cancelled by operator from Library";
    const runId = activeRun?.run_id;
    if (!runId || job.run_id !== runId) {
      setCancelRecovery({
        jobId: job.id,
        runId: job.run_id,
        reason,
        requestId: cancelRequestId(job, reason),
        source: "history",
        message: "This job does not belong to the active recipe run",
      });
      setBusyJobId(undefined);
      return;
    }
    await completeCancellation(job.id, runId, reason, cancelRequestId(job, reason), "history");
    setBusyJobId(undefined);
  }

  async function retryCancellation() {
    if (!cancelRecovery) return;
    setBusyJobId(cancelRecovery.jobId);
    await completeCancellation(
      cancelRecovery.jobId,
      cancelRecovery.runId,
      cancelRecovery.reason,
      cancelRecovery.requestId,
      cancelRecovery.source,
    );
    setBusyJobId(undefined);
  }

  function prepareRetry() {
    setFilesBySlot({});
    setSubmitError("");
    setRetryNotice(
      `Retry prepared from the earlier job. Review parameters and reselect local inputs; browsers do not retain file access after submission.`,
    );
    heading.current?.scrollIntoView?.({ block: "start" });
    queueMicrotask(() => heading.current?.focus());
  }

  return {
    adapter,
    activeRun,
    jobInterfaces,
    interfaceIndex,
    setInterfaceIndex,
    contract,
    loadContract,
    parameters,
    inputSlots,
    textSlot,
    values,
    setValues,
    prompt,
    setPrompt,
    setFilesBySlot,
    timeoutSeconds,
    setTimeoutSeconds,
    capabilities,
    capabilitiesLoading,
    capabilitiesError,
    loadCapabilities,
    preflight,
    canSubmit,
    submit,
    cancelTransfer: () => submissionController.current?.abort(),
    phase,
    transfer,
    submitError,
    setSubmitError,
    retryNotice,
    cancellationNotice,
    cancelRecovery,
    retryCancellation,
    heading,
    history,
    busyJobId,
    cancelCandidate,
    setCancelCandidate,
    confirmCancel,
    prepareRetry,
  };
}
