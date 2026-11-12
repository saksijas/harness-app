// 081: the CI table: hidden while the watcher is off, every status an icon
// plus a word, the saved log's last lines, Poll now and Re-watch.
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { expect, test } from "vitest";
import { json, mockApi, renderPage } from "../test/utils";
import { CiTable, approvalBadge, approvalWhy, checkStatus } from "./CiTable";

const row = (over: Record<string, unknown> = {}) => ({
  name: "ci/circleci: test",
  base: "test",
  bucket: "fail",
  kind: "job",
  link: "https://circleci.com/gh/octo/app/101",
  ignored: false,
  hold: false,
  approved: false,
  flips: 0,
  gone: false,
  log: null,
  ...over,
});

const view = {
  enabled: true,
  watching: true,
  note: null,
  state: "ci_watching",
  head_sha: "c".repeat(40),
  polled_at: "2026-11-12T10:00:00+00:00",
  rows: [
    row({
      flips: 2,
      log: { saved: true, step: "Run tests", note: null, bytes: 2400, tests: ["tests/test_q.py::test_409"], tail: ["FAILED tests/test_q.py::test_409 - boom"] },
    }),
    row({ name: "ci/circleci: down", base: "down", log: { saved: false, step: null, note: "CircleCI did not answer (HTTP 500)", bytes: null, tests: [], tail: [] } }),
    row({ name: "ci/circleci: P/Approve Preview", base: "Approve Preview", bucket: "pending", kind: "hold", hold: true, approved: true, link: "javascript:alert(1)" }),
    row({ name: "preview", bucket: "pending", ignored: true, link: null }),
  ],
  approvals: [{ name: "Approve Preview", workflow_id: null, ok: true, status: "approved", error: null, at: "2026-11-12T10:00:00+00:00" }],
};

test("off: nothing is shown", async () => {
  const calls = mockApi({ "GET /api/pr-watches/pw_1/ci": () => json({ ...view, enabled: false, rows: [] }) });
  renderPage(<CiTable watchId="pw_1" />);
  await waitFor(() => expect(calls.length).toBe(1));
  expect(screen.queryByRole("table", { name: "Checks" })).toBeNull();
});

test("rows read in words, with the log tail, the note and only https links", async () => {
  mockApi({ "GET /api/pr-watches/pw_1/ci": () => json(view) });
  renderPage(<CiTable watchId="pw_1" />);
  const table = await screen.findByRole("table", { name: "Checks" });
  expect(screen.getByText("Watching CI")).toBeInTheDocument();
  const [, red, down, hold, ignored] = within(table).getAllByRole("row");
  expect(red).toHaveTextContent("Failed");
  expect(red).toHaveTextContent("Flaky");
  expect(red).toHaveTextContent("Failing: tests/test_q.py::test_409");
  expect(red).toHaveTextContent("FAILED tests/test_q.py::test_409 - boom");
  expect(within(red!).getByRole("link", { name: "Full log" })).toHaveAttribute(
    "href",
    "/api/pr-watches/pw_1/ci/log?name=ci%2Fcircleci%3A%20test",
  );
  expect(down).toHaveTextContent("CircleCI did not answer (HTTP 500)");
  expect(hold).toHaveTextContent("Approved");
  expect(within(hold!).queryByRole("link")).toBeNull(); // not https: never a link
  expect(ignored).toHaveTextContent("Running · ignored");
  expect(screen.getByRole("link", { name: "Open ci/circleci: test in CI" })).toHaveAttribute(
    "href",
    "https://circleci.com/gh/octo/app/101",
  );
});

test("Poll now checks the watch; Re-watch posts the CI re-watch", async () => {
  const calls = mockApi({
    "GET /api/pr-watches/pw_1/ci": () => json(view),
    "POST /api/pr-watches/pw_1/check": () => json({}),
    "POST /api/pr-watches/pw_1/ci/rewatch": () => json({ ...view, state: "ci_green" }),
  });
  renderPage(<CiTable watchId="pw_1" />);
  fireEvent.click(await screen.findByRole("button", { name: "Poll now" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === "/api/pr-watches/pw_1/check")).toBe(true));
  fireEvent.click(screen.getByRole("button", { name: "Re-watch" }));
  await waitFor(() => expect(calls.some((c) => c.path === "/api/pr-watches/pw_1/ci/rewatch")).toBe(true));
});

test("checkStatus never leaves a state without a word", () => {
  for (const bucket of ["pass", "fail", "cancel", "pending", "skipping", "odd"]) {
    expect(checkStatus(row({ bucket }) as never).word.length).toBeGreaterThan(0);
  }
  expect(checkStatus(row({ gone: true }) as never).word).toBe("No longer reported");
  expect(checkStatus(row({ bucket: "pending", hold: true }) as never).word).toBe("On hold");
});

test("not watching (merged, paused, stopped): no badge, no Poll now or Re-watch", async () => {
  mockApi({ "GET /api/pr-watches/pw_1/ci": () => json({ ...view, watching: false, note: "The CI step took longer than a minute; the next pass tries again" }) });
  renderPage(<CiTable watchId="pw_1" />);
  await screen.findByRole("table", { name: "Checks" });
  expect(screen.queryByText("Watching CI")).toBeNull();
  expect(screen.queryByRole("button", { name: "Poll now" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Re-watch" })).toBeNull();
  expect(screen.getByText(/took longer than a minute/)).toBeInTheDocument();
});

test("approval phrases follow the error kind; a lost reply reads Likely approved", () => {
  const a = (status: string, error: string | null = null) => ({ name: "Approve", workflow_id: "w", ok: false, status, error, at: "" });
  expect(approvalWhy(a("failed", "auth"))).toBe("CircleCI refused the token; fix it, then Re-watch");
  expect(approvalWhy(a("error", "down"))).toBe("CircleCI did not answer; trying again");
  expect(approvalWhy(a("error", "github"))).toBe("GitHub could not be read; trying again");
  expect(approvalWhy(a("failed", "timeout"))).toBe("CircleCI timed out; gave up after three tries");
  expect(approvalBadge(a("likely_approved")).word).toBe("Likely approved");
  expect(approvalBadge(a("not_on_hold")).word).toBe("Not approved");
});
