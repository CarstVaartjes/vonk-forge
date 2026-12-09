import { useEffect } from "react";

/**
 * Reads now (unless `immediate` is false) and then every `intervalMs` while `enabled`. A tick while the
 * previous read is still out is skipped; leaving, or a new `read`, interval or `enabled`, aborts the read
 * in flight and starts over. The read must end: the Controller reads it calls carry a deadline
 * (`READ_DEADLINE_MS` in `api/client.ts`), so a hung request fails through the read's own error path and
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
    let reading = false;
    const tick = () => {
      if (reading) return;
      reading = true;
      const done = () => {
        reading = false;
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
