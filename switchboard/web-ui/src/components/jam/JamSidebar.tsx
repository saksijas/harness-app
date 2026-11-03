// 047 Task 8 (spec §8, operator 2026-11-03): the stored jams on the side,
// newest activity first, grouped by repo, with search, a state dot and
// output chips; New jam at the top; Archived collapsed at the bottom.
// 051 Task 4: rendered through the generic SessionSidebar.
import { Link } from "react-router";
import type { JamRow } from "../../api/jams";
import type { TreeSession } from "../../api/types";
import { type SideRow, SessionSidebar } from "../sessions/SessionSidebar";
import { StateDot } from "../workspace/StateDot";
import { chipText, groupJams } from "./jamText";

export const jamPath = (id: string) => `/jam/${encodeURIComponent(id)}`;

function side(jam: JamRow): SideRow {
  return {
    id: jam.jam_id,
    to: jamPath(jam.jam_id),
    title: jam.title,
    dot: jam.state ? (
      <StateDot session={{ state: jam.state as TreeSession["state"], quiet_minutes: null }} />
    ) : (
      <span className="ws-dot dot-muted" aria-label="not started" />
    ),
    line: jam.last_line || undefined,
    extra:
      jam.outputs.length > 0 ? (
        <span className="jam-chips">
          {jam.outputs.map((o) => (
            <span key={o.output_id} className="jam-chip" data-unformatted={o.unformatted || undefined}>
              {chipText(o)}
            </span>
          ))}
        </span>
      ) : undefined,
  };
}

export function JamSidebar({
  jams,
  selected,
  onPicked,
}: {
  jams: JamRow[];
  selected: string | null;
  onPicked?: () => void;
}) {
  return (
    <SessionSidebar
      label="Jams"
      searchLabel="Search jams"
      selected={selected}
      onPicked={onPicked}
      emptyText={["No jams yet. Start one on the right.", "No jam matches."]}
      newAction={
        <Link className="button ss-new" to="/jam" onClick={onPicked}>
          New jam
        </Link>
      }
      group={(query) => {
        const g = groupJams(jams, query);
        return {
          groups: g.active.map((x) => ({ key: x.repo, label: x.repo, rows: x.jams.map(side) })),
          archived: g.archived.map(side),
        };
      }}
    />
  );
}
