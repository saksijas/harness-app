// Pair Task 17: Home as a board (Look L1). Four columns of the shared task
// card: Needs you, Working, Done and Idle (behind "Show idle"). Only Needs you
// and Done cards are tinted (TaskCard). A desktop shows the columns side by
// side; a phone stacks them as sections, each with its count. `j`/`k` move the
// selection across the cards and Enter runs the selected card's primary
// action; snooze, clear and stop sit in each card's `⋯`.
import { useRef, useState, type ReactNode } from "react";
import type { Board as BoardData, BoardColumn, Card } from "../api/types";
import { useHotkeys } from "../lib/hotkeys";
import { useIsDesktop } from "./AppShell";
import { TaskCard } from "./TaskCard";
import { Badge } from "./ui"; // 083 T4
import { EmptyState } from "./EmptyState"; // 083 T4
import { NEEDS_LABEL, needsKind, rankNeedsYou } from "../lib/needsYouRank"; // 083 T4

export const COLUMN_NAMES: Record<BoardColumn, string> = {
  needs_you: "Needs you",
  working: "Working",
  done: "Done",
  idle: "Idle",
};

const EMPTY: Record<BoardColumn, string> = {
  needs_you: "Nothing needs you.",
  working: "Nothing is working.",
  done: "Nothing finished in the last day.",
  idle: "No idle tasks.",
};

export const IDLE_KEY = "sb.board.idle";

/** "Show idle", remembered per browser (storage may throw: private mode). */
export function useShowIdle(): [boolean, () => void] {
  const [on, setOn] = useState(() => {
    try {
      return localStorage.getItem(IDLE_KEY) === "1";
    } catch {
      return false;
    }
  });
  const toggle = () =>
    setOn((was) => {
      const next = !was;
      try {
        localStorage.setItem(IDLE_KEY, next ? "1" : "0");
      } catch {
        // keep the choice for this visit only
      }
      return next;
    });
  return [on, toggle];
}

const KEYS = { scope: "inbox" as const, labels: { j: "Next card", k: "Previous card", Enter: "Run the card's action" } };

export function Board({
  data,
  showIdle,
  onToggleIdle,
  extra,
}: {
  data: BoardData;
  showIdle: boolean;
  onToggleIdle: () => void;
  /** Rows shown under Needs you (the Linear and GitHub intake). */
  extra?: ReactNode;
}) {
  const desktop = useIsDesktop();
  const root = useRef<HTMLDivElement>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const shown: BoardColumn[] = showIdle ? ["needs_you", "working", "done", "idle"] : ["needs_you", "working", "done"];
  // 083 T4: Needs you is ranked (gates, questions, failed checks, PRs, the rest)
  const columns = { ...data.columns, needs_you: rankNeedsYou(data.columns.needs_you) };
  const order: Card[] = shown.flatMap((c) => columns[c]);
  // The selection is a task id: when its card leaves, nothing is selected.
  if (selected !== null && !order.some((c) => c.task_id === selected)) setSelected(null);

  const move = (delta: number) => {
    if (order.length === 0) return;
    const at = order.findIndex((c) => c.task_id === selected);
    const next = at === -1 ? 0 : (at + delta + order.length) % order.length;
    const id = order[next]!.task_id;
    setSelected(id);
    const li = root.current?.querySelector(`[data-task="${CSS.escape(id)}"]`);
    li?.scrollIntoView?.({ block: "nearest" });
    // gate: the focus moves with the selection, onto the card's primary
    // action, so Enter runs it even when a link elsewhere (the tab just
    // clicked) had the focus: the key dispatch leaves Enter on a focused
    // link or button to that element.
    li?.querySelector<HTMLElement>(".card-actions .button-primary")?.focus({ preventScroll: true });
  };
  useHotkeys(
    {
      j: () => move(1),
      k: () => move(-1),
      Enter: () => {
        if (selected === null) return;
        root.current
          ?.querySelector<HTMLElement>(`[data-task="${CSS.escape(selected)}"] .card-actions .button-primary`)
          ?.click();
      },
    },
    desktop,
    KEYS,
  );

  return (
    <div className="board" ref={root} data-layout={desktop ? "columns" : "stacked"} data-idle={showIdle || undefined}>
      {shown.map((col) => {
        const cards = columns[col];
        const count = data.counts[col];
        return (
          <section key={col} aria-label={COLUMN_NAMES[col]} className="board-column" data-column={col}>
            <h2>
              {COLUMN_NAMES[col]}
              <span className="home-count">{` · ${count}`}</span>
            </h2>
            {count === 0 && col === "needs_you" && <EmptyState title={EMPTY[col]} body="New questions and plans to approve land here." />}{/* 083 T4 */}
            {count === 0 && col !== "needs_you" && <p className="muted small">{EMPTY[col]}</p>}
            {cards.length > 0 && (
              <ul className="board-cards">
                {cards.map((card) => (
                  <li key={card.task_id} data-task={card.task_id}>
                    {col === "needs_you" && ( // 083 T4: why it is in this place in the list
                      <span className="board-kind">
                        <Badge tone={needsKind(card) === "failed" ? "danger" : "attention"}>{NEEDS_LABEL[needsKind(card)]}</Badge>
                      </span>
                    )}
                    <TaskCard
                      card={card}
                      variant="board"
                      selected={card.task_id === selected}
                      onOpen={() => setSelected(card.task_id)}
                    />
                  </li>
                ))}
              </ul>
            )}
            {col === "needs_you" && extra}
          </section>
        );
      })}
      <button type="button" className="inbox-filter board-idle-toggle" aria-pressed={showIdle} onClick={onToggleIdle}>
        Show idle
        <span className="home-count" aria-hidden="true">{` · ${data.counts.idle}`}</span>
      </button>
    </div>
  );
}
