import { type ReactNode, useEffect, useRef, useState } from "react";
import { ChevronDownIcon } from "./icons"; // Pair Task 26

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
  // Pair Task 26: which of the open decisions this is (1-based) and the
  // previous/next arrows; without `onStep` the dock is "1 of N" only.
  position?: number;
  onStep?: (delta: -1 | 1) => void;
  // end Pair Task 26
}

export function DecisionDock({ total, children, gone, focusKey, position = 1, onStep }: DecisionDockProps) {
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
    // (opening or closing a compact row answers nothing)
    if (event.target instanceof HTMLElement && event.target.closest("button:not(.compact-toggle)")) answeredHere.current = true;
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
      className={`decision-dock${onStep ? " dock-row" : ""}`} // Pair Task 26: dock-row
      aria-label="Needs your answer"
      data-testid="decision-dock"
      onClickCapture={mark}
    >
      <p className="dock-count small" data-testid="dock-count" role="status" aria-live="polite">
        {`${position} of ${total}`}
        {/* Pair Task 26 fix 2: with the one-row dock the words give their room to the command */}
        <span className={onStep ? "sr-only" : "muted"}> {total === 1 || onStep ? "waiting for you" : "waiting for you, oldest first"}</span>
      </p>
      {/* Pair Task 26 */}
      {onStep && total > 1 && (
        <span className="dock-steps">
          <button type="button" className="ghost" aria-label="Previous decision" onClick={() => onStep(-1)}>
            <span className="dock-chevron prev" aria-hidden="true">
              <ChevronDownIcon size={16} />
            </span>
          </button>
          <button type="button" className="ghost" aria-label="Next decision" onClick={() => onStep(1)}>
            <span className="dock-chevron next" aria-hidden="true">
              <ChevronDownIcon size={16} />
            </span>
          </button>
        </span>
      )}
      {/* end Pair Task 26 */}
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
      Needs you · in the box below
    </p>
  );
}
