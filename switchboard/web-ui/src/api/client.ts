import createClient from "openapi-fetch";
import type { paths } from "./schema";

/** An API error with the server's `detail`, readable as a message. */
export class ApiError extends Error {
  readonly status: number;
  readonly detail: unknown;

  constructor(status: number, detail: unknown) {
    super(describe(status, detail));
    this.status = status;
    this.detail = detail;
  }
}

function describe(status: number, detail: unknown): string {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    // FastAPI validation errors: [{loc, msg, type}, ...]
    const messages = detail
      .map((d) => (d && typeof d === "object" && "msg" in d ? String(d.msg) : ""))
      .filter(Boolean);
    if (messages.length) return messages.join("; ");
  }
  if (detail && typeof detail === "object" && "answered_by" in detail) {
    const d = detail as { answered_by?: unknown; answered_via?: unknown; status?: unknown };
    if (d.status === "cancelled") return "This question was cancelled.";
    return `Already answered by ${String(d.answered_by)} via ${String(d.answered_via)}.`;
  }
  // M4 Task 19: an admission refusal {reason, fix, message} or a stale plan
  // answer {stale, message, latest_plan_output_id}.
  if (detail && typeof detail === "object") {
    const d = detail as { message?: unknown; reason?: unknown; fix?: unknown };
    if (typeof d.message === "string" && d.message) return d.message;
    if (typeof d.reason === "string" && d.reason) {
      return typeof d.fix === "string" && d.fix ? `${d.reason}. Fix: ${d.fix}` : d.reason;
    }
  }
  // end M4 Task 19
  return `Request failed (HTTP ${status})`;
}

// M4 Task 19
/** An admission refusal's two parts, when the error carries them. */
export function refusalOf(error: unknown): { reason: string; fix: string | null } | null {
  if (!(error instanceof ApiError) || !error.detail || typeof error.detail !== "object") return null;
  const d = error.detail as { reason?: unknown; fix?: unknown };
  if (typeof d.reason !== "string" || !d.reason) return null;
  return { reason: d.reason, fix: typeof d.fix === "string" && d.fix ? d.fix : null };
}
// end M4 Task 19

// There is no sign-in: Tailscale is the only lock. A 401/403 is an ApiError
// the page shows ("not authorized — open through Tailscale"), not a redirect.
export const api = createClient<paths>({
  baseUrl: window.location.origin,
  credentials: "same-origin",
  // Looked up per call, so tests can stub globalThis.fetch.
  fetch: (request: Request) => globalThis.fetch(request),
});

type Result<T> = { data?: T; error?: unknown; response: Response };

/** The response body, or an ApiError carrying the server's detail. */
export async function unwrap<T>(call: Promise<Result<T>>): Promise<T> {
  const { data, error, response } = await call;
  if (!response.ok) {
    const detail =
      error && typeof error === "object" && "detail" in error
        ? (error as { detail: unknown }).detail
        : error;
    throw new ApiError(response.status, detail);
  }
  return data as T;
}

// P2e Task 2 fix round 1
/** A JSON POST that survives the page going away (`keepalive`): for an action
 * the person already chose, sent while the tab is closing or hidden. */
/** The close endpoint; `postKeepalive` has no generated client, so a test pins this against the schema. */
export const closeTaskPath = (taskId: string) => `/api/tasks/${taskId}/close`;

export async function postKeepalive(path: string, body: unknown): Promise<void> {
  const request = new Request(new URL(path, window.location.origin), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    credentials: "same-origin",
    keepalive: true,
  });
  const response = await globalThis.fetch(request);
  if (!response.ok) {
    let detail: unknown = null;
    try {
      detail = ((await response.json()) as { detail?: unknown }).detail;
    } catch {
      /* no body */
    }
    throw new ApiError(response.status, detail);
  }
}
// end P2e Task 2 fix round 1
