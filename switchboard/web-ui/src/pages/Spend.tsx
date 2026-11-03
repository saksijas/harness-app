// 056 Task 6 (spec 2026-11-03-056 D8): Agents → Spend. Who burned what today
// (UTC) or this week: totals, then the top spenders with links to their agent
// and task, then by role and by account, then the last 7 days. Dollars come
// only from what the runtimes reported (or Codex's configured prices); a row
// with no price says so and never counts as $0. The period is kept in the URL.
import { Link, useSearchParams } from "react-router";
import { type SpendAgent, type SpendPeriod, tokens, usd, useSpend } from "../api/spend";
import { ErrorNotice } from "../components/Notice";
import { ListSkeleton } from "../components/Skeleton";
import { roleChip } from "../lib/agents";

function Spender({ a }: { a: SpendAgent }) {
  const chip = roleChip(a.role);
  return (
    <li className="spend-agent">
      <span className="agent-role" data-family={chip.family}>
        {chip.text}
      </span>
      <Link className="spend-agent-label" to={`/agents/${encodeURIComponent(a.agent_id)}`}>
        {a.label}
      </Link>
      <span className="spend-agent-cost">{usd(a.cost_usd)}</span>
      <span className="spend-agent-meta muted small">
        {tokens(a.tokens)} tokens · {a.account ?? "unknown account"} · {a.cost_source}
        {a.task_id && (
          <>
            {" · "}
            <Link to={`/tasks/${encodeURIComponent(a.task_id)}`}>task</Link>
          </>
        )}
      </span>
    </li>
  );
}

type Group = { name: string; cost_usd: number; tokens: number; agents: number; unpriced: number };

function Groups({ label, rows }: { label: string; rows: Group[] }) {
  return (
    <section aria-label={label} className="spend-section">
      <h2>{label}</h2>
      {rows.length === 0 ? (
        <p className="muted">Nothing yet.</p>
      ) : (
        <dl className="spend-rows">
          {rows.map((g) => (
            <div key={g.name}>
              <dt>{g.name}</dt>
              <dd>
                {usd(g.cost_usd === 0 && g.unpriced > 0 ? null : g.cost_usd)} <span className="muted small">{tokens(g.tokens)} tokens · {g.agents} {g.agents === 1 ? "agent" : "agents"}</span>
              </dd>
            </div>
          ))}
        </dl>
      )}
    </section>
  );
}

export function Spend() {
  const [params, setParams] = useSearchParams();
  const period: SpendPeriod = params.get("period") === "week" ? "week" : "day";
  const view = useSpend(period);
  const s = view.data;
  const peak = Math.max(0.01, ...(s?.trend ?? []).map((d) => d.cost_usd));
  const pick = (p: SpendPeriod) => setParams(p === "week" ? { period: "week" } : {}, { replace: true });
  return (
    <div className="agents-page spend-page">
      <header className="page-head">
        <h1>Spend</h1>
      </header>
      <div className="tasks-filters" role="group" aria-label="Period">
        <button type="button" className="inbox-filter" aria-pressed={period === "day"} onClick={() => pick("day")}>
          Today
        </button>
        <button type="button" className="inbox-filter" aria-pressed={period === "week"} onClick={() => pick("week")}>
          This week
        </button>
      </div>
      {view.isError && <ErrorNotice error={view.error} onRetry={() => void view.refetch()} />}
      {view.isPending && <ListSkeleton rows={4} />}
      {s && (
        <>
          <section aria-label="Totals" className="spend-section spend-totals">
            <p className="muted small">
              {period === "day" ? `${s.start.slice(0, 10)} UTC` : `Week from ${s.start.slice(0, 10)} UTC`}
            </p>
            <dl className="spend-rows">
              <div>
                <dt>Dollars</dt>
                <dd>
                  {usd(s.totals.cost_usd)}
                  {s.totals.unpriced > 0 && <span className="muted small"> + {s.totals.unpriced} without a price</span>}
                </dd>
              </div>
              <div>
                <dt>Tokens</dt>
                <dd>{tokens(s.totals.tokens)}</dd>
              </div>
              <div>
                <dt>Input</dt>
                <dd>{tokens(s.totals.input_tokens)}</dd>
              </div>
              <div>
                <dt>Output</dt>
                <dd>{tokens(s.totals.output_tokens)}</dd>
              </div>
              <div>
                <dt>Cache write</dt>
                <dd>{tokens(s.totals.cache_write_tokens)}</dd>
              </div>
              <div>
                <dt>Cache read (not counted)</dt>
                <dd>{tokens(s.totals.cache_read_tokens)}</dd>
              </div>
            </dl>
          </section>
          <section aria-label="Top spenders" className="spend-section">
            <h2>Top spenders</h2>
            {s.top.length === 0 ? (
              <p className="muted">No usage recorded {period === "day" ? "today" : "this week"}.</p>
            ) : (
              <ol className="spend-agents" aria-label="Top spenders">
                {s.top.map((a) => (
                  <Spender key={a.agent_id} a={a} />
                ))}
              </ol>
            )}
          </section>
          <Groups label="By role" rows={s.by_role.map((g) => ({ ...g, name: roleChip(g.role).text }))} />
          <Groups label="By account" rows={s.by_account.map((g) => ({ ...g, name: g.account }))} />
          <section aria-label="Last 7 days" className="spend-section">
            <h2>Last 7 days</h2>
            <ol className="spend-trend" aria-label="Last 7 days">
              {s.trend.map((d) => (
                <li key={d.day} aria-label={`${d.day}: ${usd(d.cost_usd)}, ${tokens(d.tokens)} tokens`}>
                  <span className="spend-bar" style={{ blockSize: `${Math.round((d.cost_usd / peak) * 100)}%` }} />
                  <span className="spend-bar-value small">{usd(d.cost_usd)}</span>
                  <span className="spend-bar-day muted small">{d.day.slice(5)}</span>
                </li>
              ))}
            </ol>
          </section>
        </>
      )}
    </div>
  );
}
