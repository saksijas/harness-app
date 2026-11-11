// 048 Task 5 (spec 2026-11-03-048-050 §3.6; plan P1): All agents, the first
// tab of Agents. One row per agent Switchboard started: runs and agent
// sessions (orchestrator turns, asks). Live ones first, then newest. Filters
// (role, repo, state) are kept in the URL query. Tool-less one-turn calls
// (the PR judge, the labeller) fold under "Short runs (n)", closed. The
// list refetches on agent.* and run.status events (LiveEvents).
import { Link, Navigate, useSearchParams } from "react-router";
import { type AgentRow, useAgents } from "../api/agents";
import { Badge, Board, Button, EmptyState, StatCard } from "../components/ui"; // 083 T5
import { ErrorNotice } from "../components/Notice";
import { VirtualList } from "../components/VirtualList"; // 083 F1/T3
import { ListSkeleton } from "../components/Skeleton";
import { STATE_LOOK } from "../lib/workspace"; // 083 T5
import { STATE_GROUPS, isLive, type AgentFilters, filtersFrom, matches, roleChip, roleFamily, searchOf, sortAgents } from "../lib/agents";
import { ago } from "../lib/format";

export function AgentRowLink({ agent }: { agent: AgentRow }) {
  const chip = roleChip(agent.role);
  return (
    <li>
      <Link className="agent-row" to={`/agents/${encodeURIComponent(agent.id)}`} data-state={agent.state}>
        <span className="agent-state">
          <Badge tone={STATE_LOOK[agent.state].tone}>{STATE_LOOK[agent.state].word}</Badge>
        </span>
        <span className="agent-role" data-family={chip.family}>
          {chip.text}
        </span>
        <span className="agent-label">{agent.label}</span>
        <span className="agent-meta muted small">
          {[agent.repo, agent.account, ago(agent.started_at)].filter(Boolean).join(" · ")}
        </span>
        {agent.last_line && <span className="agent-line muted small">{agent.last_line}</span>}
      </Link>
    </li>
  );
}

function Chip({ on, label, onClick }: { on: boolean; label: string; onClick: () => void }) {
  return (
    <button type="button" className="inbox-filter" aria-pressed={on} onClick={onClick}>
      {label}
    </button>
  );
}

export function Agents() {
  const list = useAgents();
  const [params, setParams] = useSearchParams();
  const f = filtersFrom(params);
  const view = params.get("view");
  const set = (over: Partial<AgentFilters>) => setParams(searchOf({ ...f, ...over }), { replace: true });

  const agents = list.data?.agents ?? [];
  const short = list.data?.short ?? [];
  const families = [...new Set(agents.map((a) => roleFamily(a.role)))].sort();
  const repos = [...new Set(agents.map((a) => a.repo).filter((r): r is string => !!r))].sort();
  const shown = sortAgents(agents.filter((a) => matches(a, f)));
  const shortShown = short.filter((a) => matches(a, f));
  const filtered = f.role !== null || f.repo !== null || f.state !== null;

  // an old /agents?view=… link (Agents was the Tasks list) opens Tasks
  if (view) return <Navigate replace to={`/tasks?${params.toString()}`} />;
  return (
    <div className="agents-page">
      <header className="page-head">
        <h1>All agents</h1>
      </header>
      {list.isSuccess && agents.length > 0 && (
        <Board min={2}>
          <StatCard label="Live" tone="working" value={agents.filter((a) => isLive(a.state)).length} />
          <StatCard label="Needs you" tone="attention" value={agents.filter((a) => a.state === "waiting").length} />
          <StatCard label="Failed" tone="danger" value={agents.filter((a) => a.state === "failed").length} />
          <StatCard label="All agents" value={agents.length} hint={short.length > 0 ? `+ ${short.length} short runs` : undefined} />
        </Board>
      )}
      <div className="tasks-filters agents-filters" role="group" aria-label="Filter agents">
        <Chip on={f.role === null} label="All roles" onClick={() => set({ role: null })} />
        {families.map((fam) => (
          <Chip key={fam} on={f.role === fam} label={roleChip(fam).text} onClick={() => set({ role: f.role === fam ? null : fam })} />
        ))}
        <select aria-label="Repository" value={f.repo ?? ""} onChange={(e) => set({ repo: e.target.value || null })}>
          <option value="">All repositories</option>
          {repos.map((r) => (
            <option key={r} value={r}>
              {r}
            </option>
          ))}
        </select>
        {STATE_GROUPS.map((g) => (
          <Chip key={g.id} on={f.state === g.id} label={g.label} onClick={() => set({ state: f.state === g.id ? null : g.id })} />
        ))}
      </div>
      {list.isError && <ErrorNotice error={list.error} onRetry={() => void list.refetch()} />}
      {list.isPending && <ListSkeleton rows={4} />}
      {list.isSuccess && agents.length === 0 && short.length === 0 && (
        <EmptyState size="page" title="No agents yet." body="Every agent Switchboard starts shows up here." />
      )}
      {list.isSuccess && agents.length > 0 && shown.length === 0 && (
        <EmptyState
          title={filtered ? "No agents match." : "No agents."}
          body={filtered ? "Nothing fits these filters." : undefined}
          action={filtered ? <Button onClick={() => setParams("", { replace: true })}>Clear filters</Button> : undefined}
        />
      )}
      {shown.length > 0 && (
        <VirtualList className="agent-list" label="Agents" items={shown} estimate={64} render={(a) => <AgentRowLink key={a.id} agent={a} />} />
      )}
      {shortShown.length > 0 && (
        <details className="agent-short">
          <summary>Short runs ({shortShown.length})</summary>
          <ul className="agent-list" aria-label="Short runs">
            {shortShown.map((a) => (
              <AgentRowLink key={a.id} agent={a} />
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}
