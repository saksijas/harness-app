// P2c Task 7: the helper agents a task asked for (a card on its page), and the
// line that says whose helper a task is. A request is a kind, a state in
// words, the reason it ended or was refused, the commit it saw and a link to
// its child task. The agent's brief and the helper's result are text an agent
// wrote: they stay folded until asked for and show as plain text in a code
// block, never Markdown or HTML.
import { useState } from "react";
import { Link } from "react-router";
import { useHelperText } from "../api/queries";
import type { HelperOf, HelperRow } from "../api/types";
import { fullStamp, relativeTime } from "../lib/chatTime";
import { pillOf, type Status } from "../lib/status";
import { ErrorNotice } from "./Notice";
import { Fold } from "./StageCard";
import { StatusPill } from "./StatusPill";
import { Skeleton } from "./Skeleton";

const KIND_WORDS: Record<string, string> = {
  review: "Review helper",
  research: "Research helper",
  test: "Test run",
  implement: "Separate task",
};

const STATE: Record<string, { word: string; status: Status }> = {
  requested: { word: "Starting", status: "starting" },
  waiting_capacity: { word: "Waiting for a free account", status: "waiting" },
  running: { word: "Working", status: "working" },
  done: { word: "Done", status: "done" },
  failed: { word: "Failed", status: "failed" },
  timed_out: { word: "Timed out", status: "failed" },
  refused: { word: "Not started", status: "cancelled" },
  proposed: { word: "Waiting for you", status: "needs_you" },
  started: { word: "Started", status: "working" },
  dismissed: { word: "Dismissed", status: "cancelled" },
};

const REASONS: Record<string, string> = {
  limit: "This task already used its helpers.",
  disabled: "Helpers are turned off.",
  nested: "A helper cannot ask for helpers.",
  no_parent: "The task that asked is gone.",
  parent_budget: "The task was at its budget cap.",
  no_commit: "There was nothing committed yet for it to see.",
  no_capacity: "No account was free in time.",
  start_failed: "It could not be started.",
  parent_stopped: "The task that asked was stopped.",
  parent_failed: "The task that asked failed.",
  unavailable: "Helpers are not available.",
  not_proposed: "It could not be proposed.",
  interrupted: "Switchboard restarted while it ran.",
  checks_failed_to_run: "The checks could not run.",
  timeout: "It ran out of time.",
  stopped: "It was stopped.",
  operator: "You dismissed it.",
  draft_closed: "Its draft was closed.",
};

// 028 Task 4: a test run's failed required checks, by class (in this order)
const CLASS_WORDS: [string, string][] = [
  ["regression", "Regressions"],
  ["inherited", "Inherited"],
  ["flaky", "Flaky"],
  ["broken", "Broken command"],
  ["unclassified", "Unclassified"],
];

/** "Inherited: 2 · Flaky: 1": the non-zero counts; "" when there are none. */
export function classesLine(classes: Record<string, number> | null | undefined): string {
  if (!classes) return "";
  return CLASS_WORDS.filter(([k]) => (classes[k] ?? 0) > 0)
    .map(([k, word]) => `${word}: ${classes[k]}`)
    .join(" · ");
}
// end 028 Task 4

export const kindWord = (kind: string): string => KIND_WORDS[kind] ?? "Helper";

/** The reason in words; one this build does not know reads as its own text. */
export function reasonWord(reason: string): string {
  return REASONS[reason] ?? `Ended: ${reason.replaceAll("_", " ")}.`;
}

function stateOf(state: string): { word: string; status: Status } {
  return STATE[state] ?? { word: state.replaceAll("_", " "), status: "waiting" };
}

/** "Helper of <parent>" on a helper's own task page. */
export function HelperOfLine({ of }: { of: HelperOf }) {
  return (
    <p className="helper-of muted" data-testid="helper-of">
      {of.kind === "implement" ? "Proposed by " : `${kindWord(of.kind)} of `}
      <Link to={`/tasks/${of.parent_id}`}>{of.parent_title}</Link>
    </p>
  );
}

/** The brief and the result as the agents wrote them: plain text in code blocks. */
function HelperText({ id }: { id: string }) {
  const text = useHelperText(id, true);
  if (text.isPending) return <Skeleton className="helper-text-skeleton" label="Loading the text" />;
  if (text.isError) return <ErrorNotice error={text.error} onRetry={() => void text.refetch()} />;
  return (
    <div className="helper-texts">
      <h4>Brief, as the agent wrote it</h4>
      <pre className="helper-text">
        <code>{text.data.brief}</code>
      </pre>
      <h4>Result, as the helper wrote it</h4>
      {text.data.result === null ? (
        <p className="muted small">No result.</p>
      ) : (
        <pre className="helper-text">
          <code>{text.data.result}</code>
        </pre>
      )}
    </div>
  );
}

function HelperItem({ helper }: { helper: HelperRow }) {
  const [shown, setShown] = useState(false);
  const { word, status } = stateOf(helper.state);
  const title = kindWord(helper.kind);
  return (
    <li className="helper-item" data-helper={helper.id} data-state={helper.state}>
      <div className="row helper-head">
        <strong>{title}</strong>
        <StatusPill status={{ ...pillOf(status), word }} />
        <span className="muted small" title={fullStamp(helper.created_at)}>
          {relativeTime(helper.created_at)}
        </span>
      </div>
      {helper.reason && <p className="small helper-reason">{reasonWord(helper.reason)}</p>}
      {classesLine(helper.classes) && (
        <p className="small helper-classes" data-testid="helper-classes">
          {classesLine(helper.classes)}
        </p>
      )}
      <p className="muted small helper-facts">
        {helper.seen_sha7 && (
          <>
            It saw commit <code>{helper.seen_sha7}</code>.{" "}
          </>
        )}
        {helper.child_task_id && (
          <Link to={`/tasks/${helper.child_task_id}`} aria-label={`Open ${title.toLowerCase()}`}>
            Open its task ›
          </Link>
        )}
      </p>
      <button
        type="button"
        className="helper-toggle"
        aria-expanded={shown}
        onClick={() => setShown((s) => !s)}
      >
        {shown ? "Hide brief and result" : "Show brief and result"}
      </button>
      {shown && <HelperText id={helper.id} />}
    </li>
  );
}

/** Nothing renders while the task asked for no helper. */
export function HelpersList({ helpers }: { helpers: HelperRow[] }) {
  if (helpers.length === 0) return null;
  const open = helpers.filter((h) => ["requested", "waiting_capacity", "running"].includes(h.state)).length;
  const summary = open > 0 ? `${helpers.length} asked · ${open} working` : `${helpers.length} asked`;
  return (
    <Fold title="Helpers" summary={summary} open className="card helpers" testId="helpers">
      <ul className="helper-list" aria-label="Helpers">
        {helpers.map((h) => (
          <HelperItem key={h.id} helper={h} />
        ))}
      </ul>
    </Fold>
  );
}
