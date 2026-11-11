// 077 Task 11: Agents → PR reviews.
//
// Ways it can fail, written first:
// 1. the status pill or the account chips are missing, or blocking is hidden;
// 2. a disabled reviewer shows an empty list instead of saying it is not set up;
// 3. the state filter does not ask the API for that state;
// 4. (077 F2/F14) the Slack and reviewer state is hidden, or a reviewer that is
//    off hides the CLI dry runs the tables hold.
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { PrReviews } from "./PrReviews";
import { json, renderApp } from "../test/utils";

const running = { running: true, connected: true, last_event_at: "2026-11-11T10:00:00+00:00" };
const off = { running: false, connected: false, last_event_at: null };
const on = (items: unknown[]) => ({ enabled: true, configured: true, service: running, items });

const item = {
  id: "prr-1",
  repo: "octo/app",
  pr_number: 7,
  requester_name: "Ana",
  state: "posted",
  status: "request-changes",
  findings: 3,
  blocking: 1,
  profile_id: "p1",
  accounts: ["claude-a", "claude-b"],
  review_url: "https://github.com/octo/app/pull/7#r1",
  detail: null,
  created_at: "2026-11-11T10:00:00+00:00",
};

describe("PrReviews", () => {
  it("renders status pill and account chips", async () => {
    renderApp(<PrReviews />, {
      route: "/pr-reviews",
      routes: { "GET /api/pr-reviews": () => json(on([item])) },
    });
    const list = await screen.findByRole("list", { name: "PR reviews" });
    const row = within(list).getByRole("listitem");
    expect(within(row).getByText("octo/app#7")).toBeInTheDocument();
    expect(within(row).getByText("posted")).toHaveAttribute("data-state", "posted");
    expect(within(row).getByText("request-changes")).toBeInTheDocument();
    expect(within(row).getByText("· 1 blocking")).toBeInTheDocument();
    const accounts = within(row).getByLabelText("Accounts");
    expect(within(accounts).getByText("claude-a")).toBeInTheDocument();
    expect(within(accounts).getByText("claude-b")).toBeInTheDocument();
    expect(within(row).getByRole("link", { name: "review" })).toHaveAttribute("href", item.review_url);
  });

  it('shows "not set up" when disabled', async () => {
    renderApp(<PrReviews />, {
      route: "/pr-reviews",
      routes: { "GET /api/pr-reviews": () => json({ enabled: false, configured: false, service: off, items: [] }) },
    });
    expect(await screen.findByText("PR review from Slack is not set up")).toBeInTheDocument();
    expect(screen.getByText(/PR review from Slack"\)/)).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "State" })).toBeNull();
  });

  it("asks for the picked state", async () => {
    const { calls } = renderApp(<PrReviews />, {
      route: "/pr-reviews",
      routes: { "GET /api/pr-reviews": () => json(on([])) },
    });
    await userEvent.click(await screen.findByRole("button", { name: "failed" }));
    expect(await screen.findByText("No PR reviews yet")).toBeInTheDocument();
    expect(calls.some((c) => c.path === "/api/pr-reviews?state=failed")).toBe(true);
  });

  it("shows Slack connected and the reviewer running", async () => {
    renderApp(<PrReviews />, {
      route: "/pr-reviews",
      routes: { "GET /api/pr-reviews": () => json(on([item])) },
    });
    const state = await screen.findByLabelText("Reviewer state");
    expect(within(state).getByText(/Slack: connected/)).toBeInTheDocument();
    expect(within(state).getByText(/last event/)).toBeInTheDocument();
    expect(within(state).getByText("Reviewer: running")).toBeInTheDocument();
  });

  it("lists CLI dry runs while the reviewer is off", async () => {
    const dry = { ...item, id: "prr-2", state: "dry_run", review_url: null };
    renderApp(<PrReviews />, {
      route: "/pr-reviews",
      routes: {
        "GET /api/pr-reviews": () => json({ enabled: false, configured: true, service: off, items: [dry] }),
      },
    });
    const state = await screen.findByLabelText("Reviewer state");
    expect(within(state).getByText(/Slack: disconnected/)).toBeInTheDocument();
    expect(within(state).getByText("Reviewer: off")).toBeInTheDocument();
    const list = screen.getByRole("list", { name: "PR reviews" });
    expect(within(list).getByText("dry run")).toBeInTheDocument();
    expect(screen.queryByText("PR review from Slack is not set up")).toBeNull();
  });
});
