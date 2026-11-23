// 090 Task 7: one open PR on the My PRs page: its number (a link), title, the
// kind, review, CI and base chips, its action (Run on changes requested, Ping
// on review needed) and one status line (the agent on it, the re-request, the
// pings). A Run's task is shown from the server's card; the click also keeps it
// locally so the link shows before the next read. No Run while an agent is on
// it or while the reviewers were asked again and have not answered.
import { useState } from "react";
import { Link } from "react-router";
import { toast } from "sonner";
import { type PrCard as Card, runPr, useRerequest } from "../../api/myPrs";
import { relativeTime } from "../../lib/chatTime";
import { pillOfStep } from "../../lib/status";
import { ErrorNotice, Notice, plainError } from "../Notice";
import { StatusPill } from "../StatusPill";
import { Badge, Button, Tile, type Tone } from "../ui";
import { PingDialog } from "./PingDialog";

const TERMINAL = new Set(["done", "cancelled", "failed"]);
// 090 final fix: a task's status (draft, queued, active, done, cancelled,
// failed) as the step word the pill knows ("pending" is the plain Waiting pill;
// "waiting" would read Needs you)
const STEP: Record<string, string> = { done: "succeeded", active: "running", queued: "pending", draft: "pending" };
/** A task's status as the one pill (icon plus word). */
const taskPill = (status: string) => pillOfStep(STEP[status] ?? status);

/** The reviewers were asked again after the newest review asking for changes:
 * GitHub still says Changes requested, but a Run now would redo addressed
 * feedback (the server refuses it too). */
function waitingOnReviewers(card: Card): boolean {
  const rr = card.rerequest;
  if (rr?.state !== "done" || !rr.at) return false;
  if (!card.changes_at) return true;
  // an unparsable time compares false and shows Run; the server still refuses it
  return Date.parse(rr.at) > Date.parse(card.changes_at);
}
// end 090 final fix

const KIND: Record<Card["kind"], [Tone, string]> = {
  code: ["neutral", "Code"],
  spec: ["info", "Spec or plan"],
  docs: ["neutral", "Docs only"],
};
const REVIEW: Record<string, [Tone, string]> = {
  changes_requested: ["danger", "Changes requested"],
  approved: ["success", "Approved"],
  review_needed: ["attention", "Review needed"],
  none: ["neutral", "No review"],
};
const CI: Record<string, [Tone, string]> = {
  green: ["success", "CI green"],
  failing: ["danger", "CI failing"],
  running: ["working", "CI running"],
  not_run: ["neutral", "CI not run"],
};

function baseChip(merge: string): [Tone, string] {
  if (merge.startsWith("stacked:")) return ["info", `Stacked on ${merge.slice("stacked:".length)}`];
  if (merge === "conflicts") return ["danger", "Conflicts"];
  if (merge === "behind") return ["attention", "Behind main"];
  return ["success", "Mergeable"];
}

function TaskLink({ id }: { id: string }) {
  return <Link to={`/tasks/${id}`}>{id}</Link>;
}

export function PrCard({ card, pingOff }: { card: Card; pingOff: string | null }) {
  const [started, setStarted] = useState<{ task_id: string } | null>(null);
  const [refused, setRefused] = useState<{ reason: string; task_id: string | null } | null>(null);
  const [busy, setBusy] = useState(false);
  const [pinging, setPinging] = useState(false);
  const rerequest = useRerequest();

  async function run() {
    setBusy(true);
    setRefused(null);
    try {
      const a = await runPr(card.number);
      if (a.ok) setStarted({ task_id: a.task_id });
      else setRefused({ reason: a.reason, task_id: a.task_id });
    } catch (e) {
      setRefused({ reason: plainError(e), task_id: null });
    } finally {
      setBusy(false);
    }
  }

  const [reviewTone, reviewWord] = REVIEW[card.review] ?? ["neutral", card.review];
  const [ciTone, ciWord] = CI[card.ci] ?? ["neutral", card.ci];
  const [baseTone, baseWord] = baseChip(card.merge);
  const [kindTone, kindWord] = KIND[card.kind];
  const taskId = started?.task_id ?? card.task_id ?? null;
  const rr = card.rerequest;
  // an open task already continues this PR: no second Run, the link is the action
  const agentOnIt = taskId !== null && (started !== null || !TERMINAL.has(card.task_status ?? ""));
  // 090 final fix: a stopped agent's Run is not re-requested by itself
  const stopped = rr?.state === "skipped" && card.task_status === "cancelled";
  const canRun = !agentOnIt && !waitingOnReviewers(card);
  // end 090 final fix

  const lines: React.ReactNode[] = [];
  if (taskId) {
    lines.push(
      <span key="task">
        {agentOnIt ? "Agent on it:" : "Last run:"} <TaskLink id={taskId} />{" "}
        <StatusPill status={taskPill(started ? "running" : (card.task_status ?? "running"))} />
      </span>,
    );
  }
  if (rr?.state === "done") {
    lines.push(
      <span key="rr">
        Review re-requested from {rr.logins.join(", ")}
        {rr.at ? ` ${relativeTime(rr.at)}` : ""}
      </span>,
    );
  } else if (rr?.state === "no_push") lines.push(
      <Badge key="rr" tone="attention">
        Agent finished without pushing
      </Badge>,
    );
  else if (stopped)
    lines.push(
      <Badge key="rr" tone="attention">
        Agent stopped; review not re-requested
      </Badge>,
    );
  else if (rr?.state === "skipped") lines.push(<span key="rr">Review was not re-requested</span>);
  else if (rr?.state === "failed")
    lines.push(
      <Badge key="rr" tone="danger">
        Could not re-request review{rr.error ? `: ${rr.error}` : ""}
      </Badge>,
    );
  const pings = card.pings ?? [];
  if (pings.length) {
    lines.push(
      <span key="pings">
        {pings.map((p, i) => (
          <span key={p.slack_user_id}>
            {i > 0 && "; "}
            {p.ok ? (
              `Pinged ${p.name} ${relativeTime(p.at)}`
            ) : (
              <Badge tone="danger">{`Ping failed for ${p.name} ${relativeTime(p.at)}`}</Badge>
            )}
          </span>
        ))}
      </span>,
    );
  }

  return (
    <Tile className="my-pr">
      <article aria-label={`PR #${card.number}`} className="my-pr-body">
        <h3 className="my-pr-title">
          <a href={card.url} target="_blank" rel="noreferrer noopener" className="my-pr-num">
            #{card.number}
          </a>{" "}
          <span>{card.title}</span>
        </h3>
        <div className="my-pr-chips">
          <Badge tone={kindTone}>{kindWord}</Badge>
          <Badge tone={reviewTone}>{reviewWord}</Badge>
          <Badge tone={ciTone}>{ciWord}</Badge>
          <Badge tone={baseTone}>{baseWord}</Badge>
        </div>
        {(card.bucket === "changes_requested" || card.bucket === "review_needed") && (
          <div className="my-pr-actions">
            {card.bucket === "changes_requested" && canRun && (
              <Button loading={busy} onClick={() => void run()}>
                Run
              </Button>
            )}
            {card.bucket === "review_needed" && (
              <Button disabled={pingOff !== null} title={pingOff ?? undefined} onClick={() => setPinging(true)}>
                Ping
              </Button>
            )}
            {(rr?.state === "failed" || stopped) && (
              <Button
                loading={rerequest.isPending}
                onClick={() =>
                  rerequest.mutate(card.number, { onSuccess: () => toast.success("Review requested again.") })
                }
              >
                Re-request review
              </Button>
            )}
          </div>
        )}
        {refused && (
          <Notice tone="warning">
            {refused.reason}
            {refused.task_id && (
              <>
                {" "}
                <TaskLink id={refused.task_id} />
              </>
            )}
          </Notice>
        )}
        {rerequest.isError && <ErrorNotice error={rerequest.error} />}
        {lines.length > 0 && (
          <p className="my-pr-line muted small">
            {lines.map((l, i) => (
              <span key={i}>
                {i > 0 && " · "}
                {l}
              </span>
            ))}
          </p>
        )}
      </article>
      {pinging && <PingDialog card={card} onClose={() => setPinging(false)} />}
    </Tile>
  );
}
