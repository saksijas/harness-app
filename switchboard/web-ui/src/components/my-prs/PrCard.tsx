// 090 Task 7: one open PR on the My PRs page: its number (a link), title, the
// kind, review, CI and base chips, its action (Run on changes requested, Ping
// on review needed) and one status line (the agent on it, the re-request, the
// pings). A Run's task is shown from the server's card; the click also keeps it
// locally so the link shows before the next read.
import { useState } from "react";
import { Link } from "react-router";
import { toast } from "sonner";
import { type PrCard as Card, runPr, useRerequest } from "../../api/myPrs";
import { relativeTime } from "../../lib/chatTime";
import { ErrorNotice, plainError } from "../Notice";
import { Badge, Button, Tile, type Tone } from "../ui";
import { PingDialog } from "./PingDialog";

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

  const lines: React.ReactNode[] = [];
  if (taskId) {
    lines.push(
      <span key="task">
        Agent on it: <TaskLink id={taskId} />
        {!started && card.task_status ? ` (${card.task_status})` : ""}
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
  } else if (rr?.state === "no_push") lines.push(<span key="rr">Agent finished without pushing</span>);
  else if (rr?.state === "skipped") lines.push(<span key="rr">Review was not re-requested</span>);
  else if (rr?.state === "failed")
    lines.push(<span key="rr">Could not re-request review{rr.error ? `: ${rr.error}` : ""}</span>);
  const pings = card.pings ?? [];
  if (pings.length) {
    lines.push(
      <span key="pings">
        {pings.map((p, i) => (
          <span key={p.slack_user_id}>
            {i > 0 && "; "}
            {p.ok ? "Pinged" : "Ping failed for"} {p.name} {relativeTime(p.at)}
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
            {card.bucket === "changes_requested" && (
              <Button loading={busy} onClick={() => void run()}>
                Run
              </Button>
            )}
            {card.bucket === "review_needed" && (
              <Button disabled={pingOff !== null} title={pingOff ?? undefined} onClick={() => setPinging(true)}>
                Ping
              </Button>
            )}
            {rr?.state === "failed" && (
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
          <p role="alert" className="my-pr-line">
            {refused.reason}
            {refused.task_id && (
              <>
                {" "}
                <TaskLink id={refused.task_id} />
              </>
            )}
          </p>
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
