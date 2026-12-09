import { act, renderHook } from "@testing-library/react";
import type { ArtifactJob, ArtifactJobList, LibraryApi } from "../../api/types";
import { useJobHistory } from "./artifact-job-history";

afterEach(() => vi.useRealTimers());

const running = { id: "job-1", state: "running" } as ArtifactJob;
const cancelling = {
  id: "job-1",
  state: "observing",
  cancel_requested_at: "2026-12-09T12:00:00Z",
} as ArtifactJob;

test("a poll reply already out never overwrites a newer local write", async () => {
  vi.useFakeTimers();
  const replies: Array<(list: ArtifactJobList) => void> = [];
  const api = {
    artifactJobsForRun: (_run: string, signal?: AbortSignal) =>
      new Promise<ArtifactJobList>((resolve, reject) => {
        replies.push(resolve);
        signal?.addEventListener("abort", () => reject(signal.reason));
      }),
  } as unknown as LibraryApi;
  const run = { run_id: "run-1" };
  const jobInterface = {};
  const { result } = renderHook(() => useJobHistory(api, run, jobInterface));
  await act(async () => replies[0]?.({ jobs: [running] } as ArtifactJobList));
  await act(() => vi.advanceTimersByTimeAsync(2000));
  expect(replies).toHaveLength(2);
  // The cancel receipt lands while the poll's read is still out; the older reply comes after.
  act(() => result.current.setJobs([cancelling]));
  await act(async () => replies[1]?.({ jobs: [running] } as ArtifactJobList));
  expect(result.current.jobs).toEqual([cancelling]);
});
