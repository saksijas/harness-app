// workspace Task 5 (spec §2.2): the one glyph per session state, the same in
// the tree, the session header and the phone list. Never colour alone: a
// glyph of its own and its word for screen readers.
import type { TreeSession } from "../../api/types";
import { STATE_LOOK, stateText } from "../../lib/workspace";

export function StateDot({ session }: { session: Pick<TreeSession, "state" | "quiet_minutes"> }) {
  const look = STATE_LOOK[session.state];
  return (
    <span
      className={`ws-dot dot-${look.tone}`}
      data-state={session.state}
      data-glyph={look.glyph}
      role="img"
      aria-label={stateText(session)}
    >
      {look.glyph === "?" || look.glyph === "!" ? <span aria-hidden="true">{look.glyph}</span> : null}
    </span>
  );
}
