import { fireEvent, screen, waitFor } from "@testing-library/react";
import { expect, test, vi } from "vitest";
import { json, mockApi, renderPage } from "../test/utils";
import { PrWatchList } from "./PrWatchList";

const watch = {
  id: "pw_1",
  url: "https://github.com/octo/app/pull/7",
  slug: "octo/app",
  number: 7,
  task_id: null,
  state: "watching",
  stop_reason: null,
  pr_state: "OPEN",
  checks: "passed",
  checks_passed: 3,
  checks_failing: 0,
  checks_total: 3,
  open_comments: 2,
  last_error: null,
  judge_error: null,
  next_poll_at: "2026-10-05T09:05:00+00:00",
};

// P2e Task 4: each watch is a PrRow (state word, checks in counts, comments).
test("a row reads in words, not the CLI's line", async () => {
  mockApi({ "GET /api/pr-watches": () => json([watch, { ...watch, id: "pw_2", number: 9, state: "parked", open_comments: 1, last_error: "failed" }]) });
  renderPage(<PrWatchList />);
  const [seven, nine] = await screen.findAllByTestId("pr-row");
  expect(seven).toHaveTextContent("Open");
  expect(seven).toHaveTextContent("3 of 3 passed");
  expect(seven).toHaveTextContent("2 open comments");
  expect(nine).toHaveTextContent("Watching paused");
  expect(nine).toHaveTextContent("1 open comment");
  expect(nine).toHaveTextContent("Last error: failed");
});

test("lists a watch; Stop posts after the Undo window and the list reloads", async () => {
  let rows = [watch];
  const calls = mockApi({
    "GET /api/pr-watches": () => json(rows),
    "POST /api/pr-watches/pw_1/stop": () => {
      rows = [];
      return json({ ...watch, state: "stopped", stop_reason: "operator" });
    },
  });
  renderPage(<PrWatchList />);
  expect(await screen.findByRole("link", { name: "Open octo/app#7 on GitHub" })).toHaveAttribute(
    "href",
    watch.url,
  );
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  fireEvent.click(screen.getByRole("button", { name: "Stop watching octo/app#7" }));
  expect(calls.some((c) => c.method === "POST")).toBe(false);
  await vi.advanceTimersByTimeAsync(5100);
  vi.useRealTimers();
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  await waitFor(() => expect(screen.queryByRole("link", { name: "Open octo/app#7 on GitHub" })).toBeNull());
});

test("a parked watch offers Re-watch; no watches render nothing", async () => {
  mockApi({ "GET /api/pr-watches": () => json([{ ...watch, state: "parked", last_error: "failed" }]) });
  const { unmount } = renderPage(<PrWatchList />);
  expect(await screen.findByRole("button", { name: "Re-watch octo/app#7" })).toBeInTheDocument();
  unmount();
  mockApi({ "GET /api/pr-watches": () => json([]) });
  const { container } = renderPage(<PrWatchList />);
  await waitFor(() => expect(container.querySelector(".pr-watches")).toBeNull());
});

// 071: Merge sends the head the row shows; the press's line says where it is.
test("Merge posts the shown head, then the row shows the press", async () => {
  const head = "a".repeat(40);
  let row: Record<string, unknown> = { ...watch, task_id: "t_1", head_sha: head, merge_allowed: true, merge: null };
  const calls = mockApi({
    "GET /api/pr-watches": () => json([row]),
    "POST /api/pr-watches/pw_1/merge": () => {
      row = { ...row, merge_allowed: false, merge: { id: "mr_1", state: "waiting", blocked: false, reason: "checks", detail: "Waiting for the required checks.", cancellable: true } };
      return json(row, 201);
    },
  });
  renderPage(<PrWatchList />);
  fireEvent.click(await screen.findByRole("button", { name: "Merge octo/app#7" }));
  await waitFor(() => expect(calls.find((c) => c.method === "POST")?.body).toEqual({ head_sha: head }));
  expect(await screen.findByTestId("pr-merge")).toHaveTextContent("Merging… Waiting for the required checks.");
  expect(screen.queryByRole("button", { name: "Merge octo/app#7" })).toBeNull();
  expect(screen.getByRole("button", { name: "Cancel the merge of octo/app#7" })).toBeInTheDocument();
});

test("a press waiting past ten minutes reads Merge blocked; a stopped one says why", async () => {
  const merge = { id: "mr_1", state: "waiting", blocked: true, reason: "behind", detail: "x", cancellable: true };
  mockApi({
    "GET /api/pr-watches": () =>
      json([
        { ...watch, merge },
        { ...watch, id: "pw_2", number: 9, merge: { ...merge, state: "stopped", blocked: false, reason: "refused", detail: "GitHub refused the merge (HTTP 405).", cancellable: false } },
      ]),
  });
  renderPage(<PrWatchList />);
  const [seven, nine] = await screen.findAllByTestId("pr-merge");
  expect(seven).toHaveTextContent("⚠ Merge blocked · behind");
  expect(nine).toHaveTextContent("Merge stopped: GitHub refused the merge (HTTP 405).");
});
