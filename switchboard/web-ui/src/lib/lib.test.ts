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

  test("M3c account events read as sentences, never raw kinds", () => {
    expect(
      describeEvent(event({ kind: "run.account_chosen", data: { account: "claude-a", refused: [] } })),
    ).toBe("account claude-a chosen");
    expect(
      describeEvent(
        event({
          kind: "run.account_chosen",
          data: {
            account: "claude-b",
            refused: [{ alias: "claude-a", reason: "cooling" }, "junk"],
            over_limit: [{ alias: "codex-a", reason: "weekly 97%" }],
          },
        }),
      ),
    ).toBe("account claude-b chosen (skipped claude-a: cooling; codex-a: weekly 97%)");
    expect(
      describeEvent(
        event({
          kind: "run.account_switched",
          data: { from: "claude-a", to: "claude-b", session_kept: true },
        }),
      ),
    ).toBe("moved from claude-a to claude-b (session kept)");
    expect(
      describeEvent(
        event({ kind: "run.account_switched", data: { from: "a", to: "b", session_kept: false } }),
      ),
    ).toBe("moved from a to b (fresh session with a handoff)");
    expect(
      describeEvent(event({ kind: "run.account_switch_refused", data: { reason: "b: disabled" } })),
    ).toBe("retry on another account refused: b: disabled");
    expect(
      describeEvent(event({ kind: "run.session_not_copied", data: { reason: "no transcript" } })),
    ).toBe("session not copied: no transcript");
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

// M4 Task 19: the admission refusal ({reason, fix, message}) and the stale
// plan answer ({stale, message, latest_plan_output_id}) are objects; they
// must never read as "Request failed".
test("refusal objects read as their message, else reason and fix", () => {
  expect(
    new ApiError(422, { reason: "no github slug", fix: "add github: to repos.yaml", message: "no github slug (fix: add github: to repos.yaml)" }).message,
  ).toBe("no github slug (fix: add github: to repos.yaml)");
  expect(new ApiError(422, { reason: "no github slug", fix: "add github: to repos.yaml" }).message).toBe(
    "no github slug. Fix: add github: to repos.yaml",
  );
  expect(new ApiError(422, { reason: "no github slug" }).message).toBe("no github slug");
  expect(
    new ApiError(409, { stale: true, message: "this plan was replaced", latest_plan_output_id: "so_3" }).message,
  ).toBe("this plan was replaced");
  expect(new ApiError(422, { message: 7 }).message).toBe("Request failed (HTTP 422)");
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
