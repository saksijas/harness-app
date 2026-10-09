/*
 * M5 Task 11 failure modes for the pages that carry the executor:
 * 1. The stack review header has no chip for a LangGraph review, or shows one
 *    for a review from a server that sends no `executor` (older server).
 * 2. A Python review reads anything but "Python".
 * 3. Settings has no executor section, or an older server's 404 on
 *    /api/executor turns the Settings page into an error.
 */
import { screen } from "@testing-library/react";
import { expect, test } from "vitest";
import { executor, executorStatus } from "../test/m5Fixtures";
import { stackReview, stackSnapshot } from "../test/stackFixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { Advanced } from "./settings/Advanced";
import { General } from "./settings/General";
import { StackReviewPage } from "./StackReviewPage";

const openStack = (snapshot: ReturnType<typeof stackSnapshot>) => {
  mockApi({ "GET /api/stack-reviews/sr_1": () => json(stackReview({ snapshot })) });
  return renderPage(<StackReviewPage />, {
    path: "/stack-reviews/sr_1",
    route: "/stack-reviews/:reviewId",
  });
};

test("a LangGraph stack review has the chip in its header", async () => {
  const { container } = openStack(
    stackSnapshot({ executor: executor({ node: "review", waiting_on: null }) }),
  );
  const chip = await screen.findByText("LangGraph · deliver/1 · at review");
  expect(container.querySelector(".stack-head")).toContainElement(chip);
});

test("a Python stack review reads Python", async () => {
  openStack(stackSnapshot({ executor: executor({ name: "python", version: null }) }));
  expect(await screen.findByText("Python")).toBeInTheDocument();
});

test("an older server sends no executor on the snapshot: no chip", async () => {
  const { container } = openStack(stackSnapshot({ executor: undefined }));
  await screen.findByRole("heading", { name: "Stack review" });
  expect(container.querySelector(".executor-chip")).toBeNull();
});

test("Settings has the executor section", async () => {
  mockApi({
    "GET /api/me": () => json({ email: "me@example.com" }),
    "GET /api/repos": () => json([]),
    "GET /api/accounts": () => json({ max_concurrent_runs: 1, active_runs: 0, accounts: [] }),
    "GET /api/executor": () => json(executorStatus()),
  });
  renderPage(<Advanced />);
  expect(await screen.findByRole("region", { name: /workflow executor/i })).toBeInTheDocument();
});

test("Settings on an older server (no /api/executor) has no executor section and no error", async () => {
  mockApi({
    "GET /api/me": () => json({ email: "me@example.com" }),
    "GET /api/repos": () => json([]),
    "GET /api/accounts": () => json({ max_concurrent_runs: 1, active_runs: 0, accounts: [] }),
  });
  renderPage(
    <>
      <General />
      <Advanced />
    </>,
  );
  await screen.findByText("You're signed in as me@example.com via Tailscale.");
  await new Promise((r) => setTimeout(r, 30));
  expect(screen.queryByRole("region", { name: /workflow executor/i })).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});
