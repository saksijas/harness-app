// 075d: a slow call that runs as a job. With the daemon's `slow_calls_as_jobs`
// on, the converted endpoints answer 202 {job_id}; `settleJob` waits for the
// job and returns what the inline call would have answered, or throws the
// ApiError it would have thrown. The wait is the live stream's `job.finished`
// event (LiveEvents hands every event to `notifyJobEvent`), and a poll of
// GET /api/jobs/{id} every 2 s as the fallback: a reconnect, a missed event.
import { ApiError, api, unwrap } from "./client";
import type { ApiEvent } from "./types";

export type JobAccepted = { job_id: string };

type Waiter = (event: ApiEvent) => void;
const waiters = new Set<Waiter>();

/** The live stream saw an event: wake the jobs waiting for it. */
export function notifyJobEvent(event: ApiEvent): void {
  if (event.subject_type !== "job" || event.kind !== "job.finished") return;
  for (const waiter of [...waiters]) waiter(event);
}

export function isJobAccepted(data: unknown): data is JobAccepted {
  return !!data && typeof data === "object" && typeof (data as { job_id?: unknown }).job_id === "string";
}

type Finished = { status: string; result?: unknown; error?: string | null };

function outcome<T>(job: Finished): { done: true; value: T } | { done: true; error: Error } | { done: false } {
  if (job.status === "done") return { done: true, value: job.result as T };
  if (job.status !== "failed") return { done: false };
  // A call that failed with an HTTP error keeps it as result {status, detail}.
  const r = job.result as { status?: unknown; detail?: unknown } | null | undefined;
  if (r && typeof r.status === "number") return { done: true, error: new ApiError(r.status, r.detail) };
  return { done: true, error: new Error(job.error || "The job failed.") };
}

/** Wait for a job; resolves with its result, rejects as the inline call would. */
export function waitForJob<T>(jobId: string, pollMs = 2000): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    let over = false;
    let timer: ReturnType<typeof setInterval> | undefined;
    const end = () => {
      over = true;
      waiters.delete(onEvent);
      clearInterval(timer);
    };
    const settle = (job: Finished) => {
      if (over) return;
      const got = outcome<T>(job);
      if (!got.done) return;
      end();
      if ("error" in got) reject(got.error);
      else resolve(got.value);
    };
    const poll = () => {
      unwrap(api.GET("/api/jobs/{job_id}", { params: { path: { job_id: jobId } } })).then(settle, (error: unknown) => {
        // gone for good: stop waiting; any other error is a bad moment, try again
        if (error instanceof ApiError && error.status === 404 && !over) {
          end();
          reject(error);
        }
      });
    };
    const onEvent: Waiter = (event) => {
      if (event.subject_id === jobId) poll(); // the row holds the result
    };
    waiters.add(onEvent);
    timer = setInterval(poll, pollMs);
    poll();
  });
}

/** The answer of a converted endpoint: the job's result when it answered 202,
 * else the answer itself (the flag is off). */
export async function settleJob<T>(data: T | JobAccepted): Promise<T> {
  return isJobAccepted(data) ? waitForJob<T>(data.job_id) : data;
}
