// P2e Task 5 (UI review U2, §3.2): every task in one list, in four sections:
// Needs you · Moving (folded on a phone) · Snoozed · Done. The server decides
// the section (sb/web/home_api.py): a task settles to Done only by a manual
// Done or when its PR merges or closes, never with an open decision.
//
// Filters: search, repository and "Watching PRs". Each row's "⋯" menu pins,
// moves to the top, snoozes (or wakes) and marks it done; on a phone a swipe
// left snoozes for an hour and a swipe right takes the row's next action.
// Queued tasks keep the queue's own order ("Up next", reordered in place).
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router";
import { api, closeTaskPath, postKeepalive, unwrap } from "../api/client";
import { keys, useTaskList, useTaskShelf, type ShelfVerb } from "../api/queries";
import type { Task, TaskRowData } from "../api/types";
import { useIsDesktop } from "../components/AppShell";
import { Board, Button, EmptyState, StatCard } from "../components/ui"; // 083 T5
import { snoozeChoices, type Choice } from "../components/InboxList";
import { until } from "../lib/format"; // Pair Task 17: moved to lib
import { NewTaskButton } from "../components/NewTaskButton";
import { ErrorNotice } from "../components/Notice";
import { PrWatchList } from "../components/PrWatchList";
import { QueueList } from "../components/QueueList";
import type { MenuItem } from "../components/RowMenu";
import { ListSkeleton } from "../components/Skeleton";
import { TaskRow } from "../components/TaskRow";
import { VirtualList } from "../components/VirtualList"; // 083 F1/T3
import { useHotkeys, type HotkeyInfo } from "../lib/hotkeys";
import { toast } from "sonner";
import { plainError } from "../lib/plainError";
import { useUndoScope, withUndo } from "../lib/undo";

const TASKS_KEYS: HotkeyInfo = { scope: "tasks", labels: { "/": "Search tasks" } };

const SECTIONS: { id: TaskRowData["section"]; label: string }[] = [
  { id: "needs_you", label: "Needs you" },
  { id: "moving", label: "Moving" },
  { id: "snoozed", label: "Snoozed" },
  { id: "done", label: "Done" },
];

const CLOSED = new Set(["done", "cancelled"]);
const SNOOZES: { choice: Choice; label: string }[] = [
  { choice: "hour", label: "Snooze 1 hour" },
  { choice: "evening", label: "Snooze until this evening" },
  { choice: "tomorrow", label: "Snooze until tomorrow" },
];

function matches(row: TaskRowData, needle: string, repo: string, watching: boolean): boolean {
  if (repo && row.task.repo !== repo) return false;
  if (watching && !(row.pr && row.pr.state !== "stopped")) return false;
  return !needle || `${row.task.title} ${row.task.repo}`.toLowerCase().includes(needle);
}

export function Tasks() {
  const list = useTaskList();
  const shelf = useTaskShelf();
  const client = useQueryClient();
  const desktop = useIsDesktop();
  const [params] = useSearchParams();
  const view = params.get("view");
  const search = useRef<HTMLInputElement>(null);
  const [filter, setFilter] = useState("");
  const [repo, setRepo] = useState("");
  const [watching, setWatching] = useState(view === "watching");
  const [movingOpen, setMovingOpen] = useState(view === "moving");
  useEffect(() => {
    if (view === "moving" || view === "working") setMovingOpen(true);
    if (view === "watching") setWatching(true);
  }, [view]);
  // 083 T5: Home's cards open /tasks?view=…: the matching section scrolls into view
  const VIEW_SECTION: Record<string, string> = { moving: "moving", working: "moving", snoozed: "snoozed", "needs-you": "needs_you", needs_you: "needs_you", done: "done" };
  const target = view && Object.hasOwn(VIEW_SECTION, view) ? VIEW_SECTION[view] : undefined;
  const loaded = list.isSuccess;
  useEffect(() => {
    if (!target || !loaded) return;
    document.getElementById(`tasks-${target}`)?.scrollIntoView?.({ block: "start" });
  }, [target, loaded]);
  const own = useUndoScope(); // P2e final fix: unmounting sends this screen's Done only
  // P2e final fix: a Done in flight (its Undo window or its send) is not started twice
  const closing = useRef(new Set<string>());
  useHotkeys({ "/": () => search.current?.focus() }, true, TASKS_KEYS);

  const refresh = () => {
    void client.invalidateQueries({ queryKey: keys.taskList });
    void client.invalidateQueries({ queryKey: keys.home });
    void client.invalidateQueries({ queryKey: keys.boards }); // Pair Task 17
    void client.invalidateQueries({ queryKey: keys.overview });
  };
  const reorder = useMutation({
    mutationFn: (taskIds: string[]) => unwrap(api.POST("/api/queue/reorder", { body: { task_ids: taskIds } })),
    onSettled: refresh,
  });
  const close = useMutation({
    mutationFn: (taskId: string) =>
      unwrap(api.POST("/api/tasks/{task_id}/close", { params: { path: { task_id: taskId } }, body: { status: "done" } })),
    onSettled: refresh,
  });

  // P2e final fix: a menu action that moves its row (another section, or a new
  // place in it) re-renders the row, and focus fell to <body>. Once the list
  // shows the move, focus goes to the row in its new place, else to the heading.
  const heading = useRef<HTMLHeadingElement>(null);
  const page = useRef<HTMLDivElement>(null);
  const moving = useRef<{ id: string; from: TaskRowData["section"] } | null>(null);
  const track = (row: TaskRowData) => {
    moving.current = { id: row.task.id, from: row.section };
  };
  useEffect(() => {
    const m = moving.current;
    if (!m || !list.data) return;
    const active = document.activeElement;
    const lost = !active || active === document.body || !active.isConnected;
    const now = list.data.rows.find((r) => r.task.id === m.id);
    if (!lost) {
      if (!now || now.section !== m.from) moving.current = null; // moved, focus kept
      return;
    }
    moving.current = null;
    const row = page.current?.querySelector<HTMLElement>(`[data-task="${m.id}"]`);
    const target = row?.querySelector<HTMLElement>("a[href], button:not([disabled])") ?? heading.current;
    target?.focus();
  }, [list.data]);
  // end P2e final fix

  // fix round 1: a shelf action that fails says so (it was swallowed)
  const failed = (error: unknown) => void toast.error(plainError(error));
  const act = (taskId: string, verb: ShelfVerb) => void shelf.act(taskId, verb).catch(failed);
  const snooze = (task: Task, choice: Choice) =>
    void shelf.snooze(task.id, snoozeChoices()[choice]).then(
      (out) =>
        withUndo(
          `Snoozed until ${until(new Date(out.until))}`,
          () => undefined,
          () => shelf.act(task.id, "wake").catch(failed),
        ),
      failed,
    );

  const markDone = (task: Task) => {
    if (closing.current.has(task.id)) return;
    closing.current.add(task.id);
    const settle = () => void closing.current.delete(task.id);
    if (CLOSED.has(task.status)) {
      // A delivery closes its task when the PR opens: Done settles it here.
      withUndo(
        "Moved to Done",
        () => shelf.act(task.id, "done").finally(settle),
        () => shelf.act(task.id, "undone").catch(failed),
      );
      return;
    }
    own(
      withUndo(
        "Marking this task done in 5 s",
        async (flushing) => {
          try {
            if (flushing) {
              await postKeepalive(closeTaskPath(task.id), { status: "done" });
              refresh();
            } else await close.mutateAsync(task.id);
          } finally {
            settle();
          }
        },
        settle,
        { deferred: true, doneLabel: "Task marked done" },
      ),
    );
  };

  const menuOf = (row: TaskRowData): MenuItem[] | undefined => {
    const t = row.task;
    const moves = (run: () => void) => () => {
      track(row);
      run();
    };
    const pin: MenuItem = row.pinned
      ? { label: "Unpin", onSelect: moves(() => act(t.id, "unpin")) }
      : { label: "Pin", onSelect: moves(() => act(t.id, "pin")) };
    const done: MenuItem = { label: "Done", onSelect: moves(() => markDone(t)) };
    if (row.section === "done") return undefined;
    if (row.section === "snoozed") {
      return [{ label: "Wake", onSelect: moves(() => act(t.id, "wake")) }, pin, done];
    }
    return [
      pin,
      { label: "Move to top", onSelect: moves(() => act(t.id, "top")) },
      ...SNOOZES.map((s) => ({ label: s.label, onSelect: moves(() => snooze(t, s.choice)) })),
      done,
    ];
  };

  const rows = list.data?.rows ?? [];
  const repos = [...new Set(rows.map((r) => r.task.repo))].sort();
  const needle = filter.trim().toLowerCase();
  // P2c Task 7 fix round 1 (R11): a helper's task is nested under its parent's
  // row when the parent is listed; otherwise it is a row of its own, tagged.
  const listed = new Set(rows.map((r) => r.task.id));
  const nestedUnder = (r: TaskRowData) => r.helper_of != null && listed.has(r.helper_of.parent_id);
  const helpersOf = new Map<string, Task[]>();
  for (const r of rows) {
    if (r.helper_of && nestedUnder(r)) {
      helpersOf.set(r.helper_of.parent_id, [...(helpersOf.get(r.helper_of.parent_id) ?? []), r.task]);
    }
  }
  const shown = rows.filter((r) => !nestedUnder(r) && matches(r, needle, repo, watching));
  const filtered = needle !== "" || repo !== "" || watching;
  const foldable = !desktop;

  const rowOf = (row: TaskRowData) => (
    <TaskRow
      key={row.task.id}
      task={row.task}
      pinned={row.pinned}
      note={row.snoozed_until ? `Snoozed until ${until(new Date(row.snoozed_until))}.` : undefined}
      menu={menuOf(row)}
      onSnooze={() => snooze(row.task, "hour")}
      tag={row.helper_of ? "Helper" : undefined}
      helpers={helpersOf.get(row.task.id)}
    />
  );

  return (
    <div className="tasks-page" ref={page}>
      <header className="page-head">
        <h1 ref={heading} tabIndex={-1}>
          Tasks
        </h1>
        {desktop && <NewTaskButton />}
      </header>
      {list.isSuccess && rows.length > 0 && (
        <Board min={2}>
          <StatCard label="Needs you" tone="attention" value={rows.filter((r) => r.section === "needs_you").length} />
          <StatCard label="Moving" tone="working" value={rows.filter((r) => r.section === "moving").length} />
          <StatCard label="Snoozed" value={rows.filter((r) => r.section === "snoozed").length} />
          <StatCard label="Done" tone="success" value={list.data?.done_count ?? rows.filter((r) => r.section === "done").length} />
        </Board>
      )}
      <div className="tasks-filters">
        <input
          ref={search}
          type="search"
          className="search"
          placeholder="Search tasks  ( / )"
          aria-label="Search tasks"
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Escape") e.currentTarget.blur();
          }}
        />
        <select aria-label="Repository" value={repo} onChange={(e) => setRepo(e.target.value)}>
          <option value="">All repositories</option>
          {repos.map((r) => (
            <option key={r} value={r}>
              {r}
            </option>
          ))}
        </select>
        <button type="button" className="inbox-filter" aria-pressed={watching} onClick={() => setWatching((w) => !w)}>
          Watching PRs
        </button>
      </div>
      {list.isError && <ErrorNotice error={list.error} onRetry={() => void list.refetch()} />}
      {list.isPending && <ListSkeleton rows={4} />}
      {watching && <PrWatchList />}
      {list.isSuccess && rows.length === 0 && (
        <EmptyState size="page" title="No tasks yet." body="Start one and follow it here." action={desktop ? <NewTaskButton /> : undefined} /> /* 086 T4: New is a phone tab */
      )}
      {list.isSuccess && rows.length > 0 && shown.length === 0 && (
        <EmptyState
          title={filtered ? "No tasks match." : "No tasks."}
          body={filtered ? "Nothing fits these filters." : undefined}
          action={
            filtered ? (
              <Button
                onClick={() => {
                  setFilter("");
                  setRepo("");
                  setWatching(false);
                }}
              >
                Clear filters
              </Button>
            ) : undefined
          }
        />
      )}
      {SECTIONS.map(({ id, label }) => {
        const inSection = shown.filter((r) => r.section === id);
        if (inSection.length === 0) return null;
        const total = id === "done" && !filtered ? list.data?.done_count ?? inSection.length : inSection.length;
        const heading = `${label} · ${total}`;
        const open = id !== "moving" || !foldable || movingOpen;
        const queued = id === "moving" ? inSection
                .filter((r) => r.task.status === "queued")
                .map((r) => r.task)
                .sort((a, b) => (a.queue_pos ?? 0) - (b.queue_pos ?? 0))
            : [];
        const others = inSection.filter((r) => !(id === "moving" && r.task.status === "queued"));
        return (
          <section key={id} id={`tasks-${id}`} aria-label={label} className="tasks-section">
            {id === "moving" && foldable ? (
              <h2>
                <button
                  type="button"
                  className="tasks-fold"
                  aria-expanded={movingOpen}
                  onClick={() => setMovingOpen((o) => !o)}
                >
                  {heading}
                  <span className="fold-mark" aria-hidden="true">
                    {movingOpen ? "▾" : "▸"}
                  </span>
                </button>
              </h2>
            ) : (
              <h2>{heading}</h2>
            )}
            {open && others.length > 0 && <VirtualList className="task-list" items={others} estimate={desktop ? 112 : 168} render={rowOf} />} {/* 083 F1/T3 */}
            {open && queued.length > 0 && (
              <>
                <h3>Up next</h3>
                <QueueList tasks={queued} busy={reorder.isPending} onReorder={(ids) => reorder.mutate(ids)} />
                {reorder.error && <ErrorNotice error={reorder.error} />}
              </>
            )}
          </section>
        );
      })}
      {!desktop && <NewTaskButton />}
    </div>
  );
}
