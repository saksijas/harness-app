// workspace Task 5 (spec §4, Orca AgentChildRowContent): a session's row: its
// state dot, its role (or agent), what it last said (plain text, never
// Markdown or HTML) and its age.
import type { TreeSession } from "../../api/types";
import { ageText } from "../../lib/cards";
import { stateText } from "../../lib/workspace";
import { StateDot } from "./StateDot";

export function roleText(s: Pick<TreeSession, "role" | "agent_id">): string {
  const role = `${s.role.charAt(0).toUpperCase()}${s.role.slice(1)}`;
  return s.agent_id ? `${role} agent` : role;
}

export function TreeSessionRow({ session }: { session: TreeSession }) {
  return (
    <span className="ws-session">
      <StateDot session={session} />
      <span className="ws-session-text">
        <span className="ws-session-role">
          {roleText(session)}
          {session.state === "quiet" && <span className="muted small"> · {stateText(session)}</span>}
        </span>
        {session.last_line && <span className="ws-session-line">{session.last_line}</span>}
      </span>
      <span className="ws-age muted small">{ageText(session.age_seconds)}</span>
    </span>
  );
}
