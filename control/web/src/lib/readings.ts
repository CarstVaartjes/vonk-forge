import type { HistoryPoint } from "../hooks/use-telemetry-history";
import type { liveSample } from "./fleet";

/** One owner of the GPU temperature lines: everything that words or draws them imports these. */
export const GPU_TEMP_WARN_C = 85;
export const GPU_TEMP_SERIOUS_C = 90;

export type Sample = NonNullable<ReturnType<typeof liveSample>>;
export const num = (value: unknown) =>
  typeof value === "number" && Number.isFinite(value) ? value : null;
/** One reading: its title and unit, how to read it from the live sample (null is not reported) and from a history point. */
export const GPU_READINGS = [
  {
    title: "GPU",
    unit: "%",
    fixedRange: true,
    now: (s: Sample) => num(s.gpu_utilization_percent),
    past: (p: HistoryPoint) => p.utilization,
  },
  {
    title: "GPU temperature",
    unit: "°C",
    now: (s: Sample) => num(s.gpu_temperature_c),
    past: (p: HistoryPoint) => p.temperature,
  },
  {
    title: "GPU power",
    unit: "W",
    digits: 1,
    now: (s: Sample) => num(s.gpu_power_watts == null ? null : Number(s.gpu_power_watts)),
    past: (p: HistoryPoint) => p.power,
  },
  {
    title: "GPU clock",
    unit: "MHz",
    now: (s: Sample) => num(s.gpu_clock?.graphics_mhz),
    past: (p: HistoryPoint) => p.clockMhz,
  },
] as const;

/**
 * The board sensors the agent reads without privilege: title and unit, how to read each from the live
 * sample (null is not reported) and from a history point. Fabric traffic and disk I/O are counters the
 * Controller has to turn into rates, so they are not here.
 */
export const SENSOR_READINGS = [
  {
    title: "Hottest board sensor",
    unit: "°C",
    now: (s: Sample) => num(s.board_temperature_max_c),
    past: (p: HistoryPoint) => p.boardC,
  },
  {
    title: "NVMe",
    unit: "°C",
    now: (s: Sample) => num(s.nvme_temperature_c),
    past: (p: HistoryPoint) => p.nvmeC,
  },
  {
    title: "Network card",
    unit: "°C",
    now: (s: Sample) => num(s.nic_temperature_c),
    past: (p: HistoryPoint) => p.nicC,
  },
  {
    title: "Fastest fan",
    unit: "RPM",
    now: (s: Sample) => num(s.fan_rpm_max),
    past: (p: HistoryPoint) => p.fanRpm,
  },
] as const;

// NVML nvmlClocksEventReason* bits (nvml.h), in bit order. `throttling` is false for the reasons that
// are the clock working as designed (idle, an applications-clocks setting, a software power cap, sync boost, a display setting).
const REASONS = [
  { bit: 0x1n, word: "GPU idle", throttling: false },
  { bit: 0x2n, word: "application clocks setting", throttling: false },
  { bit: 0x4n, word: "software power cap", throttling: false },
  { bit: 0x8n, word: "hardware slowdown", throttling: true },
  { bit: 0x10n, word: "sync boost", throttling: false },
  { bit: 0x20n, word: "software thermal slowdown", throttling: true },
  { bit: 0x40n, word: "hardware thermal slowdown", throttling: true },
  { bit: 0x80n, word: "hardware power brake slowdown", throttling: true },
  { bit: 0x100n, word: "display clock setting", throttling: false },
] as const;
const KNOWN = REASONS.reduce((all, reason) => all | reason.bit, 0n);

/**
 * The driver's clock event (throttle) bitmask in words: zero says none active, known bits in bit order, and any bit
 * outside the table adds "state unknown". `mood` says whether anything is actually throttling the clock.
 */
export function throttleReasons(reasons: number): {
  words: string;
  mood: "clear" | "throttled" | "unrecognised";
} {
  const mask = BigInt(reasons);
  const present = REASONS.filter((reason) => mask & reason.bit);
  const extra = (mask & ~KNOWN) !== 0n;
  const words = [...present.map((reason) => reason.word), ...(extra ? ["state unknown"] : [])];
  return {
    words: words.length ? words.join(", ") : "none active",
    mood: present.some((reason) => reason.throttling)
      ? "throttled"
      : extra
        ? "unrecognised"
        : "clear",
  };
}
