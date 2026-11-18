// 088 T18 (spec §7), the agent page since 089 (`/crew/agent/:name`): one of
// your loops, read-only. Its state, role and work, what needs you about it
// and its ticks newest first (089), context against crew's ceiling, the
// tick's next step, and its run's transcript (the Workspace Transcript over /api/agents, with useAgent for
// the run's own state). No composer and no message box: a crew loop is never
// steered (T17 refuses send and interrupt). Start when it is held or stopped.
import { Link, useParams } from "react-router";
import { toast } from "sonner";
import { useAgent } from "../../api/agents";
import {
  attentionItems,
  loopState,
  roleWord,
  shortName,
  tokensText,
  useCrewInbox,
  useCrewLoops,
  useCrewTicks,
  useStartLoop,
  type CrewLoop,
} from "../../api/crewDesk";
import { ago } from "../../lib/format";
import { stateText } from "../../lib/workspace";
import { ErrorNotice } from "../Notice";
import { ListSkeleton } from "../Skeleton";
import { Transcript } from "../workspace/Transcript";
import { Badge, Button, EmptyState, SpendBar } from "../ui";
import { CrewAttention } from "./CrewAttention"; // 089
import { CrewTickLines } from "./CrewTickLines"; // 089

function LoopTranscript({ runId }: { runId: string }) {
  const agent = useAgent(runId);
  return (
    <section className="crew-loop-run" aria-label="Transcript">
      {agent.data && (
        <p className="muted small">
          Run: {stateText({ state: agent.data.state, quiet_minutes: null })} · started {ago(agent.data.started_at)}
        </p>
      )}
      {agent.isError && <ErrorNotice error={agent.error} title="Could not load the run" onRetry={() => void agent.refetch()} />}
      <div className="agent-transcript term-surface">
        <Transcript runId={runId} task={agent.data?.task_id ?? null} via="agent" />
      </div>
    </section>
  );
}

function StartButton({ loop }: { loop: CrewLoop }) {
  const start = useStartLoop();
  if (!loop.startable) return null;
  return (
    <>
      <Button
        variant="primary"
        loading={start.isPending}
        onClick={() => start.mutate(loop.name, { onSuccess: () => toast.success(`Starting ${loop.name}.`) })}
      >
        Start
      </Button>
      {start.isError && <ErrorNotice error={start.error} title="Could not start the loop" />}
    </>
  );
}

// 089: this agent's tick lines, newest first
function AgentTicks({ name }: { name: string }) {
  const ticks = useCrewTicks(name);
  const lines = ticks.data ?? [];
  return (
    <section className="crew-group" aria-labelledby="crew-agent-ticks">
      <h2 id="crew-agent-ticks">Ticks</h2>
      {ticks.isError && <ErrorNotice error={ticks.error} title="Could not load the tick log." onRetry={() => void ticks.refetch()} />}
      {ticks.isPending ? (
        <ListSkeleton label="Loading the tick log" />
      ) : lines.length === 0 ? (
        <EmptyState title="No ticks yet" body="Lines show here after your crew's tick names this agent." />
      ) : (
        <CrewTickLines ticks={lines} label="Tick lines" />
      )}
    </section>
  );
}

export function CrewAgent() {
  const { name = "" } = useParams();
  const loops = useCrewLoops();
  const person = useCrewInbox().data?.person; // 089
  const newestTicks = useCrewTicks(); // 089: the newest tick's failures
  const newest = newestTicks.data ?? [];
  if (loops.isPending) return <ListSkeleton label="Loading the loop" />;
  if (loops.isError && !loops.data)
    return <ErrorNotice error={loops.error} title="Could not load your loops." onRetry={() => void loops.refetch()} />;
  const loop = loops.data?.find((l) => l.name === name);
  const back = (
    <p className="small">
      <Link to="/crew">Supervisor</Link>
    </p>
  );
  if (!loop)
    return (
      <div className="crew-loop-detail">
        {back}
        <EmptyState size="page" title="Not one of your loops" body={`${name} is not in your crew's policy.`} action={<Link to="/crew">Supervisor</Link>} />
      </div>
    );
  const s = loopState(loop);
  const why = s.word === "Parked" ? loop.park_condition : s.word === "Stopped" ? loop.code : null;
  const items = attentionItems({ loops: [loop], ticks: newest, person }).filter((a) => a.loop === loop.name); // 089
  return (
    <div className="crew-loop-detail">
      {back}
      <header className="crew-loop-head">
        <h2>
          {shortName(person, loop.name)} <span className="muted">· {roleWord(loop.role)}</span>
        </h2>
        <p className="crew-loop-meta small">
          <Badge tone={s.tone}>{s.word}</Badge>
          {why && <span className="muted">{why}</span>}
          {loop.job && <span>Working on {loop.job}</span>}
          {loop.account && <span className="muted crew-num">{loop.account}{loop.account_usage_pct !== null && loop.account_usage_pct !== undefined ? ` · ${loop.account_usage_pct}% used` : ""}</span>}
        </p>
        <StartButton loop={loop} />
      </header>
      <CrewAttention id="crew-agent-attention" items={items} loading={newestTicks.isPending} here={loop.name} emptyBody="A stop, a park or a failed tick of this agent shows here." />
      <AgentTicks name={loop.name} />
      {loop.context_tokens != null && (
        <SpendBar label="Context" used={loop.context_tokens} cap={loop.ceiling} format={tokensText} />
      )}
      <dl className="crew-loop-facts small">
        <dt>Next step</dt>
        <dd>{loop.next_step ?? <span className="muted">none yet</span>}</dd>
        {loop.last_line && (
          <>
            <dt>Last line</dt>
            <dd>{loop.last_line}</dd>
          </>
        )}
      </dl>
      {loop.run_id ? (
        <LoopTranscript runId={loop.run_id} />
      ) : (
        <EmptyState
          size="compact"
          title="Not run on this host yet"
          body="Its transcript shows here once the tick or Start runs it."
        />
      )}
    </div>
  );
}
