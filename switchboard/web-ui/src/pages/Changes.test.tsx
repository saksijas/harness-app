/*
 * 086 T3: the Changes page (spec §3, R17-R24).
 *
 * Ways it can fail, written before the page:
 * 1. the header's counts are not Core's (files, files outside the plan);
 * 2. a flagged file has no "Outside the plan" badge, or an unflagged one has;
 * 3. with no approved plan the page flags everything or says nothing;
 * 4. a diff is fetched before its file is opened (a big list floods the API);
 * 5. the Unified / Split toggle is shown on a phone, or breaks when storage
 *    throws (a private window), or is not remembered;
 * 6. the task page's link does not carry the counts.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Route, Routes } from "react-router";
import { json, mockApi, mockMatchMedia, renderPage } from "../test/utils";
import { Changes, DIFF_MODE_KEY } from "./Changes";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  try {
    window.localStorage.clear();
  } catch {
    // ignore
  }
});

const file = (path: string, outside: boolean | null, over: object = {}) => ({
  path,
  added: 2,
  deleted: 1,
  untracked: false,
  outside_plan: outside,
  ...over,
});

const detail = (over: object = {}) => ({
  branch: "sb/t_1",
  base: "abc123",
  ahead: 1,
  behind: 0,
  files: [file("docs/plans/login.md", false), file("src/a.py", false), file("src/b.py", true)],
  total: 3,
  commits: [],
  pr: null,
  error: null,
  plan: { version: 1, path: "docs/plans/login.md" },
  ...over,
});

const DIFF = "@@ -1,2 +1,2 @@\n a\n-old line\n+new line\n";

function open(body: object, { desktop = false } = {}) {
  mockMatchMedia(desktop);
  const asked: string[] = []; // the diff paths asked for, in order
  mockApi({
    "GET /api/worktrees/detail": () => json(body),
    "GET /api/worktrees/diff": (_b, url) => {
      asked.push(url.searchParams.get("path") ?? "");
      return json({ path: url.searchParams.get("path"), diff: DIFF, binary: false, bytes: DIFF.length, truncated: false });
    },
  });
  renderPage(
    <Routes>
      <Route path="/tasks/:taskId/changes" element={<Changes />} />
    </Routes>,
    { path: "/tasks/t_1/changes", route: "/*" },
  );
  return asked;
}

describe("Changes (086 T3)", () => {
  it("shows Core's counts and badges only the flagged file (1, 2)", async () => {
    open(detail());
    expect(await screen.findByRole("heading", { level: 1, name: "Changes" })).toBeInTheDocument();
    expect(await screen.findByTestId("changes-summary")).toHaveTextContent("3 files · 1 file outside the plan");
    const rows = screen.getAllByRole("button", { expanded: false });
    const flagged = rows.filter((r) => within(r).queryByText("Outside the plan"));
    expect(flagged.map((r) => within(r).getByText(/\.(py|md)$/).textContent)).toEqual(["src/b.py"]);
    expect(screen.getByText(/Compared with plan v1/)).toBeInTheDocument();
  });

  it("says there is no approved plan and flags nothing (3)", async () => {
    open(detail({ plan: null, files: [file("src/b.py", null)], total: 1 }));
    expect(await screen.findByText("No approved plan to compare with")).toBeInTheDocument();
    expect(screen.getByTestId("changes-summary")).toHaveTextContent(/^1 file$/);
    expect(screen.queryByText("Outside the plan")).not.toBeInTheDocument();
  });

  it("fetches a diff only when its file is opened, unified on a phone (4, 5)", async () => {
    const asked = open(detail());
    const row = await screen.findByRole("button", { name: /src\/b\.py/ });
    expect(asked).toEqual([]);
    expect(screen.queryByRole("group", { name: "Diff layout" })).not.toBeInTheDocument();
    await userEvent.click(row);
    expect(row).toHaveAttribute("aria-expanded", "true");
    expect(row).toHaveAttribute("aria-controls", "chg-body-2"); // the row index, not the path
    const region = await screen.findByRole("region", { name: "Diff of src/b.py" });
    expect(region).toHaveAttribute("data-mode", "unified");
    expect(within(region).getByText("+ new line")).toBeInTheDocument();
    expect(asked).toEqual(["src/b.py"]);
  });

  it("splits by default on a desktop and remembers Unified (5)", async () => {
    open(detail(), { desktop: true });
    await userEvent.click(await screen.findByRole("button", { name: /src\/a\.py/ }));
    const region = await screen.findByRole("region", { name: "Diff of src/a.py" });
    expect(region).toHaveAttribute("data-mode", "split");
    const unified = screen.getByRole("button", { name: "Unified" });
    await userEvent.click(unified);
    expect(unified).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("region", { name: "Diff of src/a.py" })).toHaveAttribute("data-mode", "unified");
    expect(window.localStorage.getItem(DIFF_MODE_KEY)).toBe("unified");
  });

  it("works when storage throws (5)", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    open(detail(), { desktop: true });
    await userEvent.click(await screen.findByRole("button", { name: /src\/a\.py/ }));
    expect(await screen.findByRole("region", { name: "Diff of src/a.py" })).toHaveAttribute("data-mode", "split");
    await userEvent.click(screen.getByRole("button", { name: "Unified" }));
    await waitFor(() =>
      expect(screen.getByRole("region", { name: "Diff of src/a.py" })).toHaveAttribute("data-mode", "unified"),
    );
  });
});

describe("the task page's link (6)", () => {
  it("carries the counts, and drops the plan part with no plan", async () => {
    const { changesLinkText } = await import("../api/changes");
    expect(changesLinkText(detail() as never)).toBe("Changes · 3 files · 1 outside the plan");
    expect(changesLinkText(detail({ plan: null, total: 1 }) as never)).toBe("Changes · 1 file");
  });

  it("says the count is of the first files when Core cut the list (1)", async () => {
    const { changesLinkText } = await import("../api/changes");
    expect(changesLinkText(detail({ total: 250 }) as never)).toBe("Changes · 250 files · 1 outside the plan in the first 3");
    open(detail({ total: 250 }));
    expect(await screen.findByTestId("changes-summary")).toHaveTextContent(
      "250 files · 1 file outside the plan in the first 3",
    );
    expect(screen.getByText("Showing the first 3 of 250 files.")).toBeInTheDocument();
  });
});
