import { renderHook } from "@testing-library/react";
import { STALE_READ_MS, usePolling } from "./use-polling";

afterEach(() => vi.useRealTimers());

test("reads at once and on each interval, skips a tick while a read is out, and aborts on leaving", async () => {
  vi.useFakeTimers();
  let finish = () => {};
  const signals: AbortSignal[] = [];
  const read = vi.fn(
    (signal: AbortSignal) =>
      new Promise<void>((resolve) => {
        signals.push(signal);
        finish = resolve;
      }),
  );
  const { unmount } = renderHook(() => usePolling(read, 1000));
  expect(read).toHaveBeenCalledTimes(1);
  await vi.advanceTimersByTimeAsync(1000);
  expect(read).toHaveBeenCalledTimes(1);
  finish();
  await vi.advanceTimersByTimeAsync(1000);
  expect(read).toHaveBeenCalledTimes(2);
  unmount();
  expect(signals.at(-1)?.aborted).toBe(true);
  await vi.advanceTimersByTimeAsync(5000);
  expect(read).toHaveBeenCalledTimes(2);
});

test("waits for the first interval when not immediate and stays idle while disabled", async () => {
  vi.useFakeTimers();
  const read = vi.fn(async () => {});
  const { rerender } = renderHook(
    ({ enabled }) => usePolling(read, 1000, { enabled, immediate: false }),
    {
      initialProps: { enabled: false },
    },
  );
  await vi.advanceTimersByTimeAsync(3000);
  expect(read).not.toHaveBeenCalled();
  rerender({ enabled: true });
  expect(read).not.toHaveBeenCalled();
  await vi.advanceTimersByTimeAsync(1000);
  expect(read).toHaveBeenCalledTimes(1);
});

test("a read that never settles stops holding back the poll", async () => {
  vi.useFakeTimers();
  const read = vi.fn(() => new Promise<void>(() => {}));
  renderHook(() => usePolling(read, 1000));
  await vi.advanceTimersByTimeAsync(STALE_READ_MS - 1000);
  expect(read).toHaveBeenCalledTimes(1);
  await vi.advanceTimersByTimeAsync(1000);
  expect(read).toHaveBeenCalledTimes(2);
});
