// 048 Task 6 (spec §3.6): the asks about one agent, newest last, each a fold
// that opens its own transcript inline (the ask session's: the question,
// Core's note and the answer).
import type { AgentRow } from "../../api/agents";
import { roleChip } from "../../lib/agents";
import { ago } from "../../lib/format";
import { StateDot } from "../workspace/StateDot";
import { Transcript } from "../workspace/Transcript";

export function AskThreads({ asks }: { asks: AgentRow[] }) {
  if (asks.length === 0) return null;
  return (
    <section className="ask-threads" aria-label="Asks">
      <h2 className="small muted">Asks</h2>
      {asks.map((a, i) => (
        <details key={a.id} className="ask-thread" open={i === asks.length - 1}>
          <summary>
            <StateDot session={{ state: a.state, quiet_minutes: null }} />
            <span className="ask-thread-label">{a.label}</span>
            <span className="muted small">
              {a.state === "running" ? "answering…" : a.state === "failed" ? "no answer" : ago(a.started_at)}
              {a.role !== "ask" ? ` · ${roleChip(a.role).text}` : ""}
            </span>
          </summary>
          <div className="ask-thread-body">
            <Transcript runId={a.id} task={null} via="agent" label={`Answer to ${a.label}`} />
          </div>
        </details>
      ))}
    </section>
  );
}
