/*
 * workspace Task 4: file:line references in agent text (spec
 * 2026-10-28-workspace-ui §4). Failure modes, written before the code:
 * 1. A real reference is missed: `src/x.py:42`, `src/x.py:42:7`,
 *    `web/App.tsx#L10`, `README.md:3` (no directory), one at the start or
 *    end of a line, or inside parentheses or quotes.
 * 2. Something that is no worktree path becomes a link: an absolute path
 *    (`/etc/passwd:1`), a `..` escape, a home path (`~/x.py:1`), a URL's
 *    path (`https://example.com/a/b.py:3`), a host and port
 *    (`example.com:443`, `localhost:8080`), a time (`12:30`), a version
 *    (`v1.2:3`), a Windows drive (`C:\x.py:1`), or a path with no line.
 * 3. The span is off: it eats a trailing `.`/`,`/`)`, or the column.
 * 4. The link is not the workspace route, or the task or the path is not
 *    URL-encoded (a `&` or `#` in a path breaks the query).
 */
import { expect, test } from "vitest";
import { fileHref, findFileRefs } from "./fileLinks";

const refs = (text: string) =>
  findFileRefs(text).map((r) => ({
    text: text.slice(r.start, r.end),
    path: r.path,
    line: r.line,
    col: r.col,
  }));

test("finds path:line, path:line:col and path#Lline", () => {
  expect(
    refs("See src/x.py:42, then (web/App.tsx#L10) and src/a.ts:3:7. Also README.md:3"),
  ).toEqual([
    { text: "src/x.py:42", path: "src/x.py", line: 42, col: null },
    { text: "web/App.tsx#L10", path: "web/App.tsx", line: 10, col: null },
    { text: "src/a.ts:3:7", path: "src/a.ts", line: 3, col: 7 },
    { text: "README.md:3", path: "README.md", line: 3, col: null },
  ]);
});

test("a reference at the start, in quotes and with dashes and dots", () => {
  expect(refs('tests/e2e/test_a-b.py:9 "pkg/v1.2/mod.go:12"').map((r) => r.path)).toEqual([
    "tests/e2e/test_a-b.py",
    "pkg/v1.2/mod.go",
  ]);
});

test.each([
  "/etc/passwd:1",
  "../secret.py:2",
  "src/../../etc/x.py:3",
  "~/notes.md:4",
  "https://example.com/a/b.py:3",
  "http://localhost:8080/x.ts:1",
  "example.com:443",
  "localhost:8080",
  "at 12:30 today",
  "v1.2:3",
  "C:\\x.py:1",
  "src/x.py",
  "src/x.py:0",
  "name@example.com:22",
])("%s is not a worktree reference", (text) => {
  expect(findFileRefs(text)).toEqual([]);
});

test("the link is the workspace route, encoded", () => {
  expect(fileHref("t_1", { path: "src/a&b#c.py", line: 4, col: null })).toBe(
    "/workspace/w/t_1?file=src%2Fa%26b%23c.py&line=4",
  );
  expect(fileHref("main:app", { path: "x.ts", line: 1, col: 2 })).toBe(
    "/workspace/w/main%3Aapp?file=x.ts&line=1",
  );
});
