// M4R Task 13: the task page's Health card (spec §12, R25): agent time,
// tokens and cost against the caps in force, the top runs by tokens, the
// stalls and the hook runs. Numbers read as Telegram's (lib/m4r). A stall's
// detail is Core-written; a hook's output tail is builder-influenced: both
// are plain text, and the tail wraps inside its own box (phone width).
import { Link } from "react-router";
import { ApiError } from "../api/client";
import { useTaskHealth } from "../api/queries";
import type { BudgetPart, HookRun, StallRow, TaskBudget, TaskHealth, TopRun } from "../api/types";
import { type CapKind, alias, amount, pair, stepWord, tokens } from "../lib/m4r";

const BARS: [CapKind, string][] = [
  ["minutes", "Agent time"],
  ["tokens", "Tokens"],
  ["cost_usd", "Cost"],
];

/** Times as the server wrote them (Core's clock, UTC), never the browser's. */
const at = (iso: string | null | undefined) => (iso ? `${iso.slice(0, 16).replace("T", " ")} UTC` : "");

export function TaskHealthCard({ taskId }: { taskId: string }) {
  const health = useTaskHealth(taskId);
  if (health.data) return <Health health={health.data} />;
  // M4R final fix P: a real error (a 500, a dropped connection) says so
  // instead of leaving no card, which reads as a task with nothing to show.
  if (health.isError && !(health.error instanceof ApiError && health.error.status === 404)) {
    return (
      <section className="card health" aria-labelledby="health-heading">
        <h3 id="health-heading">Health</h3>
        <p className="muted small" role="status">
          Could not load health
        </p>
      </section>
    );
  }
  // end M4R final fix P
  // Loading, or a server without the route (404): the task page goes on without it.
  return null;
}

function Health({ health }: { health: TaskHealth }) {
  const { budget } = health;
  return (
    <section className="card health" aria-labelledby="health-heading">
      <h3 id="health-heading">Health</h3>
      {BARS.map(([kind, label]) => (
        <Bar key={kind} kind={kind} label={label} part={budget[kind]} />
      ))}
      <CostAndCap budget={budget} />
      {health.top_runs.length > 0 && <TopRuns runs={health.top_runs} />}
      <h4>Stalls</h4>
      {health.stalls.length === 0 ? (
        <p className="muted small">No stalls.</p>
      ) : (
        <ol className="health-list" aria-label="Stalls">
          {health.stalls.map((s) => (
            <Stall key={s.id} stall={s} />
          ))}
        </ol>
      )}
      <h4>Hook runs</h4>
      {health.hook_runs.length === 0 ? (
        <p className="muted small">No hook runs.</p>
      ) : (
        <>
          {health.hook_runs_total > health.hook_runs.length && (
            <p className="muted small">
              Showing the newest {health.hook_runs.length} of {health.hook_runs_total} hook runs.
            </p>
          )}
          <ul className="health-list" aria-label="Hook runs">
            {health.hook_runs.map((h) => (
              <Hook key={h.id} run={h} />
            ))}
          </ul>
        </>
      )}
    </section>
  );
}

function Bar({ kind, label, part }: { kind: CapKind; label: string; part: BudgetPart }) {
  const { used, cap, extended } = part;
  const extra = extended > 0 ? ` (extended by ${kind === "tokens" ? tokens(extended) : amount(kind, extended)})` : "";
  const capped = typeof cap === "number" && cap > 0;
  const share = capped ? Math.min(100, Math.round((used / cap) * 1000) / 10) : 0;
  return (
    <div className="bar-row">
      <p className="small">
        {label}: {pair(kind, used, cap, false)}
        {extra}
      </p>
      {capped && (
        <div
          role="meter"
          aria-label={label}
          aria-valuemin={0}
          aria-valuemax={cap}
          aria-valuenow={used}
          className={`bar${used >= cap ? " over" : ""}`}
        >
          <div className="fill" style={{ width: `${share}%` }} />
        </div>
      )}
    </div>
  );
}

function CostAndCap({ budget }: { budget: TaskBudget }) {
  return (
    <>
      {!budget.cost_complete && <p className="small warn">{budget.cost_note ?? "cost incomplete"}</p>}
      {budget.cap_question_id && (
        <p className="small">
          <Link to={`/questions/${budget.cap_question_id}`}>The cap question is waiting</Link>
        </p>
      )}
    </>
  );
}

function TopRuns({ runs }: { runs: TopRun[] }) {
  return (
    <>
      <p className="muted small">Top runs by tokens:</p>
      <ul className="health-list small" aria-label="Top runs by tokens">
        {runs.map((r) => (
          <li key={r.run_id}>
            {stepWord(r.step_kind)} · {alias(r.account) ?? "no account"} · {tokens(r.tokens)} tokens ·{" "}
            <Link to={`/runs/${r.run_id}`}>{r.run_id}</Link>
          </li>
        ))}
      </ul>
    </>
  );
}

function Stall({ stall }: { stall: StallRow }) {
  const under = stall.underlying ? ` (${stall.underlying})` : "";
  return (
    <li>
      <p>
        <strong>
          #{stall.seq} {stall.cause}
          {under} · {stall.outcome.replace(/_/g, " ")}
        </strong>
      </p>
      <p className="plain small">{stall.detail}</p>
      <p className="muted small">
        {at(stall.created_at)}
        {stall.question_id && (
          <>
            {" · "}
            <Link to={`/questions/${stall.question_id}`}>Its question</Link>
          </>
        )}
      </p>
    </li>
  );
}

function outcomeText(run: HookRun): string {
  if (run.outcome === "failed") return `failed (exit ${run.exit_code ?? "?"})`;
  if (run.outcome === "timeout") return "timed out";
  return run.outcome;
}

function Hook({ run }: { run: HookRun }) {
  const took = typeof run.duration_ms === "number" ? ` · ${(run.duration_ms / 1000).toFixed(1)} s` : "";
  return (
    <li>
      <p className={run.outcome === "ok" ? "small" : "small warn"}>
        {run.hook} · {run.phase} · {run.fatal ? "fatal · " : ""}
        {outcomeText(run)}
        {took}
      </p>
      <p className="muted small">{at(run.started_at)}</p>
      {run.output_tail && (
        <details>
          <summary className="small">Output</summary>
          <pre className="tail" aria-label={`Output of ${run.hook}`}>
            {run.output_tail}
          </pre>
        </details>
      )}
    </li>
  );
}
// end M4R Task 13
