/*
 * 083 T7: Issues in the Jo look.
 * Failure modes:
 * 1. a status is a bare coloured chip (no icon): it must be a Badge, icon plus word;
 * 2. the list cannot be read and the page shows a bare notice: it must be an EmptyState with Retry;
 * 3. Retry drops the chosen tab (the user's input) or never asks again;
 * 4. the empty list shows an error, or the error shows "Nothing here.".
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { json, mockApi, mockMatchMedia, renderPage } from "../test/utils";
import { Issues } from "./Issues";

const ROW = {
  ref: "github:o/app#12", source: "github", kind: "issue", repo: "app", title: "Fix the login",
  url: "https://github.com/o/app/issues/12", assignees: [], mine: false, status: "Needs you",
  updated_at: "2026-10-19T09:00:00+00:00", task_id: null,
};

describe("Issues (083 T7)", () => {
  it("shows a status as a Badge with an icon and the word", async () => {
    mockMatchMedia(false);
    mockApi({
      "GET /api/issues": () => json({ rows: [ROW], fetched_at: "", problems: [] }),
      "GET /api/conversation": () => json({ messages: [], next_before: null, orchestrator_on: true }),
    });
    renderPage(<Issues />, { path: "/issues", route: "/issues" });
    const badge = (await screen.findByText("Needs you")).closest(".ui-badge") as HTMLElement;
    expect(badge).not.toBeNull();
    expect(badge.querySelector("svg")).not.toBeNull();
    expect(badge).toHaveAttribute("data-tone", "attention");
  });

  it("an unreadable list is an EmptyState with Retry, and Retry keeps the tab", async () => {
    mockMatchMedia(false);
    let calls = 0;
    const seen: string[] = [];
    mockApi({
      "GET /api/issues": (_b, url) => {
        calls += 1;
        seen.push(url.searchParams.get("tab") ?? "all");
        return calls <= 1 ? json({ detail: "boom" }, 500) : json({ rows: [], fetched_at: "", problems: [] });
      },
      "GET /api/conversation": () => json({ messages: [], next_before: null, orchestrator_on: true }),
    });
    renderPage(<Issues />, { path: "/issues?tab=prs", route: "/issues" });
    const title = await screen.findByText("Couldn't load issues.", {}, { timeout: 4000 });
    const empty = title.closest(".empty-state") as HTMLElement;
    expect(screen.queryByText("Nothing here.")).toBeNull();
    await userEvent.click(within(empty).getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("Nothing here.")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "PRs" })).toHaveAttribute("aria-selected", "true");
    await waitFor(() => expect(seen.every((t) => t === "prs")).toBe(true));
  });
});
