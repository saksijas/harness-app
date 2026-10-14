// P2e Task 4: one stage of a task's pipeline as a card (UI review §3.6–3.7).
// The current stage is open; the others are one line each and open on tap.
// `Fold` is the same disclosure for the Details panel's folded parts: a real
// button with aria-expanded, never a <details>.
import { type ReactNode, useId, useState } from "react";
import { NamedIcon } from "./icons";

// A fold with a `memory` key stays as it was left for the session (a remount,
// a phone sheet becoming the desktop column, coming back to the page).
const remembered = new Map<string, boolean>();

export function Fold({
  title,
  summary,
  open: initiallyOpen = false,
  level = 2,
  memory,
  className,
  testId,
  attrs,
  children,
}: {
  title: string;
  summary?: ReactNode;
  open?: boolean;
  level?: 2 | 3 | 4;
  memory?: string;
  className?: string;
  testId?: string;
  attrs?: Record<string, string>;
  children: ReactNode;
}) {
  const [open, setOpenState] = useState(() => (memory && remembered.has(memory) ? remembered.get(memory)! : initiallyOpen));
  const setOpen = (next: (o: boolean) => boolean) =>
    setOpenState((o) => {
      const v = next(o);
      if (memory) remembered.set(memory, v);
      return v;
    });
  const id = useId();
  const Heading = (["h2", "h3", "h4"] as const)[level - 2]!;
  return (
    <section
      className={["fold", className].filter(Boolean).join(" ")}
      aria-labelledby={`${id}-h`}
      data-testid={testId}
      data-open={open}
      {...attrs}
    >
      <Heading id={`${id}-h`} className="fold-heading">
        <button
          type="button"
          className="fold-toggle"
          aria-expanded={open}
          aria-controls={open ? `${id}-b` : undefined}
          onClick={() => setOpen((o) => !o)}
        >
          <NamedIcon name="chevron" size={16} />
          <span className="fold-title">{title}</span>
          {summary && <span className="fold-summary">{summary}</span>}
        </button>
      </Heading>
      {open && (
        <div id={`${id}-b`} className="fold-body">
          {children}
        </div>
      )}
    </section>
  );
}

const NAMES: Record<string, string> = { plan: "Plan", build: "Build", check: "Check", review: "Review", pr: "PR" };

export function stageName(stage: string): string {
  if (stage.startsWith("pr:")) return `PR #${stage.slice(3)}`;
  if (stage === "stack") return "Whole stack";
  return NAMES[stage] ?? stage;
}

export function StageCard({
  stage,
  state,
  summary,
  open = false,
  title,
  children,
}: {
  stage: string;
  /** The stepper's state: done, current, waiting, failed, skipped. */
  state: string;
  summary?: ReactNode;
  open?: boolean;
  title?: string;
  children: ReactNode;
}) {
  return (
    <Fold
      title={title ?? stageName(stage)}
      summary={summary}
      open={open}
      className={`card stage-card step-${state}`}
      testId={`stage-${stage}`}
      attrs={{ "data-stage": stage, "data-state": state }}
    >
      {children}
    </Fold>
  );
}
