import { type ReactNode, useEffect, useRef } from "react";

/** The decision dock (P2e Task 6): the oldest open decision, pinned above the
 * composer (Chat) or the steer box (RunDetail), with a "1 of N" counter.
 * The full card also stays in the thread as history once it is answered. */
export interface DecisionDockProps {
  /** How many decisions are open in all; the dock shows the first of them. */
  total: number;
  /** The docked decision card. Ignored when `gone` is set. */
  children?: ReactNode;
  /** The run behind the decision is gone: say so, with no buttons. */
  gone?: string;
  /** Identifies the docked decision. When it changes (an answer moved the
   * dock on) focus goes to the new card's first button, or to the dock
   * itself when nothing is left. */
  focusKey?: string | null;
}

export function DecisionDock({ total, children, gone, focusKey }: DecisionDockProps) {
  const root = useRef<HTMLElement>(null);
  const first = useRef(true);
  useEffect(() => {
    if (first.current) {
      first.current = false;
      return;
    }
    const button = root.current?.querySelector<HTMLElement>("button:not([disabled])");
    (button ?? root.current)?.focus();
  }, [focusKey]);
  if (total === 0) {
    // Everything is answered: keep a quiet, screen-reader-only landing place for focus.
    return (
      <section ref={root} tabIndex={-1} className="decision-dock-empty sr-only" aria-label="Needs your answer" data-testid="decision-dock-empty">
        Nothing is waiting for you.
      </section>
    );
  }
  return (
    <section ref={root} tabIndex={-1} className="decision-dock" aria-label="Needs your answer" data-testid="decision-dock">
      <p className="dock-count small" data-testid="dock-count" role="status" aria-live="polite">
        {`1 of ${total}`}
        <span className="muted"> {total === 1 ? "waiting for you" : "waiting for you, oldest first"}</span>
      </p>
      {gone ? (
        <p className="dock-gone" role="status">
          {gone}
        </p>
      ) : (
        children
      )}
    </section>
  );
}

/** The thread's stand-in for the card that is docked below. */
export function DockedNote() {
  return (
    <p className="muted small dock-note" role="note">
      Waiting for you in the box below.
    </p>
  );
}
