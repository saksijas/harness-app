/*
 * workspace Task 8: the worktree panel (spec 2026-10-28-workspace-ui §4, §5):
 * tabs Changes · Commits · PR, a file's diff, the PR's checks.
 *
 * Ways it can fail, written before the component:
 * 1. a changed file missing, its counts wrong, or an untracked or binary
 *    file not marked;
 * 2. a diff asked for another path than the one picked (the path not
 *    encoded), or shown without line numbers; a binary or cut diff not
 *    saying so; Back not returning to the list;
 * 3. a diff that cannot wrap, or wraps by default (code is read as written);
 * 4. commits out of order, or a commit's subject rendered as markup;
 * 5. a PR's checks missing, a failing one not marked, a non-https URL made a
 *    link, or a task with no PR showing an empty PR;
 * 6. a git error hidden; the main checkout offering Changes it does not have.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { TreeWorktree } from "../../api/types";
import { json, mockApi, renderPage, type Call } from "../../test/utils";
import { WorktreePanel } from "./WorktreePanel";

afterEach(() => vi.unstubAllGlobals());

const WT: TreeWorktree = {
  key: "t_1",
  kind: "task",
  path: "/w/app/t_1",
  branch: "sb/t_1",
  task_id: "t_1",
  task_title: "Build it",
  dirty: true,
  ahead: 2,
  behind: 1,
  sessions: [],
  earlier: [],
};
const MAIN: TreeWorktree = { ...WT, key: "main:app", kind: "main", branch: "main", task_id: null, task_title: null, ahead: null, behind: null };

const DETAIL = {
  branch: "sb/t_1",
  base: "abc123def456",
  ahead: 2,
  behind: 1,
  files: [
    { path: "src/a b.py", added: 3, deleted: 1, untracked: false },
    { path: "img.png", added: null, deleted: null, untracked: false },
    { path: "new.txt", added: null, deleted: null, untracked: true },
  ],
  total: 3,
  commits: [
    { sha: "1111111111aa", subject: "change **a**", author: "Ada", at: "2026-10-29T10:00:00+00:00" },
    { sha: "2222222222bb", subject: "add a", author: "Ada", at: "2026-10-29T09:00:00+00:00" },
  ],
  pr: {
    number: 7,
    url: "https://example.com/octo/app/pull/7",
    state: "OPEN",
    source: "watch",
    checks: [
      { name: "test", state: "pass", url: null },
      { name: "lint", state: "fail", url: null },
    ],
  },
  error: null,
};
const DIFF = "--- a/src/a b.py\n+++ b/src/a b.py\n@@ -1,2 +1,3 @@\n keep\n-old\n+new\n+more";

function open(worktree = WT, detail: object = DETAIL, diff: object = { path: "src/a b.py", diff: DIFF, binary: false, bytes: 60, truncated: false }) {
  const calls = mockApi({
    "GET /api/worktrees/detail": () => json(detail),
    "GET /api/worktrees/diff": () => json(diff),
  });
  renderPage(<WorktreePanel worktree={worktree} />, { path: "/workspace/w/t_1", route: "/workspace/w/:key" });
  return calls;
}
const diffCalls = (calls: Call[]) => calls.filter((c) => c.path.startsWith("/api/worktrees/diff"));

describe("Changes", () => {
  it("1. lists every changed file with its counts and marks", async () => {
    open();
    const list = await screen.findByRole("list", { name: "Changed files" });
    const rows = within(list).getAllByRole("button");
    expect(rows.map((r) => r.textContent)).toEqual([
      expect.stringContaining("src/a b.py"),
      expect.stringContaining("img.png"),
      expect.stringContaining("new.txt"),
    ]);
    expect(rows[0]).toHaveTextContent("+3");
    expect(rows[0]).toHaveTextContent("−1");
    expect(rows[1]).toHaveTextContent("binary");
    expect(rows[2]).toHaveTextContent("new");
    expect(screen.getByRole("tab", { name: /Changes/ })).toHaveTextContent("3");
  });
  it("2, 3. a file's diff: its own path, numbered, no wrap until asked, and Back", async () => {
    const calls = open();
    await userEvent.click(await screen.findByRole("button", { name: /src\/a b\.py/ }));
    const diff = await screen.findByLabelText("Diff of src/a b.py");
    const asked = new URL(diffCalls(calls)[0]!.path, "http://localhost").searchParams;
    expect([asked.get("task_id"), asked.get("path")]).toEqual(["t_1", "src/a b.py"]);
    const added = diff.querySelectorAll("[data-op='+']");
    expect([...added].map((l) => l.textContent?.trimEnd())).toEqual(["2+new", "3+more"]);
    expect(diff).toHaveAttribute("data-wrap", "false");
    await userEvent.click(screen.getByRole("button", { name: "Wrap lines" }));
    expect(diff).toHaveAttribute("data-wrap", "true");
    await userEvent.click(screen.getByRole("button", { name: "All changes" }));
    expect(await screen.findByRole("list", { name: "Changed files" })).toBeInTheDocument();
  });
  it("2. a binary file and a cut diff say so", async () => {
    open(WT, DETAIL, { path: "img.png", diff: "", binary: true, bytes: 900, truncated: false });
    await userEvent.click(await screen.findByRole("button", { name: /img\.png/ }));
    expect(await screen.findByText("A binary file: there is no text diff.")).toBeInTheDocument();
  });
  it("2. a cut diff says how big it was", async () => {
    open(WT, DETAIL, { path: "src/a b.py", diff: DIFF, binary: false, bytes: 2_100_000, truncated: true });
    await userEvent.click(await screen.findByRole("button", { name: /src\/a b\.py/ }));
    expect(await screen.findByText("The diff is 2.1 MB; the first 1 MB is shown.")).toBeInTheDocument();
  });
  it("6. a git error shows", async () => {
    open(WT, { ...DETAIL, files: [], total: 0, commits: [], error: "git diff timed out after 10s" });
    expect(await screen.findByText("git diff timed out after 10s")).toBeInTheDocument();
  });
});

describe("Commits", () => {
  it("4. newest first, subjects as text", async () => {
    open();
    await userEvent.click(await screen.findByRole("tab", { name: /Commits/ }));
    const list = screen.getByRole("list", { name: "Commits" });
    const items = within(list).getAllByRole("listitem");
    expect(items[0]).toHaveTextContent("change **a**");
    expect(items[0]).toHaveTextContent("1111111");
    expect(items[1]).toHaveTextContent("add a");
    expect(list.querySelector("strong")).toBeNull();
  });
});

describe("PR", () => {
  it("5. the PR and its checks, failing marked", async () => {
    open();
    await userEvent.click(await screen.findByRole("tab", { name: "PR" }));
    expect(screen.getByRole("link", { name: /#7/ })).toHaveAttribute("href", "https://example.com/octo/app/pull/7");
    const checks = screen.getByRole("list", { name: "Checks" });
    expect(within(checks).getAllByRole("listitem").map((i) => i.textContent)).toEqual([
      expect.stringContaining("Passed"),
      expect.stringContaining("Failed"),
    ]);
    expect(screen.getByText("1 failing")).toBeInTheDocument();
  });
  it("5. a URL that is not https is not a link; no PR says so", async () => {
    open(WT, { ...DETAIL, pr: { ...DETAIL.pr, url: "javascript:alert(1)" } });
    await userEvent.click(await screen.findByRole("tab", { name: "PR" }));
    expect(screen.queryByRole("link", { name: /#7/ })).toBeNull();
    vi.unstubAllGlobals();
  });
  it("5. a task with no PR", async () => {
    open(WT, { ...DETAIL, pr: null });
    await userEvent.click(await screen.findByRole("tab", { name: "PR" }));
    expect(screen.getByText("No PR yet.")).toBeInTheDocument();
  });
});

describe("the main checkout (6)", () => {
  it("reads by repo, with commits and no Changes tab", async () => {
    const calls = open(MAIN, { ...DETAIL, branch: "main", ahead: null, behind: null, files: [], total: 0, pr: null });
    await screen.findByRole("list", { name: "Commits" });
    await waitFor(() => expect(calls.some((c) => c.path === "/api/worktrees/detail?repo=app")).toBe(true));
    expect(screen.queryByRole("tab", { name: /Changes/ })).toBeNull();
  });
});
