import type { RecipeQuickProbe as QuickProbe } from "../../api/types";
import { Time } from "../ui/primitives";
import { useProbeLaneLabel, useProbeSuiteMeaning } from "./library-vocabulary";
import "./library-recipe-quick-probe.css";

type ProbeResult = NonNullable<QuickProbe["standard"]>;
type ProbeLane = ProbeResult["lanes"][number];
type ProbeMeasure = NonNullable<ProbeLane["measure"]>;

function isNil(value: unknown): value is null | undefined {
  return value === null || value === undefined;
}

function withUnit(value: number, unit: string): string {
  return `${value} ${unit}`;
}

function optionalUnit(value: number | null | undefined, unit: string): string | null {
  return isNil(value) ? null : withUnit(value, unit);
}

function joined(parts: (string | null)[]): string {
  return parts.filter((part): part is string => part !== null).join(", ");
}

function measureText(measure: ProbeMeasure): string {
  switch (measure.kind) {
    case "decode":
      return joined([
        `${measure.output_tokens} tokens`,
        optionalUnit(measure.reasoning_tokens, "reasoning tokens"),
        isNil(measure.tokens_per_second)
          ? "rate not reported"
          : withUnit(measure.tokens_per_second, "tokens/s"),
        `first token ${withUnit(measure.ttft_ms, "ms")}`,
        `last token ${withUnit(measure.last_token_ms, "ms")}`,
        isNil(measure.temperature) ? null : `temperature ${measure.temperature}`,
      ]);
    case "prefill":
      return joined([
        optionalUnit(measure.prompt_tokens, "prompt tokens"),
        `first token ${withUnit(measure.ttft_ms, "ms")}`,
        isNil(measure.prefill_tokens_per_second)
          ? "prefill rate not reported"
          : withUnit(measure.prefill_tokens_per_second, "tokens/s"),
        isNil(measure.replay_ttft_ms)
          ? null
          : `replay first token ${withUnit(measure.replay_ttft_ms, "ms")}`,
        isNil(measure.replay_speedup) ? null : `replay speedup ${measure.replay_speedup}x`,
      ]);
    case "burst":
      return joined([
        `${measure.requests} requests`,
        `${measure.output_tokens} tokens each`,
        isNil(measure.aggregate_tokens_per_second)
          ? "aggregate rate not reported"
          : `${withUnit(measure.aggregate_tokens_per_second, "tokens/s")} together`,
        `longest gap ${withUnit(measure.max_gap_ms, "ms")}`,
        `last token ${withUnit(measure.last_token_ms, "ms")}`,
      ]);
    case "check":
      return `${measure.passed ? "passed" : "failed"}, latency ${withUnit(
        measure.latency_ms,
        "ms",
      )}`;
    case "throughput":
      return joined([
        `${measure.items} items`,
        withUnit(measure.items_per_second, "items/s"),
        `latency ${withUnit(measure.latency_ms, "ms")}`,
      ]);
    case "real-time":
      return joined([
        withUnit(measure.audio_seconds, "s audio"),
        `latency ${withUnit(measure.latency_ms, "ms")}`,
        `real-time factor ${measure.real_time_factor}`,
      ]);
    case "latency":
      return joined([
        `latency ${withUnit(measure.latency_ms, "ms")}`,
        optionalUnit(measure.output_tokens, "output tokens"),
      ]);
    default:
      return "measured";
  }
}

function choicesLabel(choices: Record<string, string>): string {
  return Object.entries(choices)
    .sort(([left], [right]) => left.localeCompare(right))
    .map(([name, value]) => `${name}=${value}`)
    .join(", ");
}

function ProbeResultView({
  heading,
  result,
  kind,
}: {
  heading: string;
  result: ProbeResult;
  kind: "standard" | "variant";
}) {
  const laneLabel = useProbeLaneLabel();
  const suiteMeaning = useProbeSuiteMeaning();
  const suite = String(result.suite);
  const meaning = suiteMeaning(suite);
  return (
    <div className="quick-probe-result" data-probe={kind}>
      <header>
        <strong>{heading}</strong>
        <span>
          Probe {suite} · measured <Time value={result.measured_at} />
        </span>
        {meaning ? <small>{meaning}</small> : null}
        {!isNil(result.cold_first_request_ms) ? (
          <small>Cold first request {withUnit(result.cold_first_request_ms, "ms")}</small>
        ) : null}
      </header>
      <dl className="quick-probe-lanes">
        {result.lanes.map((lane) => {
          const word = String(lane.lane);
          return (
            <div key={word} data-lane={word}>
              <dt>{laneLabel(word)}</dt>
              <dd>
                {isNil(lane.measure)
                  ? `Not measured: ${isNil(lane.gap) ? "unknown" : String(lane.gap)}`
                  : measureText(lane.measure)}
              </dd>
            </div>
          );
        })}
      </dl>
    </div>
  );
}

/** The signed catalog's own quick probe, standard choices first and measured variants below. */
export function RecipeQuickProbe({ quickProbe }: { quickProbe: QuickProbe | null | undefined }) {
  if (!quickProbe) return null;
  const entries: {
    key: string;
    heading: string;
    result: ProbeResult;
    kind: "standard" | "variant";
  }[] = [];
  if (quickProbe.standard) {
    entries.push({
      key: "standard",
      heading: "Standard choices",
      result: quickProbe.standard,
      kind: "standard",
    });
  }
  for (const variant of quickProbe.variants ?? []) {
    const choices = choicesLabel(variant.non_default_choices);
    entries.push({
      key: `variant:${choices}`,
      heading: choices ? `Variant: ${choices}` : "Variant",
      result: variant.probe,
      kind: "variant",
    });
  }
  if (entries.length === 0) return null;
  return (
    <section className="library-section quick-probe" aria-label="Measured by Vonk Forge">
      <header>
        <h3>Measured by Vonk Forge</h3>
      </header>
      <p className="quick-probe-note">
        Vonk Forge&apos;s own short speed and behaviour probe on a real DGX Spark, not a benchmark.
        Numbers of different probe suites are never compared.
      </p>
      {entries.map((entry) => (
        <ProbeResultView
          key={entry.key}
          heading={entry.heading}
          result={entry.result}
          kind={entry.kind}
        />
      ))}
    </section>
  );
}
