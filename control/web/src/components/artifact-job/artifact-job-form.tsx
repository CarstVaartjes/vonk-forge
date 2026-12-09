import type {
  ArtifactJobCapabilities,
  ArtifactJobParameter,
  ArtifactJobParameterValue,
  ArtifactJobInterface,
} from "../../api/types";
import { isJobInteger, isJobNumber, jobNumberText } from "../../api/job-numbers";
import type { JobRecipeInterface } from "../../lib/artifact-job";
import { formatBytes } from "../../lib/fleet";

export const CONTROLLER_FILE_LIMIT = 512 * 1024 * 1024;
export const CONTROLLER_TOTAL_LIMIT = 1024 * 1024 * 1024;
// Request transport fields have Controller-owned bounds within safe integers.
export function boundedRequestInteger(value: number, maximum: number): number {
  if (!Number.isSafeInteger(value) || value < 1 || value > maximum) {
    throw new Error("Request integer is outside the Controller transport boundary");
  }
  return value;
}
/** A typed whole number within the safe range; anything else stays the text being edited. */
export function wholeNumberInput(text: string): number | string {
  const value = Number(text);
  return /^-?(?:0|[1-9][0-9]*)$/.test(text) && Number.isSafeInteger(value) ? value + 0 : text;
}
type RecipeInput = NonNullable<JobRecipeInterface["input"]>;
export type RecipeInputSlot = NonNullable<RecipeInput["slots"]>[number];
// A knob value as the form holds it: typed, or the text being edited while it is not yet valid.
export type Scalar = ArtifactJobParameterValue;
type RecipeParameter = ArtifactJobParameter;
export type ContractState =
  | { kind: "awaiting" }
  | { kind: "received"; parameters: RecipeParameter[] }
  | { kind: "unreadable"; detail: string };
export const outputMedia: Record<ArtifactJobInterface, string[]> = {
  "image-job": ["image/png", "image/jpeg", "image/webp"],
  "audio-job": ["audio/wav", "audio/mpeg", "audio/flac"],
  "video-job": ["video/mp4", "video/webm"],
  "mesh-job": ["model/gltf-binary", "model/gltf+json"],
  "artifact-job": [
    "application/json",
    "text/plain",
    "application/octet-stream",
    "application/pdf",
    "image/png",
    "image/jpeg",
    "image/webp",
  ],
};

export function filename(value: string): string {
  const clean = value.replace(/[^A-Za-z0-9._-]+/g, "-").replace(/^-+|-+$/g, "");
  return (clean || "input").slice(0, 128);
}

export function scalarText(value: Scalar): string {
  return isJobNumber(value) ? jobNumberText(value) : String(value);
}

export function parameterDefaults(parameters: RecipeParameter[]): Record<string, Scalar> {
  return Object.fromEntries(parameters.map((parameter) => [parameter.name, parameter.default]));
}

export function parameterRange(parameter: RecipeParameter): string | undefined {
  if (parameter.type !== "integer" && parameter.type !== "float") return undefined;
  const { minimum, maximum, step } = parameter;
  const bounds =
    minimum != null && maximum != null
      ? `${scalarText(minimum)} to ${scalarText(maximum)}`
      : minimum != null
        ? `at least ${scalarText(minimum)}`
        : maximum != null
          ? `at most ${scalarText(maximum)}`
          : "";
  if (!bounds) return undefined;
  return step != null ? `${bounds}, in steps of ${scalarText(step)}` : bounds;
}

// Only whether the text parses; range and step are the Controller's to refuse.
export function parameterError(parameter: RecipeParameter, value: Scalar): string | undefined {
  if (parameter.type === "integer" && !isJobInteger(value)) return "Enter a whole number.";
  if (
    parameter.type === "float" &&
    typeof value === "string" &&
    (value.trim() === "" || !Number.isFinite(Number(value)))
  )
    return "Enter a number.";
  return undefined;
}

/** What the form holds, checked against the recipe's job contract and the Controller's limits before any upload. */
export function jobPreflight({
  jobInterface,
  inputSlots,
  textSlot,
  filesBySlot,
  prompt,
  parameters,
  values,
  capabilities,
  timeoutSeconds,
}: {
  jobInterface: JobRecipeInterface;
  inputSlots: RecipeInputSlot[];
  textSlot: RecipeInputSlot | undefined;
  filesBySlot: Record<string, File[]>;
  prompt: string;
  parameters: RecipeParameter[];
  values: Record<string, Scalar>;
  capabilities: ArtifactJobCapabilities | undefined;
  timeoutSeconds: number | string;
}) {
  const controllerFileLimit = capabilities?.transport.max_input_file_bytes ?? CONTROLLER_FILE_LIMIT;
  const controllerTotalLimit =
    capabilities?.transport.max_input_total_bytes ?? CONTROLLER_TOTAL_LIMIT;
  const allowsPromptFile = textSlot !== undefined;
  const promptLimit = Math.min(
    textSlot?.max_file_bytes ?? controllerFileLimit,
    controllerFileLimit,
  );
  const selectedFiles = inputSlots.flatMap((slot) =>
    (filesBySlot[slot.id] ?? []).map((file) => ({ slot, file })),
  );
  const parameterErrors = parameters.flatMap((parameter) => {
    const error = parameterError(parameter, values[parameter.name] ?? parameter.default);
    return error ? [{ name: parameter.name, error }] : [];
  });
  const promptBytes = new TextEncoder().encode(prompt.trim()).byteLength;
  const fileBytes = selectedFiles.reduce((total, item) => total + item.file.size, 0);
  const inputCount = selectedFiles.length + (allowsPromptFile && prompt.trim() ? 1 : 0);
  const inputErrors: string[] = [];
  for (const slot of inputSlots) {
    const slotFiles = filesBySlot[slot.id] ?? [];
    const promptCount = slot.id === textSlot?.id && prompt.trim() ? 1 : 0;
    const count = slotFiles.length + promptCount;
    const total =
      slotFiles.reduce((sum, file) => sum + file.size, 0) + (promptCount ? promptBytes : 0);
    if (count < slot.min_files)
      inputErrors.push(
        `${slot.label}: add at least ${slot.min_files} file${slot.min_files === 1 ? "" : "s"}.`,
      );
    if (count > slot.max_files)
      inputErrors.push(
        `${slot.label}: use no more than ${slot.max_files} file${slot.max_files === 1 ? "" : "s"}.`,
      );
    if (slotFiles.some((file) => file.size > Math.min(slot.max_file_bytes, controllerFileLimit)))
      inputErrors.push(
        `${slot.label}: every file must be ${formatBytes(Math.min(slot.max_file_bytes, controllerFileLimit))} or smaller.`,
      );
    if (
      slot.extensions.length > 0 &&
      slotFiles.some(
        (file) =>
          !slot.extensions.some((extension) =>
            file.name.toLowerCase().endsWith(extension.toLowerCase()),
          ),
      )
    )
      inputErrors.push(
        `${slot.label}: every filename must end in ${slot.extensions.join(" or ")}.`,
      );
    if (total > Math.min(slot.max_total_bytes, controllerTotalLimit))
      inputErrors.push(
        `${slot.label}: combined files must be ${formatBytes(Math.min(slot.max_total_bytes, controllerTotalLimit))} or smaller.`,
      );
  }
  if (inputCount > (capabilities?.transport.max_input_files ?? 32))
    inputErrors.push(
      `Use no more than ${capabilities?.transport.max_input_files ?? 32} inputs across all slots.`,
    );
  if (promptBytes > promptLimit)
    inputErrors.push(`Prompt exceeds the ${formatBytes(promptLimit)} input limit.`);
  if (promptBytes + fileBytes > controllerTotalLimit)
    inputErrors.push(`Combined inputs must be ${formatBytes(controllerTotalLimit)} or smaller.`);
  if (capabilities && promptBytes + fileBytes > capabilities.storage.remaining_bytes)
    inputErrors.push(
      `Artifact storage has only ${formatBytes(capabilities.storage.remaining_bytes)} remaining.`,
    );
  const normalizedNames = selectedFiles
    .map((item) => filename(item.file.name))
    .concat(textSlot && prompt.trim() ? ["prompt.txt"] : []);
  if (new Set(normalizedNames).size !== normalizedNames.length)
    inputErrors.push("Input filenames must be unique after removing unsupported characters.");
  if (normalizedNames.some((name) => capabilities?.transport.reserved_input_names.includes(name)))
    inputErrors.push("One selected filename is reserved by the controller.");
  const maximumTimeout = capabilities?.transport.max_timeout_seconds ?? 3600;
  if (typeof timeoutSeconds !== "number" || timeoutSeconds < 1 || timeoutSeconds > maximumTimeout)
    inputErrors.push(`Inactivity timeout must be between 1 and ${maximumTimeout} seconds.`);
  const output = jobInterface.output;
  const outputSlots = output?.slots ?? [];
  const outputContractReady =
    Boolean(output) && outputSlots.length > 0 && typeof output.max_total_bytes === "number";
  if (!outputContractReady)
    inputErrors.push("This recipe revision has no complete artifact output contract.");
  const preflightErrors = [
    ...parameterErrors.map((item) => `${item.name}: ${item.error}`),
    ...inputErrors,
  ];
  const exactOutputMedia = [...new Set(outputSlots.flatMap((slot) => slot.media_types))];
  const outputLimits = {
    max_files: boundedRequestInteger(
      Math.min(
        Math.max(
          outputSlots.reduce<number>((total, slot) => total + slot.max_files, 0),
          1,
        ),
        capabilities?.transport.max_output_files ?? 32,
      ),
      capabilities?.transport.max_output_files ?? 32,
    ),
    max_file_bytes: Math.min(
      outputSlots.reduce((maximum, slot) => Math.max(maximum, slot.max_file_bytes), 1),
      capabilities?.transport.max_output_file_bytes ?? 1024 ** 3,
    ),
    max_total_bytes: Math.min(
      output?.max_total_bytes ?? 1,
      capabilities?.transport.max_output_total_bytes ?? 2 * 1024 ** 3,
    ),
    allowed_media_types:
      exactOutputMedia.length > 0 ? exactOutputMedia : outputMedia[jobInterface.adapter],
  };
  return {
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
  };
}
