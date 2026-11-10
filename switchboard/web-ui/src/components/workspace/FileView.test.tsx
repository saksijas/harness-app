/*
 * workspace Task 9: the file view, the target of a file:line link (spec
 * 2026-10-28-workspace-ui §4, §5), and the links into it from a diff.
 *
 * Ways it can fail, written before the component:
 * 1. line numbers off by the window's start, or the asked line not marked
 *    or not brought into view;
 * 2. the file's text rendered as markup;
 * 3. a refused file (symlink, hard link, binary) or a missing one shown as
 *    an empty file instead of saying why;
 * 4. a window not saying it is one (lines a–b of n);
 * 5. a diff line that is in the new file not linking to its file view, or a
 *    removed line linking to a line that no longer exists.
 */
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { json, mockApi, renderPage } from "../../test/utils";
import { FileDiff } from "./FileDiff";
import { FileView } from "./FileView";

afterEach(() => vi.unstubAllGlobals());

const WINDOW = {
  path: "src/a.py",
  text: ["def f():", "    return '<b>x</b>'", "f()"].join("\n"),
  start_line: 250,
  line: 251,
  total_lines: 900,
};

function open(body: object = WINDOW, status = 200) {
  const scrolled = vi.fn();
  Element.prototype.scrollIntoView = scrolled;
  const calls = mockApi({ "GET /api/worktrees/file": () => json(body, status) });
  renderPage(<FileView taskId="t_1" path="src/a.py" line={251} />);
  return { calls, scrolled };
}

describe("FileView", () => {
  it("1, 4. numbered from the window's start, the asked line marked and in view", async () => {
    const { calls, scrolled } = open();
    const code = await screen.findByLabelText("src/a.py");
    const rows = code.querySelectorAll("[data-line]");
    expect([...rows].map((r) => r.getAttribute("data-line"))).toEqual(["250", "251", "252"]);
    const current = code.querySelector("[aria-current='true']");
    expect(current).toHaveAttribute("data-line", "251");
    expect(scrolled).toHaveBeenCalledWith({ block: "center" });
    expect(screen.getByText("Lines 250–252 of 900")).toBeInTheDocument();
    const asked = new URL(calls[0]!.path, "http://localhost").searchParams;
    expect([asked.get("task_id"), asked.get("path"), asked.get("line")]).toEqual(["t_1", "src/a.py", "251"]);
  });
  it("2. text stays text", async () => {
    open();
    const code = await screen.findByLabelText("src/a.py");
    expect(code.querySelector("b")).toBeNull();
    expect(code).toHaveTextContent("return '<b>x</b>'");
  });
  it("3. a refused file says why", async () => {
    open({ detail: "a symlink or not a plain path: not shown" }, 409);
    expect(await screen.findByText("a symlink or not a plain path: not shown")).toBeInTheDocument();
    expect(screen.queryByLabelText("src/a.py")).toBeNull();
  });
});

describe("links from a diff (5)", () => {
  it("a new or kept line links to its file view; a removed one does not", async () => {
    mockApi({
      "GET /api/worktrees/diff": () =>
        json({ path: "src/a.py", diff: "@@ -1,2 +1,2 @@\n keep\n-old\n+new", binary: false, bytes: 30, truncated: false }),
    });
    renderPage(<FileDiff taskId="t_1" path="src/a.py" />);
    const diff = await screen.findByLabelText("Diff of src/a.py");
    const added = diff.querySelector("[data-op='+']") as HTMLElement;
    expect(within(added).getByRole("link", { name: "Line 2 of src/a.py" })).toHaveAttribute(
      "href",
      "/workspace/w/t_1?file=src%2Fa.py&line=2",
    );
    const kept = diff.querySelector("[data-op=' ']") as HTMLElement;
    expect(within(kept).getByRole("link")).toHaveAttribute("href", "/workspace/w/t_1?file=src%2Fa.py&line=1");
    const removed = diff.querySelector("[data-op='-']") as HTMLElement;
    expect(within(removed).queryByRole("link")).toBeNull();
    await userEvent.click(within(added).getByRole("link"));
    expect(screen.getByTestId("location")).toHaveTextContent("/workspace/w/t_1");
  });
});
