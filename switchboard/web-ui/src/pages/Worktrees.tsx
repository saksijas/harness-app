// Pair Task 23 (Look L6, L7): every worktree on disk, with its state, disk use
// and dirty flag. "Clean up" closes the task as cancelled and removes the
// worktree (the branch, its commits and the plan stay); it is offered only
// when no run is live, and it asks first. A delivery's workspace is listed,
// never cleaned. "New task here" opens New task for that repo.
import { Link } from "react-router";
import { toast } from "sonner";
import { useCleanWorktree, useWorktrees } from "../api/queries";
import type { WorktreeRow } from "../api/types";
import { useConfirm } from "../components/ConfirmDialog";
import { Badge, Board, Button, EmptyState, StatCard } from "../components/ui"; // 083 T5
import { ErrorNotice } from "../components/Notice";
import { useNewTask } from "../components/NewTaskSheet";
import { ListSkeleton } from "../components/Skeleton";
import { useRowWindow } from "../lib/useRowWindow"; // 083 F1/T3
import { ageText } from "../lib/cards";

/** "12 MB"; "-" when the walk gave up or could not read it. */
export function bytesText(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined) return "-";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let n = bytes;
  let i = 0;
  while (n >= 1000 && i < units.length - 1) {
    n /= 1000;
    i += 1;
  }
  return `${i === 0 || n >= 10 ? Math.round(n) : n.toFixed(1)} ${units[i]}`;
}

const dirtyText = (dirty: boolean | null | undefined) => (dirty === null || dirty === undefined ? "-" : dirty ? "Yes" : "No");

function taskLabel(row: WorktreeRow): string {
  return row.task_title ?? row.path;
}

export function Worktrees() {
  const list = useWorktrees();
  const clean = useCleanWorktree();
  const newTask = useNewTask();
  const { confirm, dialog } = useConfirm();

  const cleanUp = async (row: WorktreeRow) => {
    if (!row.task_id) return;
    const leftover = row.kind === "leftover";
    const ok = await confirm({
      title: leftover ? "Remove the leftover worktree?" : "Clean up this worktree?",
      consequence: leftover
        ? `Remove the leftover worktree of ${taskLabel(row)}?`
        : `Close ${taskLabel(row)} and remove its worktree? The branch and its commits stay; the plan is kept.`,
      confirmLabel: leftover ? "Remove worktree" : "Close and remove",
    });
    if (!ok) return;
    clean.mutate(row.task_id, {
      onSuccess: (done) => toast.success(done.plan_kept ? "Worktree removed. The plan is kept." : "Worktree removed."),
    });
  };

  const rows = list.data?.rows ?? [];
  const dirtyCount = rows.filter((r) => r.dirty === true).length;
  const leftover = rows.filter((r) => r.kind === "leftover").length;
  const win = useRowWindow(rows.length, 56, 1); // 083 F1/T3: spacer row first
  return (
    <section className="worktrees-page">
      <header className="page-header">
        <div className="page-title-row">
          <h1>Worktrees</h1>
        </div>
      </header>
      {list.data && rows.length > 0 && (
        <Board min={2}>
          <StatCard label="Worktrees" value={rows.length} />
          <StatCard label="On disk" value={bytesText(list.data.total_bytes)} />
          <StatCard label="Dirty" tone={dirtyCount > 0 ? "attention" : "neutral"} value={dirtyCount} hint="uncommitted changes" />
          <StatCard label="Leftover" tone={leftover > 0 ? "attention" : "neutral"} value={leftover} hint="task closed" />
        </Board>
      )}
      {list.isError && <ErrorNotice error={list.error} title="Could not load the worktrees" onRetry={() => void list.refetch()} />}
      {clean.isError && <ErrorNotice error={clean.error} title="Could not clean up" />}
      {list.isPending && <ListSkeleton />}
      {list.data && rows.length === 0 && (
        <EmptyState size="page" title="No worktrees" body="A task gets a worktree when it starts building. It shows up here." />
      )}
      {rows.length > 0 && (
        // Explicit roles: on a phone the rows are cards (the accounts table's
        // rule), which drops the implicit table semantics.
        <table role="table" className="accounts worktrees" aria-label="Worktrees">
          <thead role="rowgroup">
            <tr role="row">
              {["Repo", "Branch", "Task", "Agent", "Age", "Disk", "Dirty", "Actions"].map((h) => (
                <th role="columnheader" key={h}>
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody role="rowgroup" ref={win.ref as React.RefObject<HTMLTableSectionElement>}>
            {win.virtual && <tr aria-hidden="true" style={{ height: win.before }} />}
            {win.indexes.map((at) => rows[at]!).map((row) => (
              <tr role="row" key={row.path} data-kind={row.kind}>
                <td role="cell" data-label="Repo">
                  {row.repo}
                </td>
                <td role="cell" data-label="Branch" className="worktree-branch">
                  {row.branch ?? "-"}
                </td>
                <td role="cell" data-label="Task">
                  {row.task_title}
                  {row.kind === "workspace" && <span className="muted small"> · delivery workspace</span>}
                  {row.kind === "leftover" && <span className="muted small"> · leftover</span>}
                </td>
                <td role="cell" data-label="Agent">
                  <Badge tone={row.dot}>{row.state}</Badge>
                </td>
                <td role="cell" data-label="Age" className="nowrap">
                  {ageText(row.age_seconds)}
                </td>
                <td role="cell" data-label="Disk" className="nowrap">
                  {bytesText(row.disk_bytes)}
                </td>
                <td role="cell" data-label="Dirty">
                  {dirtyText(row.dirty)}
                </td>
                <td role="cell" data-label="Actions" className="worktree-actions">
                  {row.task_id && (
                    <Link className="button" to={`/tasks/${row.task_id}`}>
                      Open task
                    </Link>
                  )}
                  {row.can_clean && row.kind !== "workspace" && (
                    <Button disabled={clean.isPending} onClick={() => void cleanUp(row)}>
                      Clean up
                    </Button>
                  )}
                  <Button onClick={() => newTask.open({ repo: row.repo })}>New task here</Button>
                </td>
              </tr>
            ))}
            {win.virtual && <tr aria-hidden="true" style={{ height: win.after }} />}
          </tbody>
        </table>
      )}
      {dialog}
    </section>
  );
}
