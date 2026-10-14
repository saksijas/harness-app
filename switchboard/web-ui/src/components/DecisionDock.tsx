import type { ReactNode } from "react";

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
}

export function DecisionDock({ total, children, gone }: DecisionDockProps) {
  return (
    <section className="decision-dock" aria-label="Needs your answer" data-testid="decision-dock">
      <p className="dock-count small" data-testid="dock-count">
        {total > 0 ? `1 of ${total}` : ""}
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
