/*
 * config proposals: a switchboard.yaml change the orchestrator proposed, on
 * the dashboard. Ways it can fail, written first:
 * 1. a card shown when nothing waits;
 * 2. the reason or the diff rendered as HTML;
 * 3. Apply offered on a diff the operator has not seen (a long diff folded,
 *    or cut by a capped scroll box), or a compact Apply;
 * 4. the security line missing on a sensitive key, or shown on a plain one;
 * 5. Apply and Dismiss posting to the wrong route or the wrong proposal;
 * 6. the "takes effect on the next restart" answer lost when the card goes.
 */
import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import { json, mockApi, renderPage } from "../test/utils";
import { ConfigProposalCards, REVIEW_LINES } from "./ConfigProposalCards";

const HOSTILE = "<img src=x onerror=alert(1)>";
const NOTE = "Saved. Takes effect on the next daemon restart.";

function proposal(id: string, over: Record<string, unknown> = {}) {
  const diff = [
    "--- switchboard.yaml",
    "+++ switchboard.yaml (proposed)",
    "@@ -1,2 +1,2 @@",
    "-max_concurrent_runs: 4  # keep it low",
    "+max_concurrent_runs: 3  # keep it low",
  ].join("\n");
  return {
    id,
    keys: ["max_concurrent_runs"],
    changes: { max_concurrent_runs: 3 },
    reason: `the operator asked ${HOSTILE}`,
    diff,
    diff_lines: 5,
    sensitive: ["max_concurrent_runs"],
    security_line: "This changes a security setting",
    status: "pending",
    proposed_by: "orchestrator",
    created_at: "2026-10-20T10:00:00+00:00",
    decided_at: null,
    decided_by: null,
    via: null,
    backup_path: null,
    ...over,
  };
}

function huge(id: string) {
  const lines = ["--- switchboard.yaml", "+++ switchboard.yaml (proposed)", "@@ -1,1 +1,200 @@"];
  for (let n = 0; n < 200; n++) lines.push(`+  - tool-${n}-${"x".repeat(150)}`);
  return proposal(id, {
    keys: ["sandbox.excluded_commands"],
    sensitive: ["sandbox.excluded_commands"],
    diff: lines.join("\n"),
    diff_lines: lines.length,
  });
}

afterEach(cleanup);

test("nothing waiting: no card", async () => {
  const calls = mockApi({
    "GET /api/config-proposals": () => json({ pending: [], restart_note: NOTE }),
  });
  renderPage(<ConfigProposalCards />);
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(screen.queryByRole("region", { name: /settings changes/i })).toBeNull();
});

test("a short diff: reason and diff as text, the security line, Apply posts and the note stays", async () => {
  const calls = mockApi({
    "GET /api/config-proposals": () => json({ pending: [proposal("cp_1")], restart_note: NOTE }),
    "POST /api/config-proposals/cp_1/apply": () => json({ proposal: proposal("cp_1", { status: "applied" }), note: NOTE }),
  });
  renderPage(<ConfigProposalCards />);
  const region = await screen.findByRole("region", { name: /settings changes/i });
  expect(region.querySelector("img")).toBeNull();
  expect(region).toHaveTextContent(HOSTILE);
  expect(within(region).getByRole("note")).toHaveTextContent("This changes a security setting: max_concurrent_runs.");
  const diff = within(region).getByTestId("config-diff");
  expect(diff.textContent).toContain("+max_concurrent_runs: 3  # keep it low");
  expect(diff.textContent).toContain("-max_concurrent_runs: 4  # keep it low");
  const labels = within(region).getAllByRole("button").map((b) => b.textContent);
  expect(labels).toEqual(["Dismiss", "Apply"]);
  fireEvent.click(within(region).getByRole("button", { name: "Apply" }));
  await waitFor(() =>
    expect(calls).toContainEqual({ method: "POST", path: "/api/config-proposals/cp_1/apply", body: undefined }),
  );
  expect(await screen.findByRole("status")).toHaveTextContent(NOTE);
});

test("no security line on a plain key", async () => {
  mockApi({
    "GET /api/config-proposals": () =>
      json({
        pending: [proposal("cp_2", { keys: ["stall_minutes"], sensitive: [], security_line: null })],
        restart_note: NOTE,
      }),
  });
  renderPage(<ConfigProposalCards />);
  const region = await screen.findByRole("region", { name: /settings changes/i });
  expect(within(region).queryByRole("note")).toBeNull();
  expect(region).not.toHaveTextContent(/security setting/);
});

test("a huge diff: no Apply until the whole diff is open, then every line is in the card", async () => {
  const p = huge("cp_3");
  expect(p.diff_lines).toBeGreaterThan(REVIEW_LINES);
  const calls = mockApi({
    "GET /api/config-proposals": () => json({ pending: [p], restart_note: NOTE }),
    "POST /api/config-proposals/cp_3/dismiss": () => json({ ...p, status: "dismissed" }),
  });
  renderPage(<ConfigProposalCards />);
  const region = await screen.findByRole("region", { name: /settings changes/i });
  expect(within(region).queryByRole("button", { name: "Apply" })).toBeNull();
  expect(within(region).queryByTestId("config-diff")).toBeNull();
  fireEvent.click(within(region).getByRole("button", { name: /review the whole diff \(203 lines\)/i }));
  const diff = within(region).getByTestId("config-diff");
  // every line, not a capped excerpt
  expect(diff.querySelectorAll("span")).toHaveLength(p.diff_lines);
  expect(diff.textContent).toContain(`+  - tool-199-${"x".repeat(150)}`);
  expect(within(region).getByRole("button", { name: "Apply" })).toBeTruthy();
  fireEvent.click(within(region).getByRole("button", { name: "Dismiss" }));
  await waitFor(() =>
    expect(calls).toContainEqual({ method: "POST", path: "/api/config-proposals/cp_3/dismiss", body: undefined }),
  );
  expect(calls.some((c) => c.path.endsWith("/apply"))).toBe(false);
});
