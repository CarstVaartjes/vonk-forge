import { useEffect, useMemo, useState } from "react";
import { canonicalRecipeSelector, readableProfile } from "../../api/types";
import type {
  ControlApi,
  FleetProfile,
  FleetProfileNumber,
  FleetProfileRead,
  FleetProfileInput,
  LibraryViewRecipeDetail,
} from "../../api/types";
import { useLibraryNodeName } from "./library-node-names";
import { RecipeOptionSelects, effectiveChoices } from "../ui/recipe-option-selects";
import type { OptionChoices } from "../ui/recipe-option-selects";

const ALIAS_ROLE_GROUPS: readonly (readonly [string, ReadonlySet<string>])[] = [
  ["chat", new Set(["chat", "text-generation"])],
  ["code", new Set(["code-generation"])],
  [
    "vision",
    new Set([
      "image-understanding",
      "video-understanding",
      "audio-understanding",
      "ocr",
      "object-detection",
      "person-detection",
      "pose-estimation",
      "segmentation",
    ]),
  ],
  ["embeddings", new Set(["embedding"])],
  [
    "image",
    new Set(["image-generation", "image-editing", "image-upscaling", "background-removal"]),
  ],
  ["video", new Set(["video-generation"])],
  [
    "speech",
    new Set([
      "audio-generation",
      "text-to-speech",
      "speech-recognition",
      "voice-cloning",
      "voice-design",
    ]),
  ],
  [
    "3d",
    new Set([
      "3d-generation",
      "material-estimation",
      "parametric-body-model",
      "motion-capture",
      "motion-generation",
      "retopology",
    ]),
  ],
  ["decision", new Set(["decision"])],
];

/** The base default alias for a recipe's highest-priority declared role. */
export function defaultAliasForRoles(
  capabilities: readonly string[] | undefined,
): string | undefined {
  if (!capabilities || capabilities.length === 0) return undefined;
  const served = new Set(capabilities);
  const match = ALIAS_ROLE_GROUPS.find(([, words]) => [...served].some((word) => words.has(word)));
  return match?.[0];
}

/** The next free alias in a profile; a repeated role takes -2, -3, and so on. */
export function suggestAssignmentAlias(
  capabilities: readonly string[] | undefined,
  taken: readonly string[] = [],
): string | undefined {
  const base = defaultAliasForRoles(capabilities);
  if (!base) return undefined;
  const occupied = new Set(taken.filter(Boolean).map((value) => value.toLowerCase()));
  if (!occupied.has(base.toLowerCase())) return base;
  let ordinal = 2;
  while (occupied.has(`${base}-${ordinal}`.toLowerCase())) ordinal += 1;
  return `${base}-${ordinal}`;
}

function nextProfileNumber(profiles: FleetProfileRead[]): FleetProfileNumber {
  return Math.max(0, ...profiles.map((profile) => profile.number)) + 1;
}

function inputFromProfile(profile: FleetProfile): FleetProfileInput {
  return { ...profile.definition, expected_revision: profile.revision };
}

export function LibraryProfileComposer({
  api,
  detail,
  preferredNodeId,
}: {
  api: ControlApi;
  detail: LibraryViewRecipeDetail;
  preferredNodeId?: string;
}) {
  const nodeName = useLibraryNodeName();
  const [open, setOpen] = useState(false);
  const [profiles, setProfiles] = useState<FleetProfileRead[]>([]);
  const [target, setTarget] = useState("new");
  const [name, setName] = useState(`${detail.recipe.title} ready`);
  const [description, setDescription] = useState(
    `Keep ${detail.recipe.title} ready on its selected Spark group.`,
  );
  const [desiredState, setDesiredState] = useState<"installed" | "running">("running");
  const [assignmentName, setAssignmentName] = useState(
    () => suggestAssignmentAlias(detail.recipe.capabilities) ?? detail.recipe.slug,
  );
  const [aliasEdited, setAliasEdited] = useState(false);
  const [groupIndex, setGroupIndex] = useState(0);
  const [loadingProfiles, setLoadingProfiles] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState<FleetProfile>();
  const recipeOptions = detail.definition.options ?? [];
  const [chosenOptions, setChosenOptions] = useState<OptionChoices>({});
  const eligibleGroups = useMemo(
    () =>
      detail.placement
        .flatMap((placement) => placement.recommendations.filter((group) => group.eligible))
        .sort(
          (left, right) =>
            Number(right.node_ids.includes(preferredNodeId ?? "")) -
            Number(left.node_ids.includes(preferredNodeId ?? "")),
        ),
    [detail.placement, preferredNodeId],
  );
  const group = eligibleGroups[groupIndex];
  const modelVariant = detail.model_documents[0]?.model_document.identity.variant;
  const recipeSelector = canonicalRecipeSelector(detail.recipe);
  const selectedProfile = useMemo(
    () =>
      target === "new"
        ? undefined
        : profiles.filter(readableProfile).find((profile) => String(profile.number) === target),
    [profiles, target],
  );
  const suggestedAssignmentName = useMemo(() => {
    const taken = (selectedProfile?.definition.assignments ?? [])
      .map((assignment) => assignment.assignment_name)
      .filter((name): name is string => typeof name === "string" && name.length > 0);
    return suggestAssignmentAlias(detail.recipe.capabilities, taken) ?? detail.recipe.slug;
  }, [detail.recipe.capabilities, detail.recipe.slug, selectedProfile]);

  useEffect(() => {
    if (!aliasEdited) setAssignmentName(suggestedAssignmentName);
  }, [aliasEdited, suggestedAssignmentName]);

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    setLoadingProfiles(true);
    void api
      .profiles(controller.signal)
      .then((result) => {
        setProfiles(result.profiles);
        setError("");
      })
      .catch((value) => {
        if (!controller.signal.aborted)
          setError(value instanceof Error ? value.message : "Saved profiles are unavailable.");
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoadingProfiles(false);
      });
    return () => controller.abort();
  }, [api, open]);

  const topology = detail.definition.topology;
  if (!topology) return null;

  async function save() {
    if (!group || saving) return;
    setSaving(true);
    setError("");
    const assignment = {
      recipe_selector: recipeSelector,
      spark_ids: group.nodes.map((node) => node.node_id).sort(),
      ...(desiredState === "running" && assignmentName.trim()
        ? { assignment_name: assignmentName.trim() }
        : {}),
      ...(modelVariant !== undefined ? { model_variant: modelVariant } : {}),
      desired_state: desiredState,
      // Every option is sent explicitly; untouched ones carry the recipe default.
      ...(recipeOptions.length > 0
        ? { option_choices: effectiveChoices(recipeOptions, chosenOptions) }
        : {}),
    } satisfies NonNullable<FleetProfileInput["assignments"]>[number];
    try {
      const existing =
        target === "new"
          ? undefined
          : profiles.filter(readableProfile).find((profile) => String(profile.number) === target);
      if (target !== "new" && !existing) throw new Error("Choose a saved profile.");
      if (
        existing?.assignments.some(
          (item) =>
            item.recipe_selector === assignment.recipe_selector &&
            item.spark_ids.join(",") === assignment.spark_ids.join(","),
        )
      ) {
        throw new Error("This recipe and Spark group are already part of the selected profile.");
      }
      const input = existing
        ? inputFromProfile(existing)
        : ({
            expected_revision: 0,
            name,
            description,
            installation_policy: "keep-cached" as const,
            labels: { source: "library" },
            favorite: profiles.length === 0,
            assignments: [],
          } satisfies FleetProfileInput);
      input.assignments = [...(input.assignments ?? []), assignment];
      const result = await api.autosaveProfile(
        existing?.number ?? nextProfileNumber(profiles),
        input,
      );
      setSaved(result);
    } catch (value) {
      setError(
        value instanceof Error ? value.message : "The recipe could not be added to a profile.",
      );
    } finally {
      setSaving(false);
    }
  }

  if (!open)
    return (
      <button
        type="button"
        className="button secondary profile-composer-open"
        disabled={eligibleGroups.length === 0}
        title={
          eligibleGroups.length === 0
            ? "No eligible Spark group is available for this recipe"
            : undefined
        }
        onClick={() => setOpen(true)}
      >
        Add to Fleet Profile
      </button>
    );
  if (saved)
    return (
      <section className="profile-composer-success" aria-live="polite">
        <div>
          <strong>{saved.name} is ready</strong>
          <p>
            {detail.recipe.title} is saved on profile {saved.number} across{" "}
            {group?.nodes.length ?? 0} Sparks.
          </p>
          {(saved.warnings ?? []).length > 0 && (
            <ul>
              {(saved.warnings ?? []).map((warning) => (
                <li key={warning}>{warning}</li>
              ))}
            </ul>
          )}
        </div>
        <a className="button" href={`/library/profiles?profile=${saved.number}`}>
          Review and load profile {saved.number}
        </a>
      </section>
    );

  return (
    <section className="library-profile-composer" aria-labelledby="profile-composer-title">
      <header>
        <div>
          <h4 id="profile-composer-title">Add recipe to a Fleet Profile</h4>
          <p>
            Save a recipe choice and Spark group. The latest compatible cached revision is selected
            when the profile loads.
          </p>
        </div>
        <button type="button" className="secondary-button" onClick={() => setOpen(false)}>
          Close
        </button>
      </header>
      <div className="profile-composer-grid">
        <label>
          <span>Destination</span>
          <select
            value={target}
            disabled={loadingProfiles}
            onChange={(event) => setTarget(event.target.value)}
          >
            <option value="new">New Fleet Profile</option>
            {profiles.map((profile) =>
              readableProfile(profile) ? (
                <option key={profile.number} value={profile.number}>
                  Profile {profile.number} · {profile.name} · {profile.assignments.length} workloads
                </option>
              ) : (
                <option key={profile.number} value={profile.number} disabled>
                  Profile {profile.number} · Definition unavailable
                </option>
              ),
            )}
          </select>
        </label>
        {target === "new" && (
          <>
            <label>
              <span>Profile name</span>
              <input
                value={name}
                maxLength={120}
                onChange={(event) => setName(event.target.value)}
              />
            </label>
            <label className="profile-composer-wide">
              <span>Purpose</span>
              <textarea
                value={description}
                maxLength={1000}
                rows={2}
                onChange={(event) => setDescription(event.target.value)}
              />
            </label>
          </>
        )}
        <label>
          <span>Desired state</span>
          <select
            value={desiredState}
            onChange={(event) => setDesiredState(event.target.value as "installed" | "running")}
          >
            <option value="running">Running</option>
            <option value="installed">Installed</option>
          </select>
        </label>
        <label>
          <span>Assignment name</span>
          <input
            value={assignmentName}
            maxLength={128}
            placeholder={suggestedAssignmentName}
            onChange={(event) => {
              setAliasEdited(true);
              setAssignmentName(event.target.value);
            }}
          />
        </label>
        <label className="profile-composer-wide">
          <span>Spark group</span>
          <select
            value={groupIndex}
            onChange={(event) => setGroupIndex(Number(event.target.value))}
          >
            {eligibleGroups.map((candidate, index) => (
              <option
                key={`${candidate.topology_name}:${candidate.node_ids.join(":")}`}
                value={index}
              >
                {candidate.nodes.map((node) => nodeName(node.node_id)).join(" + ")} ·{" "}
                {candidate.load_state === "loaded"
                  ? "running"
                  : candidate.install_state === "complete"
                    ? "installed"
                    : "ready"}
              </option>
            ))}
          </select>
        </label>
      </div>
      <RecipeOptionSelects
        idPrefix="composer-option"
        options={recipeOptions}
        value={chosenOptions}
        onChange={setChosenOptions}
      />
      {group && (
        <ol className="profile-rank-preview" aria-label="Selected Sparks">
          {group.nodes.map((node) => (
            <li key={node.node_id}>
              <span>Spark</span>
              <strong>{nodeName(node.node_id)}</strong>
              <small>{node.node_id}</small>
            </li>
          ))}
        </ol>
      )}
      {error && (
        <p className="dialog-error" role="alert">
          {error}
        </p>
      )}
      <footer>
        <span>
          {group?.nodes.length ?? 0} {group?.nodes.length === 1 ? "Spark" : "Sparks"} · selector{" "}
          {recipeSelector}
        </span>
        <button
          type="button"
          disabled={!group || saving || (target === "new" && !name.trim())}
          onClick={() => void save()}
        >
          {saving ? "Saving profile…" : target === "new" ? "Create Fleet Profile" : "Add workload"}
        </button>
      </footer>
    </section>
  );
}
