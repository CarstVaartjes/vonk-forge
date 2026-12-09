import { integerInput } from "../../api/job-numbers";
import { formatBytes } from "../../lib/fleet";
import { humanizeIdentifier } from "../library/library-technical-details";
import { parameterRange, scalarText, wholeNumberInput } from "./artifact-job-form";
import type { ArtifactJobState } from "./use-artifact-job";

/** The job form: interface, prompt, recipe settings, input files and timeout, then the preflight and submit. */
export function ArtifactJobComposer({ job }: { job: ArtifactJobState }) {
  const {
    jobInterfaces,
    interfaceIndex,
    setInterfaceIndex,
    textSlot,
    prompt,
    setPrompt,
    parameters,
    values,
    setValues,
    inputSlots,
    setFilesBySlot,
    timeoutSeconds,
    setTimeoutSeconds,
    capabilitiesError,
    capabilitiesLoading,
    loadCapabilities,
    contract,
    loadContract,
    retryNotice,
    submitError,
    setSubmitError,
    cancelRecovery,
    busyJobId,
    retryCancellation,
    phase,
    transfer,
    canSubmit,
    activeRun,
    capabilities,
    submit,
    cancelTransfer,
  } = job;
  const {
    controllerFileLimit,
    controllerTotalLimit,
    promptLimit,
    selectedFiles,
    parameterErrors,
    promptBytes,
    fileBytes,
    inputCount,
    inputErrors,
    maximumTimeout,
    preflightErrors,
    outputLimits,
  } = job.preflight;
  return (
    <form
      className="artifact-job-form"
      onSubmit={(event) => {
        event.preventDefault();
        void submit();
      }}
      noValidate
    >
      {jobInterfaces.length > 1 && (
        <label htmlFor="artifact-job-interface">
          <span>Job interface</span>
          <select
            id="artifact-job-interface"
            aria-label="Job interface"
            value={interfaceIndex}
            onChange={(event) => setInterfaceIndex(Number(event.target.value))}
          >
            {jobInterfaces.map((item, index) => (
              // biome-ignore lint/suspicious/noArrayIndexKey: interfaces are keyed by position: the select value is the index
              <option value={index} key={`${item.adapter}:${index}`}>
                {humanizeIdentifier(item.adapter)} · {item.input?.slots?.length ?? 0} bounded slot
                {item.input?.slots?.length === 1 ? "" : "s"}
              </option>
            ))}
          </select>
          <small>
            Each declared interface keeps its own exact input and output boundary. Changing
            interface clears local, unsubmitted inputs.
          </small>
        </label>
      )}
      {textSlot && (
        <label htmlFor="artifact-job-prompt">
          <span>
            {textSlot.label}
            {textSlot.min_files > 0 ? "" : " (optional)"}
          </span>
          <textarea
            id="artifact-job-prompt"
            rows={5}
            value={prompt}
            onChange={(event) => setPrompt(event.target.value)}
            aria-label={textSlot.label}
            aria-required={textSlot.min_files > 0 ? "true" : undefined}
            aria-invalid={
              inputErrors.some((error) => error.startsWith(`${textSlot.label}:`)) || undefined
            }
            aria-describedby="artifact-job-prompt-help"
            placeholder="Describe the artifact to produce"
          />
          <small id="artifact-job-prompt-help">
            {textSlot.description} Saved as UTF-8 <code>prompt.txt</code> ·{" "}
            {formatBytes(promptBytes)} of {formatBytes(promptLimit)}
          </small>
        </label>
      )}
      {!textSlot && (
        <div className="artifact-job-contract-notice">
          <strong>No prompt control declared</strong>
          <p>
            This recipe revision does not authorize a prompt file. Add its required source files
            below, or update the recipe contract before expecting text-guided output.
          </p>
        </div>
      )}
      {parameters.length > 0 && (
        <fieldset className="artifact-job-parameters">
          <legend>Recipe settings</legend>
          {parameters.map((parameter) => {
            const value = values[parameter.name] ?? parameter.default;
            const error = parameterErrors.find((item) => item.name === parameter.name)?.error;
            const describedBy = `${parameter.name}-help${error ? ` ${parameter.name}-error` : ""}`;
            const label = parameter.label ?? humanizeIdentifier(parameter.name);
            const unit = parameter.unit ? ` (${parameter.unit})` : "";
            const help = [parameter.description, parameterRange(parameter)]
              .filter(Boolean)
              .join(" ");
            const id = `artifact-job-${parameter.name}`;
            if (parameter.type === "boolean")
              return (
                <label className="artifact-job-check" key={parameter.name}>
                  <input
                    type="checkbox"
                    checked={Boolean(value)}
                    onChange={(event) =>
                      setValues((current) => ({
                        ...current,
                        [parameter.name]: event.target.checked,
                      }))
                    }
                  />
                  <span>
                    <strong>{label}</strong>
                    <small id={`${parameter.name}-help`}>{help}</small>
                  </span>
                </label>
              );
            const control =
              parameter.type === "enum" ? (
                <select
                  id={id}
                  value={scalarText(value)}
                  aria-label={label}
                  aria-describedby={describedBy}
                  onChange={(event) =>
                    setValues((current) => ({
                      ...current,
                      [parameter.name]:
                        parameter.allowed_values.find(
                          (item) => scalarText(item) === event.target.value,
                        ) ?? parameter.default,
                    }))
                  }
                >
                  {parameter.allowed_values.map((item) => (
                    <option key={scalarText(item)} value={scalarText(item)}>
                      {scalarText(item)}
                    </option>
                  ))}
                </select>
              ) : (
                <input
                  id={id}
                  type="text"
                  inputMode={
                    parameter.type === "integer"
                      ? "numeric"
                      : parameter.type === "float"
                        ? "decimal"
                        : undefined
                  }
                  pattern={parameter.type === "integer" ? "-?[0-9]*" : undefined}
                  value={scalarText(value)}
                  aria-label={label}
                  aria-invalid={Boolean(error)}
                  aria-describedby={describedBy}
                  onChange={(event) =>
                    setValues((current) => ({
                      ...current,
                      [parameter.name]:
                        parameter.type === "integer"
                          ? integerInput(event.target.value)
                          : event.target.value,
                    }))
                  }
                />
              );
            return (
              <label key={parameter.name} htmlFor={id}>
                <span>
                  {label}
                  {unit}
                </span>
                {control}
                <small id={`${parameter.name}-help`}>{help}</small>
                {error && (
                  <small className="artifact-job-field-error" id={`${parameter.name}-error`}>
                    {error}
                  </small>
                )}
              </label>
            );
          })}
        </fieldset>
      )}
      {inputSlots.map((slot) => {
        const fileMedia = slot.media_types.filter((mediaType) => mediaType !== "text/plain");
        if (fileMedia.length === 0) return null;
        const id = `artifact-job-files-${slot.id}`;
        const fieldErrors = inputErrors.filter((error) => error.startsWith(`${slot.label}:`));
        const helpId = `${id}-help`;
        const errorId = `${id}-error`;
        return (
          <label htmlFor={id} key={slot.id}>
            <span>
              {slot.label}
              {slot.min_files > 0 && slot.id !== textSlot?.id ? "" : " (optional)"}
            </span>
            <input
              id={id}
              type="file"
              multiple={slot.max_files > 1}
              required={slot.min_files > 0 && slot.id !== textSlot?.id}
              accept={[...fileMedia, ...slot.extensions].join(",")}
              aria-label={slot.label}
              aria-invalid={fieldErrors.length > 0 || undefined}
              aria-describedby={`${helpId}${fieldErrors.length ? ` ${errorId}` : ""}`}
              onChange={(event) =>
                setFilesBySlot((current) => ({
                  ...current,
                  [slot.id]: Array.from(event.target.files ?? []),
                }))
              }
            />
            <small id={helpId}>
              {slot.description} {fileMedia.join(" · ")} · {slot.min_files}–{slot.max_files} files ·{" "}
              {formatBytes(Math.min(slot.max_file_bytes, controllerFileLimit))} each ·{" "}
              {formatBytes(Math.min(slot.max_total_bytes, controllerTotalLimit))} total
            </small>
            {fieldErrors.length > 0 && (
              <small className="artifact-job-field-error" id={errorId}>
                {fieldErrors.join(" ")}
              </small>
            )}
          </label>
        );
      })}
      {selectedFiles.length > 0 && (
        <ul className="artifact-input-list" aria-label="Selected input files">
          {selectedFiles.map(({ slot, file }) => (
            <li key={`${slot.id}:${file.name}:${file.lastModified}`}>
              <span>{file.name}</span>
              <small>
                {slot.label} · {file.type || "Unknown media type"} · {formatBytes(file.size)}
              </small>
            </li>
          ))}
        </ul>
      )}
      <label htmlFor="artifact-job-timeout">
        <span>Inactivity timeout</span>
        <input
          id="artifact-job-timeout"
          type="number"
          min={1}
          max={maximumTimeout}
          value={typeof timeoutSeconds === "string" ? timeoutSeconds : String(timeoutSeconds)}
          aria-label="Inactivity timeout"
          onChange={(event) => setTimeoutSeconds(wholeNumberInput(event.target.value))}
        />
        <small>
          Seconds without reported job progress before stopping. Maximum: {maximumTimeout} seconds.
        </small>
      </label>
      {capabilitiesError && (
        <div className="artifact-job-error" role="alert">
          <strong>Storage preflight unavailable</strong>
          <p>{capabilitiesError}</p>
          <p>Submission stays disabled until the controller can report its current limits.</p>
          <button
            type="button"
            className="button secondary"
            disabled={capabilitiesLoading}
            onClick={() => void loadCapabilities()}
          >
            {capabilitiesLoading ? "Retrying preflight…" : "Retry storage preflight"}
          </button>
        </div>
      )}
      {contract.kind === "unreadable" && (
        <div className="artifact-job-error" role="alert">
          <strong>Recipe settings unavailable</strong>
          <p>{contract.detail}</p>
          <p>Submission stays disabled until the controller can report the job contract.</p>
          <button type="button" className="button secondary" onClick={() => void loadContract()}>
            Retry recipe settings
          </button>
        </div>
      )}
      <section
        className={`artifact-job-preflight${preflightErrors.length ? " has-errors" : ""}`}
        aria-label="Job preflight"
      >
        <div>
          <strong>{preflightErrors.length ? "Resolve preflight checks" : "Ready to submit"}</strong>
          <span>
            {inputCount} input{inputCount === 1 ? "" : "s"} · {formatBytes(promptBytes + fileBytes)}{" "}
            · up to {outputLimits.max_files} outputs
          </span>
        </div>
        {capabilities && (
          <p className="artifact-storage-capacity">
            Controller storage: {formatBytes(capabilities.storage.remaining_bytes)} free of{" "}
            {formatBytes(capabilities.storage.max_stored_bytes)}
          </p>
        )}
        {preflightErrors.length > 0 && (
          <ul>
            {preflightErrors.map((error) => (
              <li key={error}>{error}</li>
            ))}
          </ul>
        )}
        <details>
          <summary>Output boundary</summary>
          <p>
            {formatBytes(outputLimits.max_total_bytes)} total ·{" "}
            {formatBytes(outputLimits.max_file_bytes)} per file ·{" "}
            {outputLimits.allowed_media_types.join(" · ")}
          </p>
        </details>
      </section>
      {retryNotice && (
        <p className="artifact-job-notice" role="status">
          {retryNotice}
        </p>
      )}
      {submitError && (
        <div className="artifact-job-error" role="alert">
          <strong>Submission needs recovery</strong>
          <p>{submitError}</p>
          <button type="button" className="button secondary" onClick={() => setSubmitError("")}>
            Retry
          </button>
        </div>
      )}
      {cancelRecovery && (
        <div className="artifact-job-error" role="alert">
          <strong>Cancellation needs recovery</strong>
          <p>
            Job {cancelRecovery.jobId}, request {cancelRecovery.requestId}: {cancelRecovery.message}
          </p>
          <button
            type="button"
            className="button secondary"
            disabled={busyJobId === cancelRecovery.jobId}
            onClick={() => void retryCancellation()}
          >
            {busyJobId === cancelRecovery.jobId ? "Retrying cancellation…" : "Retry cancellation"}
          </button>
        </div>
      )}
      {phase && (
        <div className="artifact-transfer" role="status" aria-live="polite">
          <div>
            <strong>{phase}</strong>
            <span>
              {transfer
                ? `${formatBytes(transfer.loaded)} of ${formatBytes(transfer.total)}`
                : "Preparing…"}
            </span>
          </div>
          {transfer && <progress value={transfer.loaded} max={Math.max(transfer.total, 1)} />}
          <button type="button" className="button secondary" onClick={cancelTransfer}>
            Cancel transfer
          </button>
        </div>
      )}
      <button type="submit" disabled={!canSubmit}>
        {activeRun && contract.kind === "awaiting"
          ? "Loading recipe settings…"
          : contract.kind === "unreadable"
            ? "Recipe settings required"
            : capabilities
              ? "Submit artifact job"
              : capabilitiesError
                ? "Storage preflight required"
                : "Checking controller capacity…"}
      </button>
    </form>
  );
}
