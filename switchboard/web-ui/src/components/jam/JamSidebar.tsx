// 047 Task 8 (spec §8, operator 2026-11-03): the stored jams on the side,
// newest activity first, grouped by repo, with search, a state dot and
// output chips; New jam at the top; Archived collapsed at the bottom.
import { useState } from "react";
import { Link } from "react-router";
import type { JamRow } from "../../api/jams";
import type { TreeSession } from "../../api/types";
import { StateDot } from "../workspace/StateDot";
import { chipText, groupJams } from "./jamText";

export const jamPath = (id: string) => `/jam/${encodeURIComponent(id)}`;

function Row({ jam, selected, onPicked }: { jam: JamRow; selected: boolean; onPicked?: () => void }) {
  return (
    <li>
      <Link
        className="jam-row"
        to={jamPath(jam.jam_id)}
        aria-current={selected ? "page" : undefined}
        onClick={onPicked}
      >
        {jam.state ? (
          <StateDot session={{ state: jam.state as TreeSession["state"], quiet_minutes: null }} />
        ) : (
          <span className="ws-dot dot-muted" aria-label="not started" />
        )}
        <span className="jam-row-text">
          <span className="jam-row-title">{jam.title}</span>
          {jam.last_line && <span className="jam-row-line muted small">{jam.last_line}</span>}
          {jam.outputs.length > 0 && (
            <span className="jam-chips">
              {jam.outputs.map((o) => (
                <span key={o.output_id} className="jam-chip" data-unformatted={o.unformatted || undefined}>
                  {chipText(o)}
                </span>
              ))}
            </span>
          )}
        </span>
      </Link>
    </li>
  );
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
  const [query, setQuery] = useState("");
  const groups = groupJams(jams, query);
  return (
    <nav className="jam-side" aria-label="Jams">
      <Link className="button jam-new" to="/jam" onClick={onPicked}>
        New jam
      </Link>
      <input
        className="jam-search"
        type="search"
        placeholder="Search jams"
        aria-label="Search jams"
        value={query}
        onChange={(e) => setQuery(e.target.value)}
      />
      {groups.active.length === 0 && groups.archived.length === 0 && (
        <p className="muted small">{query ? "No jam matches." : "No jams yet. Start one on the right."}</p>
      )}
      {groups.active.map((g) => (
        <section key={g.repo} className="jam-group" aria-label={g.repo}>
          <h3 className="jam-group-head">{g.repo}</h3>
          <ul className="jam-list">
            {g.jams.map((j) => (
              <Row key={j.jam_id} jam={j} selected={j.jam_id === selected} onPicked={onPicked} />
            ))}
          </ul>
        </section>
      ))}
      {groups.archived.length > 0 && (
        <details className="jam-archived" open={groups.archived.some((j) => j.jam_id === selected) || undefined}>
          <summary>Archived ({groups.archived.length})</summary>
          <ul className="jam-list">
            {groups.archived.map((j) => (
              <Row key={j.jam_id} jam={j} selected={j.jam_id === selected} onPicked={onPicked} />
            ))}
          </ul>
        </details>
      )}
    </nav>
  );
}
