// 075d: settleJob / waitForJob.
//
// Ways it can fail, written first:
// 1. a 202 {job_id} answer is returned as if it were the result;
// 2. the live event never wakes the wait, and no poll rescues it (a reconnect);
// 3. a failed job loses the HTTP status and detail the inline call had;
// 4. a flag-off (inline) answer is treated as a job.
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "./client";
import { isJobAccepted, notifyJobEvent, settleJob } from "./jobs";
import type { ApiEvent } from "./types";
import { json, mockApi } from "../test/utils";

afterEach(() => vi.useRealTimers());

const finished = (id: string) =>
  ({ id: 9, at: "t", subject_type: "job", subject_id: id, kind: "job.finished", data: {} }) as unknown as ApiEvent;

const job = (over: Record<string, unknown>) => ({
  id: "job_1", kind: "crew.control", subject: "drain", status: "running",
  result: null, error: null, created_at: "t", updated_at: "t", ...over,
});

describe("settleJob", () => {
  it("returns an inline answer as is", async () => {
    expect(isJobAccepted({ enabled: true })).toBe(false);
    expect(await settleJob({ enabled: true })).toEqual({ enabled: true });
  });

  it("resolves with the job's result when the live event wakes it", async () => {
    let state = job({});
    const calls = mockApi({ "GET /api/jobs/job_1": () => json(state) });
    const settled = settleJob<{ n: number }>({ job_id: "job_1" });
    await vi.waitFor(() => expect(calls.length).toBe(1)); // the first poll: still running
    state = job({ status: "done", result: { n: 7 } });
    notifyJobEvent(finished("job_1"));
    expect(await settled).toEqual({ n: 7 });
    expect(calls.length).toBe(2);
  });

  it("polls when no event comes (after a reconnect)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let state = job({});
    mockApi({ "GET /api/jobs/job_1": () => json(state) });
    const settled = settleJob<string>({ job_id: "job_1" });
    await vi.advanceTimersByTimeAsync(100);
    state = job({ status: "done", result: "ok" });
    await vi.advanceTimersByTimeAsync(2100);
    expect(await settled).toBe("ok");
  });

  it("ignores events of other jobs", async () => {
    const calls = mockApi({ "GET /api/jobs/job_1": () => json(job({})) });
    void settleJob({ job_id: "job_1" }).catch(() => {});
    await vi.waitFor(() => expect(calls.length).toBe(1));
    notifyJobEvent(finished("job_other"));
    await new Promise((r) => setTimeout(r, 30));
    expect(calls.length).toBe(1);
  });

  it("rejects with the ApiError the inline call would have raised", async () => {
    mockApi({
      "GET /api/jobs/job_2": () =>
        json(job({
          id: "job_2", status: "failed", error: "secret found",
          result: { status: 409, detail: { code: "refused", message: "secret found" } },
        })),
    });
    const err = await settleJob({ job_id: "job_2" }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(409);
    expect((err as ApiError).detail).toEqual({ code: "refused", message: "secret found" });
  });

  it("rejects with the job's error text when it has no HTTP status", async () => {
    mockApi({ "GET /api/jobs/job_3": () => json(job({ id: "job_3", status: "failed", error: "interrupted by restart" })) });
    await expect(settleJob({ job_id: "job_3" })).rejects.toThrow("interrupted by restart");
  });
});
