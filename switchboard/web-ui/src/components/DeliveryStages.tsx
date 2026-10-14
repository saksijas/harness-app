// P2e Task 4: a delivery's five stage cards on the task page (UI review
// §3.6–3.7). The current stage is open, the others one line each:
//   Plan   the summary list, "Read full plan ›", the gate buttons when pending;
//   Build  the run, the round, and the review notes or checks to fix;
//   Check  Core's validation results;
//   Review the findings;
//   PR     a PrRow.
// Plain words only; SHAs, digests and receipts stay in Details ("Every step").
// Agent text is React text.
import type { ReactElement } from "react";
import { Link } from "react-router";
import { useCandidates, useOutput } from "../api/queries";
import type { Candidate, Delivery, Stage, TaskDetail, Validation, Verdict } from "../api/types";
import { fullStamp, relativeTime } from "../lib/chatTime";
import { roleName } from "../lib/status";
import { PlanGateActions, planGateOf } from "./PlanGateActions";
import { PrRow, checksText, prStateOf } from "./PrRow";
import { StageCard } from "./StageCard";
import { FailedCommand, location } from "./WorkflowTimeline";

type Dict = Record<string, unknown>;
const str = (v: unknown) => (typeof v === "string" ? v : "");
const STAGES = ["plan", "build", "check", "review", "pr"] as const;

/** The newest validation and the newest accepted verdict, over all candidates. */
function latest(candidates: Candidate[]): { validation?: Validation; verdict?: Verdict } {
  const bySeq = [...candidates].sort((a, b) => b.seq - a.seq);
  let validation: Validation | undefined;
  let verdict: Verdict | undefined;
  for (const c of bySeq) {
    validation ??= c.validations[c.validations.length - 1];
    verdict ??= [...c.verdicts].reverse().find((v) => v.status === "accepted");
    if (validation && verdict) break;
  }
  return { validation, verdict };
}

function passedOf(v: Validation) {
  const receipts = v.receipts.filter((r) => r.status !== "skipped");
  const passed = receipts.filter((r) => r.status === "passed").length;
  return { passed, total: receipts.length, failed: receipts.filter((r) => r.status !== "passed") };
}

function waitingWords(state: string): string | null {
  if (state === "waiting") return "not started";
  if (state === "skipped") return "skipped";
  return null;
}

export function DeliveryStages({
  task,
  delivery,
  stage,
  phone,
}: {
  task: TaskDetail;
  delivery: Delivery;
  stage: Stage;
  /** On a phone the gate's buttons are the sticky bar, not the card. */
  phone: boolean;
}) {
  const candidates = useCandidates(delivery.id);
  const { validation, verdict } = latest(candidates.data ?? []);
  const state = (k: string) => stage.states[k] ?? "waiting";
  const open = (k: string) => stage.current === k && state(k) !== "skipped";
  const cards: Record<(typeof STAGES)[number], ReactElement> = {
    plan: <PlanCard key="plan" task={task} delivery={delivery} state={state("plan")} open={open("plan")} phone={phone} />,
    build: <BuildCard key="build" delivery={delivery} stage={stage} state={state("build")} open={open("build")} validation={validation} verdict={verdict} />,
    check: <CheckCard key="check" delivery={delivery} state={state("check")} open={open("check")} validation={validation} />,
    review: <ReviewCard key="review" delivery={delivery} state={state("review")} open={open("review")} verdict={verdict} />,
    pr: <PrCard key="pr" task={task} delivery={delivery} state={state("pr")} open={open("pr")} />,
  };
  return <div className="stage-cards">{STAGES.map((k) => cards[k])}</div>;
}

// --- Plan --------------------------------------------------------------------------

function PlanCard({
  task,
  delivery,
  state,
  open,
  phone,
}: {
  task: TaskDetail;
  delivery: Delivery;
  state: string;
  open: boolean;
  phone: boolean;
}) {
  const plan = delivery.plans.find((p) => p.id === delivery.latest_plan_id) ?? delivery.plans[delivery.plans.length - 1];
  const approved = delivery.plans.find((p) => p.id === delivery.approved_plan_id);
  const gate = planGateOf(delivery);
  const output = useOutput(delivery.id, open ? plan?.id : null);
  const criteria = (((output.data?.body ?? {}) as Dict).acceptance_criteria ?? []) as unknown[];
  let summary = waitingWords(state);
  if (gate && plan) summary = `v${plan.version ?? "?"} waiting for you`;
  else if (approved) summary = `approved v${approved.version ?? "?"}`;
  else if (state === "current") summary = "Planner is writing it";
  else if (state === "failed") summary = "failed";
  const version = plan ? `v${plan.version ?? "?"} by ${plan.author === "agent" ? "Planner" : "you"}` : null;
  return (
    <StageCard key={`plan-${open}`} stage="plan" state={state} summary={summary} open={open}>
      {plan ? (
        <>
          <p className="small muted">{version}</p>
          {plan.summary_plain && <p>{plan.summary_plain}</p>}
          {criteria.length > 0 && (
            <ol className="plan-summary" aria-label="What the plan delivers">
              {criteria.map((c, i) => (
                <li key={i}>{String(c)}</li>
              ))}
            </ol>
          )}
          <p>
            <Link to={`/tasks/${task.id}/plan`}>Read full plan ›</Link>
          </p>
        </>
      ) : (
        <p className="muted">No plan yet.</p>
      )}
      <Waiting delivery={delivery} stage="plan" />
      {gate && !phone && (
        <div className="actions" role="group" aria-label="Plan decision">
          <PlanGateActions taskId={task.id} delivery={delivery} />
        </div>
      )}
    </StageCard>
  );
}

/** The open step's reason for not moving (a capacity wait names the accounts). */
function Waiting({ delivery, stage }: { delivery: Delivery; stage: string }) {
  const step = delivery.open_step;
  if (!step || !delivery.waiting_reason) return null;
  const of: Record<string, string> = { plan: "plan", plan_gate: "plan", build: "build", freeze: "build", validate: "check", review: "review", publish: "pr" };
  if (of[step.kind] !== stage || delivery.question_id) return null;
  return <p className="small waiting">Waiting: {delivery.waiting_reason}</p>;
}

// --- Build -------------------------------------------------------------------------

function BuildCard({
  delivery,
  stage,
  state,
  open,
  validation,
  verdict,
}: {
  delivery: Delivery;
  stage: Stage;
  state: string;
  open: boolean;
  validation?: Validation;
  verdict?: Verdict;
}) {
  const builds = delivery.steps.filter((s) => s.kind === "build" && s.state !== "superseded");
  const step = builds[builds.length - 1];
  const fixing = stage.reason === "fixing_review" || stage.reason === "fixing_checks";
  const round = stage.round && stage.round_cap ? `round ${stage.round} of ${stage.round_cap}` : null;
  let summary = waitingWords(state);
  if (state === "current") {
    if (stage.reason === "fixing_review") summary = "fixing review notes";
    else if (stage.reason === "fixing_checks") summary = "fixing failed checks";
    else summary = "Builder is making the change";
  }
  else if (state === "done") summary = builds.length > 1 ? `done in ${builds.length} builds` : "done";
  else if (state === "failed") summary = "failed";
  const notes = stage.reason === "fixing_review" && verdict?.verdict === "corrections_required" ? (verdict.packets as Dict[]) : [];
  const checks = stage.reason === "fixing_checks" && validation ? passedOf(validation).failed : [];
  return (
    <StageCard key={`build-${open}`} stage="build" state={state} summary={summary} open={open} title={round && fixing ? `Build · ${round}` : "Build"}>
      {step ? (
        <p className="stage-run">
          <span>{roleName("build")}</span>
          {step.started_at && (
            <span className="muted small" title={fullStamp(step.started_at)}>
              started {relativeTime(step.started_at)}
            </span>
          )}
          {step.run_id && <Link to={`/runs/${step.run_id}`}>Open run ›</Link>}
        </p>
      ) : (
        <p className="muted">Nothing built yet.</p>
      )}
      <Waiting delivery={delivery} stage="build" />
      {notes.length > 0 && (
        <>
          <h3 className="stage-sub">Review notes to fix ({notes.length})</h3>
          <ul className="stage-notes">
            {notes.map((p, i) => (
              <li key={str(p.id) || i}>{str(p.summary_plain)}</li>
            ))}
          </ul>
        </>
      )}
      {checks.length > 0 && (
        <>
          <h3 className="stage-sub">Checks to fix ({checks.length})</h3>
          <ul className="stage-notes">
            {checks.map((r) => (
              <li key={r.seq}>{r.name}</li>
            ))}
          </ul>
        </>
      )}
    </StageCard>
  );
}

// --- Check -------------------------------------------------------------------------

function CheckCard({
  delivery,
  state,
  open,
  validation,
}: {
  delivery: Delivery;
  state: string;
  open: boolean;
  validation?: Validation;
}) {
  const counts = validation ? passedOf(validation) : null;
  let summary = waitingWords(state);
  if (state === "current") summary = "running the checks";
  else if (counts && validation?.status === "passed") summary = `${counts.passed} of ${counts.total} passed`;
  else if (counts) summary = `${counts.failed.length} failed`;
  return (
    <StageCard key={`check-${open}`} stage="check" state={state} summary={summary} open={open}>
      <Waiting delivery={delivery} stage="check" />
      {!validation && <p className="muted">No checks run yet.</p>}
      {validation && counts && (
        <>
          <p className={validation.status === "passed" ? "small ok" : "small warn"}>
            {validation.status === "passed"
              ? `All ${counts.total} checks passed.`
              : `${counts.failed.length} of ${counts.total} checks failed.`}
          </p>
          {counts.failed.map((r) => (
            <FailedCommand key={r.seq} receipt={r} />
          ))}
        </>
      )}
    </StageCard>
  );
}

// --- Review ------------------------------------------------------------------------

function ReviewCard({
  delivery,
  state,
  open,
  verdict,
}: {
  delivery: Delivery;
  state: string;
  open: boolean;
  verdict?: Verdict;
}) {
  const packets = (verdict?.packets ?? []) as Dict[];
  let summary = waitingWords(state);
  if (state === "current") summary = "Reviewer is reading the change";
  else if (verdict?.verdict === "approved") summary = "approved";
  else if (verdict) summary = `changes requested (${packets.length})`;
  return (
    <StageCard key={`review-${open}`} stage="review" state={state} summary={summary} open={open}>
      <Waiting delivery={delivery} stage="review" />
      {!verdict && <p className="muted">No review yet.</p>}
      {verdict && (
        <>
          <p>{verdict.summary_plain}</p>
          {packets.length > 0 && (
            <ul className="stage-notes" aria-label="Findings">
              {packets.map((p, i) => (
                <li key={str(p.id) || i}>
                  <p>{str(p.summary_plain)}</p>
                  {location(p) && <p className="muted small"><code>{location(p)}</code></p>}
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </StageCard>
  );
}

// --- PR ----------------------------------------------------------------------------

function PrCard({ task, delivery, state, open }: { task: TaskDetail; delivery: Delivery; state: string; open: boolean }) {
  const pr = delivery.pr;
  const watch = task.pr_watch ?? null;
  let summary = waitingWords(state) ?? "";
  if (pr) {
    const word = prStateOf({ draft: pr.draft, watch }).word;
    summary = watch ? `${word} · ${checksText(watch)}` : word;
  } else if (state === "current") summary = "opening the pull request";
  if (!pr && state === "waiting") summary = "not opened yet";
  return (
    <StageCard key={`pr-${open}`} stage="pr" state={state} summary={summary} open={open}>
      {pr ? (
        <PrRow number={pr.number} url={pr.url} title={task.title} slug={delivery.repo_slug} draft={pr.draft} watch={watch} />
      ) : (
        <p className="muted">Not opened yet.</p>
      )}
      <Waiting delivery={delivery} stage="pr" />
    </StageCard>
  );
}
