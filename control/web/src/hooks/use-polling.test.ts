import { renderHook } from "@testing-library/react";
import { ApiClient, READ_DEADLINE_MS } from "../api/client";
import { usePolling } from "./use-polling";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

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

test("a hung Controller read fails at its deadline and the next tick reads again", async () => {
  vi.useFakeTimers();
  // The deadline on the fake clock, so the test need not wait it out.
  vi.spyOn(AbortSignal, "timeout").mockImplementation((ms) => {
    const deadline = new AbortController();
    setTimeout(() => deadline.abort(new DOMException("timed out", "TimeoutError")), ms);
    return deadline.signal;
  });
  const fetch = vi
    .fn()
    .mockImplementationOnce(
      (_path: string, init: RequestInit) =>
        new Promise((_resolve, reject) =>
          init.signal?.addEventListener("abort", () => reject(init.signal?.reason)),
        ),
    )
    .mockImplementation(async () => Response.json({ jobs: [] }));
  vi.stubGlobal("fetch", fetch);
  const api = new ApiClient();
  const failures: unknown[] = [];
  const read = (signal: AbortSignal) =>
    api.artifactJobsForRun("run-1", signal).then(
      () => undefined,
      (failure) => void failures.push(failure),
    );
  renderHook(() => usePolling(read, 2000));
  await vi.advanceTimersByTimeAsync(READ_DEADLINE_MS - 1);
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(failures).toEqual([]);
  await vi.advanceTimersByTimeAsync(2001);
  expect(failures).toEqual([expect.objectContaining({ name: "TimeoutError" })]);
  expect(fetch.mock.calls.length).toBeGreaterThan(1);
});
