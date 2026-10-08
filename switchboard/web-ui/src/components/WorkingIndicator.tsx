// repolish Task 20 (spec §13.4): typing bubble, "Working… n steps", "Worked for Ns".
import { useEffect, useState } from "react";
import { NamedIcon } from "./icons";

export const SILENT_AFTER_MS = 60_000;

export interface WorkingView {
  phase: "typing" | "working" | "done" | "silent";
  steps: number;
  seconds: number;
}

/** Where a turn stands. All times are epoch ms; `sentAt` is the operator's
 * send (never the page load), `toolEvents` counts only this turn's steps. */
export function workingState(
  sentAt: number,
  now: number,
  toolEvents: number,
  replyAt: number | null,
  lastEventAt: number = sentAt, // the newest tool event of this turn (safety exit)
): WorkingView {
  if (replyAt !== null) {
    return { phase: "done", steps: toolEvents, seconds: Math.max(0, Math.round((replyAt - sentAt) / 1000)) };
  }
  const seconds = Math.max(0, Math.round((now - sentAt) / 1000));
  if (now - Math.max(sentAt, lastEventAt) > SILENT_AFTER_MS) {
    return { phase: "silent", steps: toolEvents, seconds };
  }
  if (toolEvents > 0) return { phase: "working", steps: toolEvents, seconds };
  return { phase: "typing", steps: 0, seconds };
}

export function WorkingIndicator({
  sentAt,
  toolLines,
  replyAt,
  lastEventAt,
}: {
  sentAt: number;
  toolLines: string[];
  replyAt: number | null;
  lastEventAt?: number;
}) {
  const [now, setNow] = useState(() => Date.now());
  const [open, setOpen] = useState(false);
  const view = workingState(sentAt, now, toolLines.length, replyAt, lastEventAt);
  const ticking = view.phase === "typing" || view.phase === "working";
  useEffect(() => {
    if (!ticking) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [ticking]);

  const n = view.steps;
  const announce =
    view.phase === "typing"
      ? "The orchestrator is typing"
      : view.phase === "silent"
        ? "The orchestrator has not replied"
        : view.phase === "done"
          ? "The orchestrator finished working"
          : "The orchestrator is working";

  let body;
  if (view.phase === "typing") {
    body = (
      <div className="working-bubble" aria-label="The orchestrator is typing" role="img">
        <span className="working-dots" aria-hidden="true">
          <i />
          <i />
          <i />
        </span>
      </div>
    );
  } else if (view.phase === "silent") {
    body = <p className="working-quiet muted small">No reply yet</p>;
  } else {
    const label =
      view.phase === "done"
        ? `Worked for ${view.seconds}s`
        : `Working… ${n} ${n === 1 ? "step" : "steps"}`;
    body = (
      <div className={`working-steps ${view.phase}`}>
        <button
          type="button"
          className="working-head"
          aria-expanded={open}
          onClick={() => setOpen((o) => !o)}
        >
          <NamedIcon name={view.phase === "done" ? "check" : "spinner"} />
          <span>{label}</span>
          <NamedIcon name="chevron" />
        </button>
        {open && (
          <ul className="working-lines">
            {toolLines.map((line, i) => (
              <li key={i}>{line}</li>
            ))}
          </ul>
        )}
      </div>
    );
  }
  return (
    <div className="working-indicator" data-phase={view.phase}>
      {body}
      <span className="sr-only" aria-live="polite" key={view.phase}>
        {view.phase === "typing" ? "" : announce}
      </span>
    </div>
  );
}
// end repolish Task 20
