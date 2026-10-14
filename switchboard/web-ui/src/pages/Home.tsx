// P2e Task 5: Home answers four questions, in this order (UI review §1.2,
// §3.4, §3.5): what needs me, what's moving, what's ready, and is anything
// out of quota. One request (`GET /api/home`); the data stays on screen while
// a refresh runs or fails. Needs-you cards are the Inbox's items
// (sb/inbox.py), with its snooze, clear and keys (components/InboxList.tsx).
import { useState } from "react";
import { Link } from "react-router";
import { useHome } from "../api/queries";
import type { ReadyRow as ReadyData } from "../api/types";
import { useIsDesktop } from "../components/AppShell";
import { CapacityStrip, type CapacityAccount } from "../components/CapacityBar";
import { CrewPanel } from "../components/CrewRow";
import { EmptyState } from "../components/EmptyState";
import { ClearedList, InboxRow, useInboxRows } from "../components/InboxList";
import { LinearIssues, useLinearNeedsYou } from "../components/LinearIssues";
import { NewTaskButton } from "../components/NewTaskButton";
import { useNewTask } from "../components/NewTaskSheet";
import { ErrorNotice } from "../components/Notice";
import { PrLink } from "../components/PrLink";
import { watchSummary } from "../components/PrWatchList";
import { ListSkeleton } from "../components/Skeleton";
import { PrimaryAction, TaskRow, primaryOf } from "../components/TaskRow";

const count = (n: number) => <span className="home-count">{` · ${n}`}</span>;

function ReadyRow({ row }: { row: ReadyData }) {
  const primary = primaryOf(row.task);
  return (
    <li className="ready-row" data-task={row.task.id}>
      <div className="ready-row-text">
        <span className="ready-row-title">
          <PrLink url={row.pr.url} number={row.pr.number} />{" "}
          <Link to={`/tasks/${row.task.id}`}>{row.task.short_title || row.task.title}</Link>
        </span>
        <span className="muted small">{watchSummary(row.pr)}</span>
      </div>
      {primary && <PrimaryAction primary={primary} />}
    </li>
  );
}

export function Home() {
  const home = useHome();
  const desktop = useIsDesktop();
  const newTask = useNewTask();
  const linearWaiting = useLinearNeedsYou().length;
  const [showCleared, setShowCleared] = useState(false);
  const data = home.data;
  const needs = data?.needs_you ?? [];
  const review = data?.review ?? [];
  const rows = useInboxRows([...needs, ...review], desktop);
  const movingCount = data?.counts.moving ?? 0;

  const capacity = (
    <section aria-label="Capacity" className="home-section">
      <h2>Capacity</h2>
      {data && data.capacity.length === 0 && <p className="muted">No accounts set up.</p>}
      <CapacityStrip rows={(data?.capacity ?? []) as CapacityAccount[]} />
    </section>
  );

  const main = (
    <div className="home-main">
      <header className="page-head">
        <h1>Home</h1>
        {desktop && <NewTaskButton />}
      </header>
      {home.isError && <ErrorNotice error={home.error} onRetry={() => void home.refetch()} />}
      {rows.orphans.map(([key, n]) => (
        <p key={key} role="alert">
          {n.text}
        </p>
      ))}
      {home.isPending && <ListSkeleton rows={4} />}
      {data && (
        <div className="home-sections" aria-busy={home.isFetching || undefined}>
          <section aria-label="Needs you" className="home-section">
            <h2>
              Needs you{count(needs.length)}
            </h2>
            {needs.length === 0 && linearWaiting === 0 ? (
              <EmptyState
                title="Nothing needs you."
                body={
                  movingCount > 0
                    ? `${movingCount === 1 ? "1 task is" : `${movingCount} tasks are`} moving.`
                    : "Start a task and it will show here when it needs you."
                }
                action={
                  <button type="button" className="button" onClick={() => newTask.open()}>
                    New task
                  </button>
                }
              />
            ) : (
              <ul className="inbox-list">
                {needs.map((item) => (
                  <InboxRow key={item.key} {...rows.rowProps(item)} />
                ))}
              </ul>
            )}
            <LinearIssues filter="needs_you" />
          </section>

          <section aria-label="Moving" className="home-section">
            <div className="home-section-head">
              <h2>
                Moving{count(movingCount)}
              </h2>
              <Link to="/tasks?view=moving" className="home-more">
                All tasks <span aria-hidden="true">›</span>
              </Link>
            </div>
            {data.moving.length === 0 ? (
              <p className="muted">Nothing is moving.</p>
            ) : (
              <ul className="task-list">
                {data.moving.map((task) => (
                  <TaskRow key={task.id} task={task} />
                ))}
              </ul>
            )}
          </section>

          <section aria-label="Ready" className="home-section">
            <h2>
              Ready{count(data.ready.length + review.length)}
            </h2>
            {data.ready.length + review.length === 0 && <p className="muted">Nothing to review.</p>}
            {data.ready.length > 0 && (
              <ul className="task-list">
                {data.ready.map((row) => (
                  <ReadyRow key={row.task.id} row={row} />
                ))}
              </ul>
            )}
            {review.length > 0 && (
              <ul className="inbox-list">
                {review.map((item) => (
                  <InboxRow key={item.key} {...rows.rowProps(item)} />
                ))}
              </ul>
            )}
            <button
              type="button"
              className="inbox-filter"
              aria-pressed={showCleared}
              onClick={() => setShowCleared((on) => !on)}
            >
              Cleared items
            </button>
            {showCleared && <ClearedList onRestore={rows.undo} notes={rows.notes} />}
          </section>

          {!desktop && capacity}
          {desktop && (
            <p className="muted small hint">
              <kbd>j</kbd>/<kbd>k</kbd> select · <kbd>Enter</kbd> open · <kbd>e</kbd> clear ·{" "}
              <kbd>h</kbd> snooze 1 hour · <kbd>u</kbd> undo
            </p>
          )}
        </div>
      )}
      {!desktop && <NewTaskButton />}
    </div>
  );

  if (!desktop) return <div className="home-page">{main}</div>;
  return (
    <div className="home-page" data-wide="true">
      {main}
      <div className="home-side">
        <CrewPanel />
        {data && capacity}
      </div>
    </div>
  );
}
