// 089: the Crew desk's Supervisor tab (`/crew`, the default). You, the
// supervisor (`crew_platform.person`), with your crew's host controls; what
// needs you (asks, loops, the newest tick's failures); a card per agent (a
// hosted loop: role, state, what it is doing, its last tick), each opening
// the agent's page; and the latest tick lines. One column: every section
// sits under the one before it, empty or not.
import { Link } from "react-router";
import {
  agentPath,
  attentionItems,
  doingText,
  loopState,
  roleWord,
  shortName,
  useCrewInbox,
  useCrewLoops,
  useCrewTicks,
  type CrewLoop,
  type CrewTick,
} from "../../api/crewDesk";
import { fullStamp, relativeTime } from "../../lib/chatTime";
import { useHashScroll } from "../../lib/useHashScroll";
import { ErrorNotice } from "../Notice";
import { ListSkeleton } from "../Skeleton";
import { Badge, Board, EmptyState, Tile } from "../ui";
import { CrewAttention } from "./CrewAttention";
import { CrewHostControls } from "./CrewHostControls";
import { CrewTickLines } from "./CrewTickLines";

const LATEST = 10; // tick lines on the Supervisor tab

function AgentCard({ loop, person, tick }: { loop: CrewLoop; person?: string; tick?: CrewTick }) {
  const s = loopState(loop);
  const doing = doingText(loop);
  const last = tick?.line ?? loop.next_step;
  return (
    <Tile to={agentPath(loop.name)}>
      <span className="crew-agent">
        <span className="crew-agent-head">
          <strong>{shortName(person, loop.name)}</strong>
          <span className="muted">{roleWord(loop.role)}</span>
          <Badge tone={s.tone}>{s.word}</Badge>
        </span>
        <span className={doing ? "crew-agent-line" : "crew-agent-line muted"}>{doing ?? "Nothing in hand"}</span>
        {last && (
          <span className="crew-agent-line muted small">
            Last tick{" "}
            {tick && (
              <time className="crew-num" dateTime={tick.at} title={fullStamp(tick.at)}>
                {relativeTime(tick.at)}
              </time>
            )}
            {tick ? " · " : ""}
            {last}
          </span>
        )}
      </span>
    </Tile>
  );
}

export function CrewSupervisor() {
  const inbox = useCrewInbox();
  const loops = useCrewLoops();
  const ticks = useCrewTicks();
  const loading = inbox.isPending || loops.isPending || ticks.isPending;
  useHashScroll(!loading); // /crew/ticks lands on the latest ticks, once the sections above it are drawn
  const person = inbox.data?.person;
  const rows = loops.data ?? [];
  const lines = ticks.data ?? [];
  const lastTick = (name: string) => lines.find((t) => t.loop === name);
  const items = attentionItems({ inbox: inbox.data, loops: rows, ticks: lines });

  let agents;
  if (loops.isPending) agents = <ListSkeleton label="Loading your agents" />;
  else if (loops.isError && !loops.data)
    agents = <ErrorNotice error={loops.error} title="Could not load your loops." onRetry={() => void loops.refetch()} />;
  else if (rows.length === 0)
    agents = (
      <EmptyState
        title="No agents hosted"
        body="Your agents show here once crew_platform.loops names them in the config."
        action={<Link to="/crew/fleet">See the fleet</Link>}
      />
    );
  else
    agents = (
      <Board>
        {rows.map((l) => (
          <AgentCard key={l.name} loop={l} person={person} tick={lastTick(l.name)} />
        ))}
      </Board>
    );

  return (
    <div className="crew-supervisor">
      <header className="crew-sup-head">
        <h2>
          {person ?? "Your crew"} <span className="muted">· Supervisor</span>
        </h2>
        <CrewHostControls />
      </header>
      {inbox.isError && <ErrorNotice error={inbox.error} title="Could not load crew asks." onRetry={() => void inbox.refetch()} />}
      {loops.isError && loops.data && <ErrorNotice error={loops.error} title="Could not load your loops." onRetry={() => void loops.refetch()} />}
      <CrewAttention id="crew-attention" items={items} loading={loading} emptyBody="Asks, stopped agents and failed ticks show here." />
      <section className="crew-group" aria-labelledby="crew-agents">
        <h2 id="crew-agents">
          Agents <span className="muted crew-num">{rows.length}</span>
        </h2>
        {agents}
      </section>
      <section className="crew-group" id="crew-ticks" aria-labelledby="crew-ticks-h">
        <h2 id="crew-ticks-h">Latest ticks</h2>
        {ticks.isError && <ErrorNotice error={ticks.error} title="Could not load the tick log." onRetry={() => void ticks.refetch()} />}
        {ticks.isPending ? (
          <ListSkeleton label="Loading the tick log" />
        ) : lines.length === 0 ? (
          <EmptyState title="No ticks yet" body="Lines show here after your crew's tick runs." />
        ) : (
          <CrewTickLines ticks={lines.slice(0, LATEST)} label="Tick lines" person={person} linkLoops />
        )}
      </section>
    </div>
  );
}
