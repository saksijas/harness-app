import { type ReactNode, useEffect, useRef, useState } from "react";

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
  /** Identifies the docked decision. When it changes because the operator
   * pressed a button in this dock, focus goes to the dock region itself (never
   * to a choice button, so a stray Enter cannot approve anything). A decision
   * answered elsewhere never moves focus. */
  focusKey?: string | null;
}

export function DecisionDock({ total, children, gone, focusKey }: DecisionDockProps) {
  const root = useRef<HTMLElement>(null);
  const previous = useRef(focusKey);
  const answeredHere = useRef(false); // set when the operator pressed a button in this dock
  const [landed, setLanded] = useState(false); // the empty region has been left again
  useEffect(() => {
    if (previous.current === focusKey) return;
    previous.current = focusKey;
    const mine = answeredHere.current;
    answeredHere.current = false;
    const active = document.activeElement;
    const typing = active instanceof HTMLElement && (active.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(active.tagName));
    if (mine && !typing) root.current?.focus();
    else setLanded(true); // nobody is looking at the empty region: drop it
  }, [focusKey]);
  useEffect(() => {
    if (total > 0) setLanded(false);
  }, [total]);
  const mark = (event: { target: EventTarget }) => {
    if (event.target instanceof HTMLElement && event.target.closest("button")) answeredHere.current = true;
  };
  if (total === 0) {
    // Everything is answered: a quiet, screen-reader-only landing place for focus,
    // kept only until focus leaves it.
    if (landed) return null;
    return (
      <section
        ref={root}
        tabIndex={-1}
        className="decision-dock-empty sr-only"
        aria-label="Needs your answer"
        data-testid="decision-dock-empty"
        onBlur={() => setLanded(true)}
      >
        Nothing is waiting for you.
      </section>
    );
  }
  return (
    <section
      ref={root}
      tabIndex={-1}
      className="decision-dock"
      aria-label="Needs your answer"
      data-testid="decision-dock"
      onClickCapture={mark}
    >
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
