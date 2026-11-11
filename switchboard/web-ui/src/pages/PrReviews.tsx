// 077 Task 11: Agents → PR reviews. The Slack-triggered PR reviewer's requests,
// newest first: the PR, who asked, a state pill, the review's status, findings
// (blocking in bold), the accounts the model calls ran on, and a link to the
// posted review. Read-only. When pr-review.yaml is missing the page says it is
// not set up; when it exists the list is shown whatever the reviewer's state (a
// CLI dry run is listed while the reviewer is off), under a line with the
// daemon's real state: "Slack: connected / disconnected · last event …" and
// "Reviewer: running / off" (077 F2/F14). The state filter is kept in the URL.
import { useSearchParams } from "react-router";
import { type PrReview, type PrReviews as PrReviewsData, usePrReviews } from "../api/prReviews";
import { Badge, Board, EmptyState, StatCard, type Tone } from "../components/ui"; // 083 T5
import { ErrorNotice } from "../components/Notice";
import { ListSkeleton } from "../components/Skeleton";
import { ago } from "../lib/format";

const STATES = ["received", "reviewing", "posted", "dry_run", "blocked", "failed", "refused", "duplicate"] as const;

const STATE_TONE: Record<string, Tone> = {
  posted: "success",
  reviewing: "working",
  received: "working",
  blocked: "attention",
  dry_run: "attention",
  failed: "danger",
  refused: "danger",
  duplicate: "neutral",
};

function ReviewRow({ r }: { r: PrReview }) {
  return (
    <li className="pr-rev-row">
      <span className="pr-review-pr">
        {r.repo}#{r.pr_number}
      </span>
      <Badge tone={STATE_TONE[r.state] ?? "neutral"}>
        <span data-state={r.state}>{r.state.replace("_", " ")}</span>
      </Badge>
      {r.status && <span className="pr-review-status small">{r.status}</span>}
      <span className="pr-review-findings small">
        {r.findings} {r.findings === 1 ? "finding" : "findings"}
        {r.blocking > 0 && <strong> · {r.blocking} blocking</strong>}
      </span>
      <span className="pr-review-accounts" aria-label="Accounts">
        {r.accounts.map((a) => (
          <Badge key={a} tone="neutral">
            {a}
          </Badge>
        ))}
      </span>
      <span className="pr-review-meta muted small">
        {[r.requester_name, r.profile_id, ago(r.created_at)].filter(Boolean).join(" · ")}
        {r.review_url && (
          <>
            {" · "}
            <a href={r.review_url} target="_blank" rel="noreferrer">
              review
            </a>
          </>
        )}
      </span>
      {r.detail && <span className="pr-review-detail muted small">{r.detail}</span>}
    </li>
  );
}

function ServiceState({ service }: { service: PrReviewsData["service"] }) {
  return (
    <p className="pr-review-service muted small" aria-label="Reviewer state">
      <span>
        Slack: {service.connected ? "connected" : "disconnected"}
        {service.last_event_at ? ` · last event ${ago(service.last_event_at)}` : ""}
      </span>
      {" · "}
      <span>{service.running ? "Reviewer: running" : "Reviewer: off"}</span>
    </p>
  );
}

export function PrReviews() {
  const [params, setParams] = useSearchParams();
  const state = params.get("state") ?? "";
  const view = usePrReviews(state);
  const items = view.data?.items ?? [];
  const blocking = items.reduce((n, r) => n + r.blocking, 0);
  const failed = items.filter((r) => r.state === "failed" || r.state === "refused").length;
  const pick = (s: string) => setParams(s ? { state: s } : {}, { replace: true });
  return (
    <div className="agents-page pr-reviews-page">
      <header className="page-head">
        <h1>PR reviews</h1>
      </header>
      {view.isError && <ErrorNotice error={view.error} onRetry={() => void view.refetch()} />}
      {view.isPending && <ListSkeleton rows={4} />}
      {view.data && !view.data.configured && (
        <EmptyState
          title="PR review from Slack is not set up"
          body={
            <>
              Copy config.example/pr-review.yaml to pr-review.yaml in the config directory and set enabled: true (README: "PR
              review from Slack").
            </>
          }
        />
      )}
      {view.data?.configured && (
        <>
          <ServiceState service={view.data.service} />
          <Board min={2}>
            <StatCard label="Reviews" value={view.data.items.length} hint={state ? state.replace("_", " ") : "all states"} />
            <StatCard label="Posted" tone="success" value={view.data.items.filter((r) => r.state === "posted").length} />
            <StatCard label="Blocking findings" tone={blocking > 0 ? "attention" : "neutral"} value={blocking} />
            <StatCard label="Failed" tone={failed > 0 ? "danger" : "neutral"} value={failed} />
          </Board>
          <div className="tasks-filters" role="group" aria-label="State">
            <button type="button" className="inbox-filter" aria-pressed={state === ""} onClick={() => pick("")}>
              All
            </button>
            {STATES.map((s) => (
              <button key={s} type="button" className="inbox-filter" aria-pressed={state === s} onClick={() => pick(s)}>
                {s.replace("_", " ")}
              </button>
            ))}
          </div>
          {view.data.items.length === 0 ? (
            <EmptyState title="No PR reviews yet" body="Mention the bot with a PR link in an allowed Slack channel." />
          ) : (
            <ul className="pr-review-list" aria-label="PR reviews">
              {view.data.items.map((r) => (
                <ReviewRow key={r.id} r={r} />
              ))}
            </ul>
          )}
        </>
      )}
    </div>
  );
}
