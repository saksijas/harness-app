import { describe, expect, test } from "vitest";
import { ApiError, api, unwrap } from "../api/client";
import { event } from "../test/fixtures";
import { json, mockApi } from "../test/utils";
import { ago, describeEvent } from "./format";
import { isTyping, step } from "./hotkeys";

describe("describeEvent", () => {
  test("names what the agent does in one line", () => {
    expect(describeEvent(event())).toBe("Reading the code");
    expect(
      describeEvent(event({ kind: "run.tool", data: { tool: "Bash", summary: "npm test" } })),
    ).toBe("Bash: npm test");
    expect(describeEvent(event({ kind: "run.status", data: { status: "waiting" } }))).toBe(
      "status → waiting",
    );
    expect(describeEvent(event({ kind: "run.tool", data: { tool: 42 } }))).toBe("");
  });
});

test("ago is relative and never negative", () => {
  const now = new Date("2026-10-01T12:10:00Z");
  expect(ago("2026-10-01T12:09:30+00:00", now)).toBe("30s ago");
  expect(ago("2026-10-01T12:00:00+00:00", now)).toBe("10m ago");
  expect(ago("2026-10-01T12:20:00+00:00", now)).toBe("0s ago");
});

test("step keeps the selection in range", () => {
  expect(step(0, -1, 3)).toBe(0);
  expect(step(2, 1, 3)).toBe(2);
  expect(step(1, 1, 3)).toBe(2);
  expect(step(5, 1, 0)).toBe(0);
});

test("typing targets suppress shortcuts", () => {
  expect(isTyping(document.createElement("input"))).toBe(true);
  expect(isTyping(document.createElement("textarea"))).toBe(true);
  expect(isTyping(document.createElement("button"))).toBe(false);
  expect(isTyping(null)).toBe(false);
});

test("API errors read like the server's detail", () => {
  expect(new ApiError(409, { answered_by: "user", answered_via: "telegram", status: "answered" }).message).toBe(
    "Already answered by user via telegram.",
  );
  expect(new ApiError(422, [{ msg: "field required" }, { msg: "too long" }]).message).toBe(
    "field required; too long",
  );
  expect(new ApiError(409, "run is closed").message).toBe("run is closed");
  expect(new ApiError(500, null).message).toBe("Request failed (HTTP 500)");
});

// No sign-in (Tailscale is the only lock): a 401/403 is an error the page
// shows, never a redirect to a login route that does not exist.
test("a 401 surfaces as an ApiError and stays on the page", async () => {
  const before = window.location.href;
  const calls = mockApi({ "GET /api/overview": () => json({ detail: "not authorized" }, 401) });
  const error = await unwrap(api.GET("/api/overview")).catch((e: unknown) => e);
  expect(error).toBeInstanceOf(ApiError);
  expect((error as ApiError).status).toBe(401);
  expect((error as ApiError).message).toBe("not authorized");
  expect(calls.map((c) => c.path)).toEqual(["/api/overview"]);
  expect(window.location.href).toBe(before);
});
