import "./primitives.css";
import { type ReactNode, type Ref, useState } from "react";
import type { MetricRange, MetricSpec } from "../../api/types";
import { NOT_REPORTED_TEXT, type Vital } from "../../lib/fleet";
import { exactTime, relativeTime } from "../../lib/formatting";

export function BrandMark() {
  return (
    <span className="mark" aria-hidden="true">
      <i />
      <i />
      <i />
    </span>
  );
}

/** Relative time with the exact time on hover. */
export function Time({ value }: { value: string | null | undefined }) {
  if (!value) return <>never</>;
  return (
    <time dateTime={value} title={exactTime(value) ?? undefined}>
      {relativeTime(value, new Date()) ?? value}
    </time>
  );
}

export type StatusTone = "neutral" | "ok" | "warn" | "bad" | "info";

export function StatusPill({
  children,
  tone = "neutral",
}: {
  children: ReactNode;
  tone?: StatusTone;
}) {
  return (
    <span className={`status-pill status-pill-${tone}`}>
      <span className="status-mark" aria-hidden="true" />
      {children}
    </span>
  );
}

/**
 * The one way a figure with no reading is drawn: a muted dash. The words stay for screen readers;
 * `hint` adds a visible helper line under the dash for a headline figure.
 */
export function NoReading({ hint }: { hint?: string | undefined }) {
  return (
    <span className="no-reading">
      <span aria-hidden="true">—</span>
      <span className="sr-only">{NOT_REPORTED_TEXT}</span>
      {hint && <small className="no-reading-hint">{hint}</small>}
    </span>
  );
}

/** A number the Controller marks as estimated: "≈" before it, in the faint ink. Measured values pass through. */
export function Estimate({ basis, children }: { basis: MetricSpec["basis"]; children: ReactNode }) {
  if (basis !== "estimated") return <>{children}</>;
  return (
    <>
      <span className="estimate-mark" title="Estimated">
        ≈
      </span>
      {children}
    </>
  );
}

/** The "est." tag for a headline figure; nothing for a measured one. The line under the figure says why. */
export function EstimateTag({ basis }: { basis: MetricSpec["basis"] }) {
  return basis === "estimated" ? <span className="estimate-tag">est.</span> : null;
}

/** A gauge with its words beside it, so colour is never the only signal. */
export function Meter({ label, vital }: { label: string; vital: Vital }) {
  if (vital.text === null) return <NoReading hint={vital.reason} />;
  if (vital.percent === null) return <>{vital.text}</>;
  return (
    <span className="meter-cell">
      {/* biome-ignore lint/a11y/useSemanticElements: a styled bar; a native meter element cannot take this styling */}
      <span
        className={vital.amber ? "meter meter-high" : "meter"}
        role="meter"
        aria-label={label}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={vital.percent}
        aria-valuetext={vital.text}
      >
        <span style={{ width: `${vital.percent}%` }} />
      </span>
      <span>{vital.text}</span>
    </span>
  );
}

export function CopyButton({ label, value }: { label: string; value: string }) {
  const [state, setState] = useState<"copied" | "error" | "idle">("idle");

  async function copy() {
    try {
      await navigator.clipboard.writeText(value);
      setState("copied");
    } catch {
      setState("error");
    }
  }

  return (
    <span className="copy-control">
      <button type="button" className="secondary-button copy-button" onClick={() => void copy()}>
        Copy {label}
      </button>
      <span className="copy-feedback" role="status">
        {state === "copied" ? "Copied" : state === "error" ? "Copy unavailable" : ""}
      </span>
    </span>
  );
}

/** A shell command to read and copy: the command in a scrolling box, with its Copy button. */
export function CommandBlock({ command }: { command: string }) {
  return (
    <div className="command-block">
      <pre>
        <code>{command}</code>
      </pre>
      <CopyButton label="command" value={command} />
    </div>
  );
}

export const RANGES: readonly MetricRange[] = ["1h", "6h", "24h", "7d", "30d"];

/** One range for every chart on a page; the page owns the state. */
export function RangeSwitch({
  range,
  onChange,
}: {
  range: MetricRange;
  onChange(range: MetricRange): void;
}) {
  return (
    <fieldset className="segmented group-reset" aria-label="Range">
      {RANGES.map((value) => (
        <button
          key={value}
          type="button"
          aria-pressed={range === value}
          onClick={() => onChange(value)}
        >
          {value}
        </button>
      ))}
    </fieldset>
  );
}

/** Every page opens the same way: title, one-line description, primary action top right. */
export function PageHeader({
  title,
  description,
  actions,
  headingRef,
  children,
}: {
  title: string;
  description: string;
  actions?: ReactNode;
  headingRef?: Ref<HTMLHeadingElement>;
  children?: ReactNode;
}) {
  return (
    <header className="page-header">
      <div className="page-header-title">
        <h1 ref={headingRef} tabIndex={-1}>
          {title}
        </h1>
        <p>{description}</p>
        {children}
      </div>
      {actions && <div className="page-header-actions">{actions}</div>}
    </header>
  );
}

type EmptyStateProps = {
  /** Heading when the list is genuinely empty, e.g. "No API keys". */
  title: string;
  /** One sentence saying what this list is. */
  description: string;
  action?: { label: string; onClick(): void } | undefined;
  /** Filters, not the data, caused the empty result. */
  filtered?: boolean;
  onClearFilters?: (() => void) | undefined;
};

/** Empty list: says what it is and offers one primary action; when filters emptied it, offers to clear them instead. */
export function EmptyState({
  title,
  description,
  action,
  filtered = false,
  onClearFilters,
}: EmptyStateProps) {
  const primary = filtered
    ? onClearFilters
      ? { label: "Clear filters", onClick: onClearFilters }
      : undefined
    : action;
  return (
    <section className="fleet-empty empty-state" data-filtered={filtered || undefined}>
      <h2>{filtered ? "No results match these filters" : title}</h2>
      <p>{filtered ? "Nothing matches the search or filters you set." : description}</p>
      {primary && (
        <button type="button" className="button" onClick={primary.onClick}>
          {primary.label}
        </button>
      )}
    </section>
  );
}
