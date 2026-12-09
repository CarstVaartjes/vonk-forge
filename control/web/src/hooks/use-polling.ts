import { useEffect } from "react";

/** A read still out after this long no longer holds back the next tick: a hung request never stops the poll. */
export const STALE_READ_MS = 60_000;

/**
 * Reads now (unless `immediate` is false) and then every `intervalMs` while `enabled`. A tick while the
 * previous read is still out is skipped, for up to `STALE_READ_MS`; leaving, or a new `read`, interval or
 * `enabled`, aborts the read in flight and starts over. The read owns its outcome: it shows a failure, and
 * the next tick reads again.
 */
export function usePolling(
  read: (signal: AbortSignal) => Promise<unknown>,
  intervalMs: number,
  { enabled = true, immediate = true }: { enabled?: boolean; immediate?: boolean } = {},
): void {
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    let readSince: number | undefined;
    const tick = () => {
      const now = Date.now();
      if (readSince !== undefined && now - readSince < STALE_READ_MS) return;
      readSince = now;
      const done = () => {
        if (readSince === now) readSince = undefined;
      };
      read(controller.signal).then(done, done);
    };
    if (immediate) tick();
    const timer = setInterval(tick, intervalMs);
    return () => {
      controller.abort();
      clearInterval(timer);
    };
  }, [read, intervalMs, enabled, immediate]);
}
