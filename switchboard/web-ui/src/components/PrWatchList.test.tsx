import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { json, mockApi, renderPage } from "../test/utils";
import { PrWatchList, watchSummary } from "./PrWatchList";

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
  open_comments: 2,
  last_error: null,
  judge_error: null,
  next_poll_at: "2026-10-05T09:05:00+00:00",
};

test("the summary uses the CLI's words", () => {
  expect(watchSummary(watch)).toBe("watching · checks passed · 2 open comments");
  expect(watchSummary({ ...watch, open_comments: 1, state: "parked", last_error: "failed" })).toBe(
    "parked · checks passed · 1 open comment · last error: failed",
  );
});

test("lists a watch; Stop posts and the list reloads", async () => {
  let rows = [watch];
  const calls = mockApi({
    "GET /api/pr-watches": () => json(rows),
    "POST /api/pr-watches/pw_1/stop": () => {
      rows = [];
      return json({ ...watch, state: "stopped", stop_reason: "operator" });
    },
  });
  renderPage(<PrWatchList />);
  expect(await screen.findByRole("link", { name: "octo/app#7" })).toHaveAttribute(
    "href",
    watch.url,
  );
  expect(screen.getByText("watching · checks passed · 2 open comments")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Stop watching octo/app#7" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  await waitFor(() => expect(screen.queryByRole("link", { name: "octo/app#7" })).toBeNull());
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
