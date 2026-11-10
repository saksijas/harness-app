// 048 Task 6 (spec 2026-11-03-048-050 §3.6): one agent. A header (role,
// label, state, account; links to its task and, for a run, its Workspace
// session), its transcript (the Workspace Transcript over /api/agents), the
// asks about it, and the Ask / Steer composer. The orchestrator's chat is
// steered from Chat, so its view links there.
import { Link, useParams } from "react-router";
import { useAgent, useAsks } from "../api/agents";
import { AgentComposer } from "../components/agents/AgentComposer";
import { AskThreads } from "../components/agents/AskThread";
import { ErrorNotice } from "../components/Notice";
import { SituationCard } from "../components/situation/SituationCard"; // 050 Task 3
import { PlanGraph } from "../components/PlanGraph"; // 013 Task 4
import { ListSkeleton } from "../components/Skeleton";
import { StateDot } from "../components/workspace/StateDot";
import { Transcript } from "../components/workspace/Transcript";
import { roleChip } from "../lib/agents";
import { ago } from "../lib/format";
import { stateText } from "../lib/workspace";

export function AgentView() {
  const { agentId = "" } = useParams();
  const agent = useAgent(agentId);
  const asks = useAsks(agentId);
  if (agent.isError) return <ErrorNotice error={agent.error} title="Could not load this agent" onRetry={() => void agent.refetch()} />;
  if (!agent.data) return <ListSkeleton label="Loading the agent" />;
  const a = agent.data;
  const chip = roleChip(a.role);
  const chat = a.source === "session" && a.role === "orchestrator" && a.label === "Orchestrator chat";
  return (
    <div className="agent-view">
      <header className="agent-head">
        <p className="small muted">
          <Link to="/agents">All agents</Link>
        </p>
        <h1>{a.label}</h1>
        <p className="agent-head-meta small">
          <StateDot session={{ state: a.state, quiet_minutes: null }} />
          <span>{stateText({ state: a.state, quiet_minutes: null })}</span>
          <span className="agent-role" data-family={chip.family}>
            {chip.text}
          </span>
          {[a.repo, a.account, `started ${ago(a.started_at)}`].filter(Boolean).map((t) => (
            <span key={t} className="muted">
              {t}
            </span>
          ))}
        </p>
        <p className="agent-links small">
          {a.task_id && <Link to={`/tasks/${encodeURIComponent(a.task_id)}`}>Open the task</Link>}
          {a.run_id && <Link to={`/workspace/s/${encodeURIComponent(a.run_id)}`}>Open in Sessions</Link>}
          {a.parent_id && <Link to={`/agents/${encodeURIComponent(a.parent_id)}`}>The agent this is about</Link>}
          {chat && <Link to="/chat">Steer it in Chat</Link>}
        </p>
      </header>
      {/* 050 Task 3: a run's task card, about this run */}
      {a.source === "run" && a.task_id && <SituationCard taskId={a.task_id} runId={a.run_id} />}
      {/* 013 Task 4: a composed agent's plan, with this task among the rest */}
      {a.source === "run" && a.task_id && <PlanGraph taskId={a.task_id} />}
      <div className="agent-transcript term-surface">
        <Transcript runId={a.id} task={a.task_id} via="agent" />
      </div>
      <AskThreads asks={asks.data ?? []} />
      <AgentComposer agent={a} />
    </div>
  );
}
