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
  return `Request failed (HTTP ${status})`;
}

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
