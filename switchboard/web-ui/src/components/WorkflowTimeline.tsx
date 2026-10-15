import { Link } from "react-router";
import { useCandidates, useOutput, usePublication } from "../api/queries";
import type {
  Candidate,
  Delivery,
  PublicationOp,
  Receipt,
  Step,
  TaskDetail,
  Validation,
  Verdict,
} from "../api/types";
import { ExecutorChip } from "./ExecutorChip"; // M5 Task 11
import { GraphPanel } from "./GraphPanel"; // M5 Task 11
import { PrLink } from "./PrLink";
import { QuestionCard } from "./QuestionCard";
import { StatusPill } from "./StatusPill"; // P2e Task 3
import { pillOfStep, statusOfTask } from "../lib/status"; // P2e Task 3
import { ErrorNotice } from "./Notice";
import { Fold } from "./StageCard"; // P2e Task 4

type Dict = Record<string, unknown>;

const short = (sha: string | null | undefined) => (sha ? sha.slice(0, 7) : "?");
const str = (v: unknown) => (typeof v === "string" ? v : "");
const num = (v: unknown) => (typeof v === "number" ? v : null);

/** `sha256:abcdef123456…` → `abcdef123456`. */
function digest(d: string | null | undefined): string {
  return d ? d.replace(/^sha256:/, "").slice(0, 12) : "";
}

/** What each phase is called on the rail, oldest first: Brief → Plan vN →
 * Plan approval → Build #k → Candidate cN → Validation of cN → Review rK →
 * … → Publish → PR #n. Derived from the steps alone, so the order is the
 * workflow's own. */
function titles(delivery: Delivery, byId: Map<string, Candidate>): Map<string, string> {
  const out = new Map<string, string>();
  let builds = 0;
  let corrections = 0;
  let reviews = 0;
  for (const s of delivery.steps) {
    const cand = s.candidate_id ? byId.get(s.candidate_id) : undefined;
    const c = cand ? `c${cand.seq}` : null;
    switch (s.kind) {
      case "plan": {
        const plan = delivery.plans.find((p) => p.id === s.output_id);
        out.set(s.id, plan?.version != null ? `Plan v${plan.version}` : "Plan");
        break;
      }
      case "plan_gate":
        out.set(s.id, "Plan approval");
        break;
      case "build": {
        builds += 1;
        let purpose = "";
        if (s.purpose === "correction") purpose = ` (correction ${++corrections})`;
        else if (s.purpose !== "initial") purpose = ` (${s.purpose})`;
        out.set(s.id, `Build #${builds}${purpose}`);
        break;
      }
      case "freeze":
        out.set(s.id, c ? `Candidate ${c}` : "Freeze");
        break;
      case "validate":
        out.set(s.id, c ? `Validation of ${c}` : "Validation");
        break;
      case "review":
        reviews += 1;
        out.set(s.id, `Review r${reviews}`);
        break;
      case "publish":
        out.set(s.id, "Publish");
        break;
      default:
        out.set(s.id, s.kind);
    }
  }
  return out;
}

/** The validation a validate step ran: the n-th validate step on a candidate
 * ran its n-th attempt. */
function validationsByStep(delivery: Delivery, byId: Map<string, Candidate>) {
  const seen = new Map<string, number>();
  const out = new Map<string, Validation>();
  for (const s of delivery.steps) {
    if (s.kind !== "validate" || !s.candidate_id) continue;
    const n = seen.get(s.candidate_id) ?? 0;
    seen.set(s.candidate_id, n + 1);
    const v = byId.get(s.candidate_id)?.validations[n];
    if (v) out.set(s.id, v);
  }
  return out;
}

/** One delivery, oldest phase first. The open step says why it waits (its
 * live activity is the task page's "Latest activity"). Agent text is React
 * text only. P2e Task 4: on the task page it is the Details panel's engineer
 * record: `inDetails` makes its heading an h3, folds the steps ("Every
 * step") and leaves the pending questions to the page's main column. */
export function WorkflowTimeline({
  task,
  delivery,
  inDetails = false,
}: {
  task: TaskDetail;
  delivery: Delivery;
  inDetails?: boolean;
}) {
  const candidates = useCandidates(delivery.id);
  const byId = new Map((candidates.data ?? []).map((c) => [c.id, c]));
  const names = titles(delivery, byId);
  const validations = validationsByStep(delivery, byId);
  const planUrl = `/tasks/${task.id}/plan`;
  // P2e Task 4: on the task page a pending question is answered in the main column
  const others = inDetails ? delivery.questions.filter((q) => q.status !== "pending") : delivery.questions;
  const Heading = inDetails ? "h3" : "h2"; // P2e Task 4

  return (
    <section aria-labelledby="delivery-heading" className="timeline">
      <Heading id="delivery-heading">
        Delivery <StatusPill status={statusOfTask(task)} /> {/* P2e Task 3 */}
      </Heading>
      {/* repolish Task 7 (C29): the branch is Details */}
      <p className="muted small">
        cycle {delivery.cycles_used} of {delivery.cycle_cap}
      </p>
      {inDetails ? (
        // P2e Task 4: already in Details; no disclosure inside it
        <p className="muted small">
          <code>{delivery.branch}</code> → <code>{delivery.repo_slug}</code> {delivery.base_ref}
        </p>
      ) : (
        <details className="delivery-details">
          <summary className="small">Details</summary>
          <p className="muted small">
            <code>{delivery.branch}</code> → <code>{delivery.repo_slug}</code> {delivery.base_ref}
          </p>
        </details>
      )}
      {/* end repolish Task 7 */}
      {/* P2e Task 4: on the task page the current stage's card says it (written once) */}
      {!inDetails && delivery.open_step && delivery.waiting_reason && (
        <p className="waiting">Waiting: {delivery.waiting_reason}</p>
      )}
      {/* M5 Task 11: the executor, and its graph (collapsed, LangGraph only) */}
      {delivery.executor && (
        <p className="small executor-line">
          <ExecutorChip executor={delivery.executor} />
        </p>
      )}
      <GraphPanel workflowId={delivery.id} executor={delivery.executor} />
      {/* end M5 Task 11 */}
      {candidates.isError && <ErrorNotice error={candidates.error} onRetry={() => void candidates.refetch()} />}
      {inDetails ? (
        <Fold title="Every step" level={4} memory={`every-step:${task.id}`} className="every-step">
          <Steps {...{ task, delivery, names, validations, byId, planUrl, others }} />
        </Fold>
      ) : (
        <Steps {...{ task, delivery, names, validations, byId, planUrl, others }} />
      )}
    </section>
  );
}


/** The rail of phases and the questions under it (P2e Task 4: split out so the
 * task page can fold it). */
function Steps({
  task,
  delivery,
  names,
  validations,
  byId,
  planUrl,
  others,
}: {
  task: TaskDetail;
  delivery: Delivery;
  names: Map<string, string>;
  validations: Map<string, Validation>;
  byId: Map<string, Candidate>;
  planUrl: string;
  others: Delivery["questions"];
}) {
  return (
    <>
      <ol className="rail" aria-label="Delivery phases">
        <li className="phase phase-brief">
          <h4>Brief</h4>
          <p className="muted small">
            {delivery.source ?? "form"}
            {delivery.admitted_by && ` · admitted by ${delivery.admitted_by}`}
            {delivery.admitted_via && ` via ${delivery.admitted_via}`}
          </p>
          {task.body && (
            <details>
              <summary>The brief</summary>
              <pre className="input">{task.body}</pre>
            </details>
          )}
        </li>
        {delivery.steps.map((s) => (
          <li key={s.id} className={`phase phase-${s.kind} state-${s.state}`}>
            <h4>{names.get(s.id)}</h4>
            <p className="muted small">
              <StatusPill status={pillOfStep(s.state)} /> {/* P2e Task 3 */}
              {s.run_id && (
                <>
                  {" · "}
                  <Link to={`/runs/${s.run_id}`}>run {s.run_id}</Link>
                </>
              )}
            </p>
            {s.error && <p className="small warn">{s.error}</p>}
            <Phase
              step={s}
              delivery={delivery}
              candidate={s.candidate_id ? byId.get(s.candidate_id) : undefined}
              validation={validations.get(s.id)}
              planUrl={planUrl}
            />
          </li>
        ))}
        {delivery.pr && (
          <li className="phase phase-pr">
            <h4>
              <PrLink url={delivery.pr.url} number={delivery.pr.number} />
            </h4>
            <p className="small">
              {delivery.pr.draft ? (
                <span className="badge">draft</span>
              ) : (
                <span className="badge ok">ready for review</span>
              )}{" "}
              {delivery.pr.not_approved && <span className="badge danger">not approved</span>}
              {delivery.pr.adopted && <span className="badge">adopted</span>}
            </p>
            <p className="muted small">
              head <code>{short(delivery.pr.head_sha)}</code>
            </p>
          </li>
        )}
      </ol>
      {others.length > 0 && (
        <>
          <h3>Questions</h3>
          {others.map((q) => (
            <QuestionCard key={q.id} question={q} showRunLink />
          ))}
        </>
      )}
    </>
  );
}

function Phase({
  step,
  delivery,
  candidate,
  validation,
  planUrl,
}: {
  step: Step;
  delivery: Delivery;
  candidate?: Candidate;
  validation?: Validation;
  planUrl: string;
}) {
  switch (step.kind) {
    case "plan":
    case "plan_gate":
      return <PlanPhase step={step} delivery={delivery} planUrl={planUrl} />;
    case "build":
      return <BuildPhase step={step} delivery={delivery} />;
    case "freeze":
      return candidate ? <CandidateFacts candidate={candidate} /> : null;
    case "validate":
      return validation ? <ValidationResult validation={validation} /> : null;
    case "review": {
      const v = candidate?.verdicts.find((x) => x.step_id === step.id);
      return v ? <VerdictView verdict={v} delivery={delivery} /> : null;
    }
    case "publish":
      return <PublishPhase step={step} delivery={delivery} />;
    default:
      return null;
  }
}

function PlanPhase({ step, delivery, planUrl }: { step: Step; delivery: Delivery; planUrl: string }) {
  const versions =
    step.kind === "plan"
      ? delivery.plans.filter((p) => p.id === step.output_id)
      : delivery.plans.filter((p) => p.step_id === step.id);
  const gateOpen = step.kind === "plan_gate" && delivery.question_id !== null;
  return (
    <>
      {versions.map((p) => (
        <p key={p.id} className="small">
          v{p.version ?? "?"} by {p.author}
          {p.id === delivery.approved_plan_id && <span className="badge ok"> approved</span>}
          {p.summary_plain && <> · {p.summary_plain}</>}
        </p>
      ))}
      {(step.kind === "plan" || gateOpen) && (
        <p className="small">
          <Link to={planUrl}>{gateOpen ? "Open the plan to approve it" : "Open the plan"}</Link>
        </p>
      )}
    </>
  );
}

function BuildPhase({ step, delivery }: { step: Step; delivery: Delivery }) {
  const report = useOutput(delivery.id, step.output_id);
  const body = (report.data?.body ?? {}) as Dict;
  const addressed = Array.isArray(body.addressed) ? (body.addressed as Dict[]) : [];
  const blockers = Array.isArray(body.blockers) ? (body.blockers as unknown[]) : [];
  return (
    <>
      {str(body.summary_plain) && <p>{str(body.summary_plain)}</p>}
      {addressed.length > 0 && (
        <ul className="small" aria-label="Addressed packets">
          {addressed.map((a, i) => (
            <li key={i}>
              <code>{str(a.packet_id)}</code> {str(a.status)}
              {str(a.note) && ` · ${str(a.note)}`}
            </li>
          ))}
        </ul>
      )}
      {blockers.length > 0 && (
        <ul className="small warn" aria-label="Blockers">
          {blockers.map((b, i) => (
            <li key={i}>{String(b)}</li>
          ))}
        </ul>
      )}
    </>
  );
}

function CandidateFacts({ candidate }: { candidate: Candidate }) {
  return (
    <>
      <p className="small">
        <code>
          {short(candidate.head_sha)} on {short(candidate.base_sha)}
        </code>
        {" · "}
        {candidate.files_changed} files
        {candidate.insertions != null && ` +${candidate.insertions}`}
        {candidate.deletions != null && ` −${candidate.deletions}`}
        {candidate.agent_config_paths.length > 0 && (
          <>
            {" "}
            {/* M4S Task 18: agent or CI configuration wording (spec §2) */}
            <span className="badge danger">agent or CI configuration</span>
          </>
        )}
      </p>
      {candidate.agent_config_paths.length > 0 && (
        <ul className="small paths">
          {candidate.agent_config_paths.map((p) => (
            <li key={p}>
              <code>{p}</code>
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

function ValidationResult({ validation }: { validation: Validation }) {
  const receipts = validation.receipts;
  const passed = receipts.filter((r) => r.status === "passed").length;
  const failed = receipts.filter((r) => r.status !== "passed" && r.status !== "skipped");
  return (
    <>
      {validation.status === "passed" ? (
        <p className="small ok">
          ✓ {passed}/{receipts.length}
        </p>
      ) : (
        <p className="small warn">
          {validation.status} · {passed}/{receipts.length} passed
        </p>
      )}
      {failed.map((r) => (
        <FailedCommand key={r.seq} receipt={r} />
      ))}
      {validation.evidence_digest && (
        <p className="muted small">
          evidence <code>{digest(validation.evidence_digest)}</code>
        </p>
      )}
      <details>
        <summary className="small">Receipts</summary>
        <ul className="small receipts">
          {receipts.map((r) => (
            <li key={r.seq}>
              <code>{r.argv.join(" ")}</code> · {r.status}
              {r.exit_code != null && ` (exit ${r.exit_code})`}
              {r.duration_ms != null && ` · ${r.duration_ms} ms`}
              {r.receipt_sha256 && (
                <>
                  {" · "}
                  <code>{digest(r.receipt_sha256)}</code>
                </>
              )}
            </li>
          ))}
        </ul>
      </details>
    </>
  );
}

export function FailedCommand({ receipt }: { receipt: Receipt }) {
  const how = receipt.timed_out
    ? "timed out"
    : `failed${receipt.exit_code != null ? ` (exit ${receipt.exit_code})` : ""}`;
  return (
    <div className="failed-command">
      <p className="small">
        {receipt.name} {how}
        {!receipt.required && " · optional"}: <code>{receipt.argv.join(" ")}</code>
      </p>
      {receipt.output_tail && <pre className="input">{receipt.output_tail}</pre>}
    </div>
  );
}

export function location(p: Dict): string {
  const file = str(p.file);
  if (!file) return "";
  const start = num(p.line_start);
  const end = num(p.line_end);
  if (start === null) return file;
  return end !== null && end !== start ? `${file}:${start}-${end}` : `${file}:${start}`;
}

const TECHNICAL: [string, string][] = [
  ["evidence", "Evidence"],
  ["acceptance_criterion", "Acceptance criterion"],
  ["required_correction", "Required correction"],
  ["regression_of", "Regression of"],
];

function VerdictView({ verdict, delivery }: { verdict: Verdict; delivery: Delivery }) {
  const persona = Object.values(delivery.personas).find((p) => p.id === verdict.persona_id);
  const packets = verdict.packets as Dict[];
  return (
    <>
      <p className="small">
        <span className={`badge verdict-${verdict.verdict}`}>
          {verdict.verdict === "approved" ? "approved" : "corrections required"}
        </span>
        {verdict.status !== "accepted" && <span className="badge"> {verdict.status}</span>}
        {" · "}
        {[persona?.name, verdict.runtime, verdict.account].filter(Boolean).join(" · ")}
        {" · reviewed "}
        <code>{short(verdict.reviewed_sha)}</code>
      </p>
      <p>{verdict.summary_plain}</p>
      {packets.length > 0 && (
        <ul className="packets" aria-label="Review findings">
          {packets.map((p, i) => {
            const tests = Array.isArray(p.required_tests) ? (p.required_tests as unknown[]) : [];
            return (
              <li key={str(p.id) || i}>
                <p>{str(p.summary_plain)}</p>
                <p className="muted small">
                  {str(p.severity)} {location(p) && <code>{location(p)}</code>}{/* repolish Task 7: the packet id is not primary text */}
                </p>
                <details>
                  <summary className="small">Technical detail</summary>
                  <dl className="small">
                    {TECHNICAL.filter(([k]) => str(p[k])).map(([k, label]) => (
                      <div key={k}>
                        <dt>{label}</dt>
                        <dd>{str(p[k])}</dd>
                      </div>
                    ))}
                    {tests.length > 0 && (
                      <div>
                        <dt>Required tests</dt>
                        <dd>{tests.map(String).join("; ")}</dd>
                      </div>
                    )}
                  </dl>
                </details>
              </li>
            );
          })}
        </ul>
      )}
      {verdict.resolved.length > 0 && (
        <p className="muted small">{verdict.resolved.length} earlier finding(s) resolved</p>
      )}
    </>
  );
}

// repolish Task 7 (C29): publication operation kinds in plain words.
const OP_WORDS: Record<string, string> = {
  push: "Push the branch",
  open_pr: "Open the pull request",
  create_pr: "Open the pull request",
  pr: "Open the pull request",
  mark_ready: "Mark the pull request ready",
  comment: "Post a comment",
};
// end repolish Task 7

function PublishPhase({ step, delivery }: { step: Step; delivery: Delivery }) {
  // The receipt is on the rail as "PR #n"; until then, the operations.
  const ops = usePublication(delivery.id, delivery.pr === null);
  if (delivery.pr) return null;
  const list: PublicationOp[] = ops.data ?? [];
  if (list.length === 0) {
    return step.state === "succeeded" ? null : <p className="muted small">Nothing pushed yet.</p>;
  }
  return (
    <ul className="small">
      {list.map((op) => (
        <li key={op.id}>
          {OP_WORDS[op.kind] ?? "Publishing step"} · {op.state}
          {op.attempts > 1 && ` · ${op.attempts} attempts`}
          {op.error && ` · ${op.error}`}
        </li>
      ))}
    </ul>
  );
}
