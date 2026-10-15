// P2e Task 5: Home answers four questions, in this order (UI review §1.2,
// §3.4, §3.5): what needs me, what's moving, what's ready, and is anything
// out of quota. One request (`GET /api/home`); the data stays on screen while
// a refresh runs or fails. Needs-you cards are the Inbox's items
// (sb/inbox.py), with its snooze, clear and keys (components/InboxList.tsx).
// P2e final fix: the Needs you count is every row shown under it, the intake
// rows ("From Linear") too (the same rule as Phase 2b's R26 for GitHub).
import { useState } from "react";
import { Link } from "react-router";
import { useHome } from "../api/queries";
import type { ReadyRow as ReadyData } from "../api/types";
import { useIsDesktop } from "../components/AppShell";
import { CapacityStrip, type CapacityAccount } from "../components/CapacityBar";
import { CrewPanel } from "../components/CrewRow";
import { EmptyState } from "../components/EmptyState";
import { ClearedList, InboxRow, NeedsYouCard, ProposalCard, useInboxRows } from "../components/InboxList"; // P2c Task 7
import { GitHubIssues, useGitHubNeedsYou } from "../components/GitHubIssues"; // P2b Task 10
import { LinearIssues, useLinearNeedsYou } from "../components/LinearIssues";
import { NewTaskButton } from "../components/NewTaskButton";
import { useNewTask } from "../components/NewTaskSheet";
import { ErrorNotice } from "../components/Notice";
import { PrRow } from "../components/PrRow";
import { ListSkeleton } from "../components/Skeleton";
import { TaskRow } from "../components/TaskRow";

const count = (n: number) => <span className="home-count">{` · ${n}`}</span>;

/** A delivered task whose PR is watched: the task, then Task 4's PR row. */
function ReadyRow({ row }: { row: ReadyData }) {
  return (
    <li className="ready-row" data-task={row.task.id}>
      <Link to={`/tasks/${row.task.id}`} className="task-row-title">
        {row.task.short_title || row.task.title}
      </Link>
      <PrRow number={row.pr.number} url={row.pr.url} slug={row.pr.slug} watch={row.pr} />
    </li>
  );
}

export function Home() {
  const home = useHome();
  const desktop = useIsDesktop();
  const newTask = useNewTask();
  // P2b Task 10 fix round 1 (R26): the intake items waiting for the operator (Linear and GitHub) count in Needs you
  const intakeWaiting = useLinearNeedsYou().length + useGitHubNeedsYou().length;
  const [showCleared, setShowCleared] = useState(false);
  const data = home.data;
  const needs = data?.needs_you ?? [];
  const needsTasks = data?.needs_you_tasks ?? []; // fix round 1: e.g. a PR's failing checks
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
              Needs you{count(data.counts.needs_you + intakeWaiting)}
            </h2>
            {needs.length === 0 && needsTasks.length === 0 && intakeWaiting === 0 ? (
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
              <>
                {/* P2e Task 5 fix round 1 (R2): each item is a DecisionCard */}
                {needs.length > 0 && (
                  <ul className="inbox-list decision-list">
                    {needs.map((item) =>
                      item.kind === "proposal" ? ( // P2c Task 7: Start / Dismiss, not Answer
                        <ProposalCard key={item.key} {...rows.rowProps(item)} />
                      ) : (
                        <NeedsYouCard key={item.key} {...rows.rowProps(item)} />
                      ),
                    )}
                  </ul>
                )}
                {needsTasks.length > 0 && (
                  <ul className="task-list">
                    {needsTasks.map((task) => (
                      <TaskRow key={task.id} task={task} />
                    ))}
                  </ul>
                )}
              </>
            )}
            <LinearIssues filter="needs_you" />
            <GitHubIssues filter="needs_you" /> {/* P2b Task 10 */}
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
