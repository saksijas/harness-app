// Pair Task 17: Home is a board of task cards (Look L1): Needs you, Working,
// Done and, behind "Show idle", Idle (components/Board.tsx, GET /api/board).
// It replaces P2e Task 5's Needs you / Moving / Ready sections. The Linear and
// GitHub intake rows stay under Needs you and count there (P2b R26, P2e final
// fix); the Capacity strip sits below the board. The data stays on screen
// while a refresh runs or fails. Snooze, clear and stop are in each card's
// `⋯`; cleared Inbox items can still be restored.
import { useState } from "react";
import { useBoard, useInboxItems } from "../api/queries";
import { usd, useSpendControls } from "../api/spend"; // 083 T4
import { Button, Board as StatBoard, EmptyState, StatCard } from "../components/ui"; // 083 T4
import { useIsDesktop } from "../components/AppShell";
import { Board, useShowIdle } from "../components/Board";
import { CapacityStrip, type CapacityAccount } from "../components/CapacityBar";
import { GateTile } from "../components/gate/GateTile"; // 034 Task 6
import { FleetSection } from "../components/crew/FleetSection"; // 052 Task 6
import { ScorecardTile } from "../components/protocol/ScorecardTile"; // 054 Task 6
import { SpendCard } from "../components/spend/SpendCard"; // 056 Task 6
import { ReviewLearningCard } from "../components/ReviewLearningCard"; // review-outcome learning Task 3
import { ClearedList, InboxRow, NeedsYouCard, ProposalCard, useInboxRows } from "../components/InboxList";
import { GitHubIssues, useGitHubNeedsYou } from "../components/GitHubIssues"; // P2b Task 10
import { LinearIssues, useLinearNeedsYou } from "../components/LinearIssues";
import { NewTaskButton } from "../components/NewTaskButton";
import { ErrorNotice } from "../components/Notice";
import { ListSkeleton } from "../components/Skeleton";

export function Home() {
  const [showIdle, toggleIdle] = useShowIdle();
  const board = useBoard(showIdle);
  const desktop = useIsDesktop();
  // P2b Task 10 fix round 1 (R26): the intake items waiting for the operator count in Needs you
  const intakeWaiting = useLinearNeedsYou().length + useGitHubNeedsYou().length;
  const [showCleared, setShowCleared] = useState(false);
  // Inbox items of no task (a finished stack review, a question no task
  // owns) have no card: they are listed under Needs you, with their snooze
  // and clear, and its count includes the ones that need the operator.
  const loose = (useInboxItems().data?.items ?? []).filter((i) => !i.task_id);
  const looseRows = useInboxRows(loose, false);
  const looseNeeds = loose.filter((i) => i.section === "needs_you").length;
  const data = board.data;
  const spent = useSpendControls().data?.today_usd; // 083 T4: a failed read shows a dash
  const shown = data && {
    ...data,
    counts: { ...data.counts, needs_you: data.counts.needs_you + intakeWaiting + looseNeeds },
  };

  // 083 T4: Waiting = tasks snoozed or held until a time (waiting_until)
  const waiting = data ? Object.values(data.columns).flat().filter((c) => c.waiting_until).length : 0;
  const jumpToNeedsYou = () => {
    const el = document.querySelector<HTMLElement>('[data-column="needs_you"]');
    el?.scrollIntoView?.({ block: "start" });
    el?.querySelector<HTMLElement>("a, button")?.focus({ preventScroll: true });
  };

  return (
    <div className="home-page home-board">
      <header className="page-head">
        <h1>Home</h1>
        {desktop && <NewTaskButton />}
      </header>
      {/* 083 T4: nothing to show yet and the read failed: say so, one next action */}
      {board.isError && !data && (
        <EmptyState
          size="page"
          title="Home did not load"
          body="The board could not be read. Your tasks are untouched."
          action={<Button variant="primary" onClick={() => void board.refetch()}>Retry</Button>}
        />
      )}
      {board.isError && data && <ErrorNotice error={board.error} onRetry={() => void board.refetch()} />}
      {/* an Undo or Restore that failed for an item no longer listed */}
      {looseRows.orphans.map(([key, n]) => (
        <p key={key} role="alert">
          {n.text}
        </p>
      ))}
      {board.isPending && <ListSkeleton rows={4} />}
      {shown && (
        <div className="home-sections" aria-busy={board.isFetching || undefined}>
          {/* 083 T4: the numbers first; each card opens its list */}
          <div role="group" aria-label="Overview">
            <StatBoard min={2}>
              <StatCard label="Needs you" tone="attention" value={shown.counts.needs_you} onClick={jumpToNeedsYou} />
              <StatCard label="Working" tone="working" value={shown.counts.working} to="/tasks?view=moving" />
              <StatCard label="Waiting" value={waiting} to="/tasks?view=snoozed" />
              <StatCard label="Spent today" value={spent === undefined ? "—" : usd(spent)} to="/agents/spend" />
            </StatBoard>
          </div>
          <Board
            data={shown}
            showIdle={showIdle}
            onToggleIdle={toggleIdle}
            extra={
              <>
                {loose.length > 0 && (
                  <section aria-label="Not on a task" className="board-loose">
                    <h3 className="small muted">Not on a task</h3>
                    <ul className="inbox-list decision-list">
                      {loose.map((item) =>
                        item.kind === "proposal" ? (
                          <ProposalCard key={item.key} {...looseRows.rowProps(item)} />
                        ) : item.section === "needs_you" ? (
                          <NeedsYouCard key={item.key} {...looseRows.rowProps(item)} />
                        ) : (
                          <InboxRow key={item.key} {...looseRows.rowProps(item)} />
                        ),
                      )}
                    </ul>
                  </section>
                )}
                <LinearIssues filter="needs_you" />
                <GitHubIssues filter="needs_you" />
              </>
            }
          />
          <SpendCard /> {/* 056 Task 6: spend against the caps, the hold, the budget mode */}
          <FleetSection /> {/* 052 Task 6: crew's drain, stop-all, captain queue */}
          <GateTile /> {/* 034 Task 6: Gate k/n and interrupts per day */}
          <ScorecardTile /> {/* 054 Task 6: the day's scorecard, while crew is on */}
          <ReviewLearningCard /> {/* review-outcome learning: this week's review outcomes */}
          <section aria-label="Capacity" className="home-section">
            <h2>Capacity</h2>
            {shown.capacity.length === 0 && <p className="muted">No accounts set up.</p>}
            <CapacityStrip rows={shown.capacity as CapacityAccount[]} />
          </section>
          <div className="home-section">
            <button
              type="button"
              className="inbox-filter"
              aria-pressed={showCleared}
              onClick={() => setShowCleared((on) => !on)}
            >
              Cleared items
            </button>
            {/* a failed Restore says why in its row (useInboxRows' notes) */}
            {showCleared && <ClearedList onRestore={looseRows.undo} notes={looseRows.notes} />}
          </div>
          {desktop && (
            <p className="muted small hint">
              <kbd>j</kbd>/<kbd>k</kbd> select · <kbd>Enter</kbd> run the card's action · <kbd>⋯</kbd> snooze, clear, stop
            </p>
          )}
        </div>
      )}
      {!desktop && <NewTaskButton />}
    </div>
  );
}
