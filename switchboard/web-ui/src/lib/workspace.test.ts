/*
 * workspace Task 5: the tree's pure pieces (spec 2026-10-28-workspace-ui §2.2,
 * §4, §5): one look per session state, a worktree's dot, the filters, the
 * visible rows and the keyboard moves over them, and the run.message throttle.
 *
 * Ways it can fail, written before the code:
 * 1. two states share a look, or a state has no word for screen readers
 *    (colour alone); quiet loses its minutes;
 * 2. a worktree's dot is not its most urgent live session (an ended run, or
 *    an idle one, hides a waiting one), or a worktree with no live session
 *    gets a made-up state;
 * 3. "Needs you" shows a worktree with nothing waiting, or does not put the
 *    waiting session first; "Running" drops a quiet run; a filter keeps a
 *    repo with no rows left; "All" drops the main checkout;
 * 4. a collapsed row's children are reachable by the keyboard, "n earlier"
 *    lists its sessions before it is opened, or a row id collides with
 *    another (a run id equal to a worktree key);
 * 5. ↑ / ↓ leave the list, → on an open row does not go to its first child,
 *    ← on a child does not go to its parent, Enter does not open a session or
 *    a worktree (or does not fold a repo or "n earlier");
 * 6. a burst of run.message events refetches more than once per window, or
 *    the last one of a burst is dropped (the tree stays stale).
 */
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import type { TreeSession, TreeWorktree, WorkspaceTree } from "../api/types";
import {
  STATE_LOOK,
  defaultOpen,
  filterTree,
  moveFocus,
  stateText,
  throttle,
  visibleRows,
  worktreeState,
} from "./workspace";

const session = (over: Partial<TreeSession> = {}): TreeSession => ({
  run_id: "r_1",
  agent_id: null,
  role: "build",
  runtime: "claude",
  state: "running",
  quiet_minutes: 0,
  age_seconds: 60,
  last_line: "Writing the test.",
  permission_mode: "asks",
  ...over,
});

const worktree = (over: Partial<TreeWorktree> = {}): TreeWorktree => ({
  key: "t_1",
  kind: "task",
  path: "/w/app/t_1",
  branch: "sb/t_1",
  task_id: "t_1",
  task_title: "Build it",
  dirty: false,
  ahead: 1,
  behind: 0,
  sessions: [],
  earlier: [],
  ...over,
});

const main = (alias: string) =>
  worktree({ key: `main:${alias}`, kind: "main", path: `/r/${alias}`, branch: "main", task_id: null, task_title: null, ahead: null, behind: null, dirty: null });

function tree(): WorkspaceTree {
  return {
    repos: [
      {
        alias: "app",
        default_branch: "main",
        worktrees: [
          main("app"),
          worktree({ key: "t_run", sessions: [session({ run_id: "r_run" })] }),
          worktree({ key: "t_quiet", sessions: [session({ run_id: "r_quiet", state: "quiet", quiet_minutes: 12 })] }),
          worktree({
            key: "t_wait",
            sessions: [session({ run_id: "r_idle", state: "idle" }), session({ run_id: "r_wait", state: "waiting" })],
            earlier: [session({ run_id: "r_old", state: "ended" })],
          }),
        ],
      },
      {
        alias: "lib",
        default_branch: "main",
        worktrees: [main("lib"), worktree({ key: "t_fail", sessions: [session({ run_id: "r_fail", state: "failed" })] })],
      },
    ],
  };
}

describe("STATE_LOOK and stateText (1)", () => {
  test("every state has its own look and a word", () => {
    const looks = Object.values(STATE_LOOK).map((l) => `${l.tone}/${l.glyph}`);
    expect(new Set(looks).size).toBe(looks.length);
    for (const look of Object.values(STATE_LOOK)) expect(look.word).not.toBe("");
    expect(STATE_LOOK.running.tone).toBe("working");
    expect(STATE_LOOK.waiting.tone).toBe("attention");
    expect(STATE_LOOK.waiting.glyph).toBe("?");
    expect(STATE_LOOK.failed.tone).toBe("danger");
  });
  test("quiet says for how long; the rest say their word", () => {
    expect(stateText(session({ state: "quiet", quiet_minutes: 12 }))).toBe("Quiet 12 min");
    expect(stateText(session({ state: "quiet", quiet_minutes: null }))).toBe("Quiet");
    expect(stateText(session({ state: "waiting" }))).toBe("Needs you");
    expect(stateText(session({ state: "running", quiet_minutes: 3 }))).toBe("Running");
  });
});

describe("worktreeState (2)", () => {
  test("the most urgent live session wins", () => {
    const [, run, quiet, wait] = tree().repos[0]!.worktrees;
    expect(worktreeState(run!)).toBe("running");
    expect(worktreeState(quiet!)).toBe("quiet");
    expect(worktreeState(wait!)).toBe("waiting");
    expect(worktreeState(worktree({ sessions: [session({ state: "idle" }), session({ state: "failed" })] }))).toBe("failed");
  });
  test("no live session: no state, whatever ran before", () => {
    expect(worktreeState(main("app"))).toBeNull();
    expect(worktreeState(worktree({ earlier: [session({ state: "ended" })] }))).toBeNull();
  });
});

describe("filterTree (3)", () => {
  test("All keeps every row, the main checkouts too", () => {
    expect(filterTree(tree(), "all")).toEqual(tree());
  });
  test("Needs you: only worktrees with a waiting session, that session first", () => {
    const got = filterTree(tree(), "needs");
    expect(got.repos.map((r) => r.alias)).toEqual(["app"]);
    const rows = got.repos[0]!.worktrees;
    expect(rows.map((w) => w.key)).toEqual(["t_wait"]);
    expect(rows[0]!.sessions.map((s) => s.run_id)).toEqual(["r_wait", "r_idle"]);
  });
  test("Running: running and quiet sessions", () => {
    const got = filterTree(tree(), "running");
    expect(got.repos.map((r) => r.alias)).toEqual(["app"]);
    expect(got.repos[0]!.worktrees.map((w) => w.key)).toEqual(["t_run", "t_quiet"]);
  });
});

describe("visibleRows (4)", () => {
  test("open rows show their children; earlier is closed until opened", () => {
    const open = defaultOpen(tree());
    const ids = visibleRows(tree(), open).map((r) => r.id);
    expect(ids).toEqual([
      "repo:app",
      "wt:main:app",
      "wt:t_run",
      "s:r_run",
      "wt:t_quiet",
      "s:r_quiet",
      "wt:t_wait",
      "s:r_idle",
      "s:r_wait",
      "earlier:t_wait",
      "repo:lib",
      "wt:main:lib",
      "wt:t_fail",
      "s:r_fail",
    ]);
    const opened = visibleRows(tree(), new Set([...open, "earlier:t_wait"])).map((r) => r.id);
    expect(opened.slice(opened.indexOf("earlier:t_wait"), opened.indexOf("earlier:t_wait") + 2)).toEqual([
      "earlier:t_wait",
      "s:r_old",
    ]);
  });
  test("a closed repo hides its worktrees; levels and parents are right", () => {
    const rows = visibleRows(tree(), new Set(["repo:lib", "wt:t_fail"]));
    expect(rows.map((r) => r.id)).toEqual(["repo:app", "repo:lib", "wt:main:lib", "wt:t_fail", "s:r_fail"]);
    const fail = rows.find((r) => r.id === "s:r_fail")!;
    expect(fail).toMatchObject({ level: 3, parent: "wt:t_fail", expandable: false });
    expect(rows.find((r) => r.id === "wt:main:lib")).toMatchObject({ level: 2, parent: "repo:lib", expandable: false });
  });
});

describe("moveFocus (5)", () => {
  const open = defaultOpen(tree());
  const rows = visibleRows(tree(), open);
  test("up and down stay in the list; Home and End go to the ends", () => {
    expect(moveFocus(rows, open, "repo:app", "ArrowUp")).toEqual({ focus: "repo:app" });
    expect(moveFocus(rows, open, "repo:app", "ArrowDown")).toEqual({ focus: "wt:main:app" });
    expect(moveFocus(rows, open, "s:r_fail", "ArrowDown")).toEqual({ focus: "s:r_fail" });
    expect(moveFocus(rows, open, "wt:t_run", "End")).toEqual({ focus: "s:r_fail" });
    expect(moveFocus(rows, open, "wt:t_run", "Home")).toEqual({ focus: "repo:app" });
  });
  test("right opens a closed row, then goes to its first child", () => {
    expect(moveFocus(rows, open, "earlier:t_wait", "ArrowRight")).toEqual({ focus: "earlier:t_wait", toggle: "earlier:t_wait" });
    expect(moveFocus(rows, open, "wt:t_run", "ArrowRight")).toEqual({ focus: "s:r_run" });
    expect(moveFocus(rows, open, "s:r_run", "ArrowRight")).toEqual({ focus: "s:r_run" });
  });
  test("left closes an open row, else goes to the parent", () => {
    expect(moveFocus(rows, open, "wt:t_run", "ArrowLeft")).toEqual({ focus: "wt:t_run", toggle: "wt:t_run" });
    expect(moveFocus(rows, open, "s:r_run", "ArrowLeft")).toEqual({ focus: "wt:t_run" });
    expect(moveFocus(rows, open, "repo:app", "ArrowLeft")).toEqual({ focus: "repo:app", toggle: "repo:app" });
  });
  test("Enter opens a session or a worktree, toggles a repo or earlier; other keys do nothing", () => {
    expect(moveFocus(rows, open, "s:r_run", "Enter")).toEqual({ focus: "s:r_run", activate: "s:r_run" });
    expect(moveFocus(rows, open, "wt:main:app", "Enter")).toEqual({ focus: "wt:main:app", activate: "wt:main:app" });
    expect(moveFocus(rows, open, "wt:t_run", "Enter")).toEqual({ focus: "wt:t_run", activate: "wt:t_run" });
    expect(moveFocus(rows, open, "repo:app", "Enter")).toEqual({ focus: "repo:app", toggle: "repo:app" });
    expect(moveFocus(rows, open, "earlier:t_wait", "Enter")).toEqual({ focus: "earlier:t_wait", toggle: "earlier:t_wait" });
    expect(moveFocus(rows, open, "wt:t_run", "x")).toBeNull();
  });
});

describe("throttle (6)", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());
  test("one call at once, then at most one per window, the last never dropped", () => {
    const fn = vi.fn();
    const call = throttle(fn, 2000);
    call();
    expect(fn).toHaveBeenCalledTimes(1);
    for (let i = 0; i < 10; i++) call();
    expect(fn).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(1999);
    expect(fn).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(1);
    expect(fn).toHaveBeenCalledTimes(2); // the burst's trailing call
    vi.advanceTimersByTime(5000);
    expect(fn).toHaveBeenCalledTimes(2);
    call();
    expect(fn).toHaveBeenCalledTimes(3);
    call(); // inside the window: a trailing call is due...
    call.cancel(); // ...and dropped on unmount
    vi.advanceTimersByTime(5000);
    expect(fn).toHaveBeenCalledTimes(3);
  });
});
