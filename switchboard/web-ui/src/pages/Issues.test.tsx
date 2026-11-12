/*
 * Pair Task 22: the Issues page.
 *
 * Ways it can fail, written before the page:
 * 1. a tab shows the wrong rows, or the tab is not in the URL (a reload or a
 *    shared link opens All);
 * 2. an issue title is rendered as HTML (an image, bold) instead of text;
 * 3. Start work is enabled on a row that has a task (a second delivery), or
 *    the linked row has no way to the task;
 * 4. Start work sends anything but the row's ref, or does not say it asked;
 * 5. a failing source hides the other's rows, or its problem is not shown.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { components } from "../api/schema";
import { json, mockApi, mockMatchMedia, renderPage } from "../test/utils";
import { Issues } from "./Issues";

type Row = components["schemas"]["IssueRowOut"];

const row = (over: Partial<Row>): Row => ({
  ref: "github:o/app#12",
  source: "github",
  kind: "issue",
  repo: "app",
  title: "Fix the login",
  url: "https://github.com/o/app/issues/12",
  assignees: [],
  mine: false,
  status: "Open",
  updated_at: "2026-10-19T09:00:00+00:00",
  task_id: null,
  ...over,
});

const ROWS: Row[] = [
  row({ assignees: ["me"], mine: true }),
  row({ ref: "github:o/app#13", kind: "pr", title: "Add the export", status: "Open PR", url: "https://github.com/o/app/pull/13" }),
  row({ ref: "linear:ENG-1", source: "linear", title: "Plan the migration", status: "Todo", url: "https://linear.app/acme/issue/ENG-1", assignees: ["Mustafa"], mine: true }),
  row({ ref: "github:o/app#15", title: "Tidy the README", status: "Working", task_id: "t_linked" }),
];

type Snap = { as_of: string | null; refreshing: boolean; refresh_error?: string | null };

function api(
  over: { rows?: Row[]; problems?: string[]; orchestrator?: boolean; snap?: () => Snap; rowsNow?: () => Row[] } = {},
) {
  return mockApi({
    "GET /api/issues": (_b, url) => {
      const rows = over.rowsNow?.() ?? over.rows ?? ROWS;
      const tab = url.searchParams.get("tab") ?? "all";
      const shown = rows.filter((r) =>
        tab === "me" ? r.mine : tab === "prs" ? r.kind === "pr" : tab === "issues" ? r.kind === "issue" : true,
      );
      return json({
        rows: shown,
        fetched_at: "2026-10-19T09:00:00+00:00",
        problems: over.problems ?? [],
        ...(over.snap?.() ?? {}),
      });
    },
    "GET /api/conversation": () => json({ messages: [], next_before: null, orchestrator_on: over.orchestrator ?? true }),
    "POST /api/issues/start": () => json({ status: "queued" }, 202),
    "POST /api/issues/refresh": () => json({ rows: [], fetched_at: "", problems: [], as_of: null, refreshing: true }, 202),
  });
}

afterEach(() => {
  toast.dismiss();
  vi.unstubAllGlobals();
});

describe("Issues (Pair Task 22)", () => {
  it("filters by tab and keeps the tab in the URL", async () => {
    mockMatchMedia(false);
    const calls = api();
    renderPage(<Issues />, { path: "/issues", route: "/issues" });
    expect(await screen.findByRole("heading", { level: 1, name: "Issues" })).toBeInTheDocument();
    const tabs = screen.getByRole("tablist");
    expect(within(tabs).getAllByRole("tab").map((t) => t.textContent)).toEqual(["All", "Me", "PRs", "Issues"]);
    expect(within(tabs).getByRole("tab", { name: "All" })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findAllByRole("listitem")).toHaveLength(4);

    await userEvent.click(within(tabs).getByRole("tab", { name: "Me" }));
    await waitFor(() => expect(screen.getAllByRole("listitem")).toHaveLength(2));
    expect(screen.getByTestId("search")).toHaveTextContent("?tab=me");
    expect(calls.some((c) => c.path === "/api/issues?tab=me")).toBe(true);

    await userEvent.click(within(tabs).getByRole("tab", { name: "PRs" }));
    await waitFor(() => expect(screen.getAllByRole("listitem")).toHaveLength(1));
    expect(screen.getByText("Add the export")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Start work/ })).toBeNull(); // a PR is not started here
  });

  it("opens on the tab in the URL", async () => {
    mockMatchMedia(false);
    api();
    renderPage(<Issues />, { path: "/issues?tab=prs", route: "/issues" });
    expect(await screen.findByText("Add the export")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "PRs" })).toHaveAttribute("aria-selected", "true");
  });

  it("renders titles as text", async () => {
    mockMatchMedia(false);
    api({ rows: [row({ title: "<img src=x onerror=alert(1)> **Fix**" })] });
    const { container } = renderPage(<Issues />, { path: "/issues", route: "/issues" });
    expect(await screen.findByText("<img src=x onerror=alert(1)> **Fix**")).toBeInTheDocument();
    expect(container.querySelector("img, strong, script")).toBeNull();
  });

  it("disables Start work on a row with a task and links the task", async () => {
    mockMatchMedia(false);
    const calls = api();
    renderPage(<Issues />, { path: "/issues", route: "/issues" });
    const linked = (await screen.findByText("Tidy the README")).closest("li")!;
    expect(within(linked).getByRole("button", { name: /Start work/ })).toBeDisabled();
    expect(within(linked).getByText("Already has a task")).toBeInTheDocument();
    expect(within(linked).getByRole("link", { name: "Open task" })).toHaveAttribute("href", "/tasks/t_linked");
    expect(within(linked).getByText("Working")).toBeInTheDocument();
    await userEvent.click(within(linked).getByRole("button", { name: /Start work/ }));
    expect(calls.filter((c) => c.method === "POST")).toEqual([]);
  });

  it("Start work sends the ref and says it asked", async () => {
    mockMatchMedia(false);
    const calls = api();
    const said = vi.spyOn(toast, "success");
    renderPage(<Issues />, { path: "/issues", route: "/issues" });
    const free = (await screen.findByText("Fix the login")).closest("li")!;
    await userEvent.click(within(free).getByRole("button", { name: /Start work/ }));
    await waitFor(() => expect(calls.find((c) => c.method === "POST")?.body).toEqual({ ref: "github:o/app#12" }));
    await waitFor(() => expect(said).toHaveBeenCalledWith("Asked the orchestrator to start github:o/app#12"));
    // once asked, not again until the list shows the task
    expect(within(free).getByRole("button", { name: /Asked/ })).toBeDisabled();
  });

  it("Start work is off, with the reason, while the orchestrator is off", async () => {
    mockMatchMedia(false);
    api({ orchestrator: false });
    renderPage(<Issues />, { path: "/issues", route: "/issues" });
    const free = (await screen.findByText("Fix the login")).closest("li")!;
    expect(within(free).getByRole("button", { name: /Start work/ })).toBeDisabled();
    expect(within(free).getByText("The orchestrator is off")).toBeInTheDocument();
  });

  it("shows each failing source once and keeps the other's rows", async () => {
    mockMatchMedia(false);
    api({ rows: [ROWS[0]!], problems: ["Linear: rate limited until 11:00 UTC"] });
    renderPage(<Issues />, { path: "/issues", route: "/issues" });
    expect(await screen.findByText("Linear: rate limited until 11:00 UTC")).toBeInTheDocument();
    expect(screen.getByText("Fix the login")).toBeInTheDocument();
  });

  it("is a table on a desktop", async () => {
    mockMatchMedia(true);
    api();
    renderPage(<Issues />, { path: "/issues", route: "/issues" });
    const table = await screen.findByRole("table");
    expect(within(table).getAllByRole("columnheader").length).toBeGreaterThanOrEqual(5);
    expect(within(table).getAllByRole("row")).toHaveLength(5); // header + 4
    expect(screen.queryAllByRole("listitem")).toHaveLength(0);
  });

  it("says so when there is nothing", async () => {
    mockMatchMedia(false);
    api({ rows: [] });
    renderPage(<Issues />, { path: "/issues", route: "/issues" });
    expect(await screen.findByText("Nothing here.")).toBeInTheDocument();
  });

  // 083 S2: the list is a server snapshot. Ways it can fail, written first:
  // 1. an empty snapshot shown as "Nothing here." instead of refreshing;
  // 2. the page never asks again, so it stays on "Refreshing…";
  // 3. no age or no Refresh once filled; Refresh not reaching the server.
  it("says Refreshing… while the snapshot is empty, then shows the rows", async () => {
    mockMatchMedia(false);
    let filled = false;
    api({
      rowsNow: () => (filled ? ROWS : []),
      snap: () => (filled ? { as_of: new Date().toISOString(), refreshing: false } : { as_of: null, refreshing: true }),
    });
    renderPage(<Issues />, { path: "/issues", route: "/issues" });
    expect(await screen.findByText("Refreshing…")).toBeInTheDocument();
    expect(screen.queryByText("Nothing here.")).toBeNull();
    filled = true;
    expect(await screen.findByText("Fix the login", undefined, { timeout: 5_000 })).toBeInTheDocument();
    expect(screen.getByText("As of just now")).toBeInTheDocument();
  });

  it("says how old the list is, and Refresh asks the server", async () => {
    mockMatchMedia(false);
    const at = new Date(Date.now() - 3 * 60_000).toISOString();
    const calls = api({ snap: () => ({ as_of: at, refreshing: false }) });
    renderPage(<Issues />, { path: "/issues", route: "/issues" });
    expect(await screen.findByText("As of 3 min ago")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === "/api/issues/refresh")).toBe(true));
  });

  // fix round 1: a failed refresh says why, and offers Retry; never
  // "Refreshing…" or "Nothing here." for a snapshot that failed to fill
  it("a failed first fill says why and Retry asks again", async () => {
    mockMatchMedia(false);
    const calls = api({
      rows: [],
      snap: () => ({ as_of: null, refreshing: false, refresh_error: "timed out after 90 s" }),
    });
    renderPage(<Issues />, { path: "/issues", route: "/issues" });
    expect(await screen.findByText(/Couldn't refresh: timed out after 90 s\./)).toBeInTheDocument();
    expect(screen.queryByText("Refreshing…")).toBeNull();
    expect(screen.queryByText("Nothing here.")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === "/api/issues/refresh")).toBe(true));
  });
});
