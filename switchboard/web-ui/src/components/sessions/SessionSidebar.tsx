// 051 Task 4 (spec 2026-11-03-051 §8; plan P11): 047's Jam sidebar made
// generic. Stored sessions on the side: a "new" action at the top, search,
// groups of rows (each a link with a dot, a title and an optional line),
// Archived collapsed at the bottom. The caller groups (it owns the order and
// the labels); this component owns the search box and the layout.
import { type ReactNode, useState } from "react";
import { Link } from "react-router";

export interface SideRow {
  id: string;
  to: string;
  title: string;
  dot: ReactNode;
  line?: ReactNode;
  extra?: ReactNode;
}

export interface SideGroups {
  groups: { key: string; label: string; rows: SideRow[] }[];
  archived: SideRow[];
}

function Row({ row, selected, onPicked }: { row: SideRow; selected: boolean; onPicked?: () => void }) {
  return (
    <li>
      <Link className="ss-row" to={row.to} aria-current={selected ? "page" : undefined} onClick={onPicked}>
        {row.dot}
        <span className="ss-row-text">
          <span className="ss-row-title">{row.title}</span>
          {row.line && <span className="ss-row-line muted small">{row.line}</span>}
          {row.extra}
        </span>
      </Link>
    </li>
  );
}

export function SessionSidebar({
  label,
  newAction,
  searchLabel,
  group,
  selected,
  emptyText,
  onPicked,
}: {
  /** The navigation's name ("Jams", "Chat sessions"). */
  label: string;
  newAction: ReactNode;
  searchLabel: string;
  group: (query: string) => SideGroups;
  selected: string | null;
  /** Shown when nothing is listed: [no rows at all, no row matches]. */
  emptyText: [string, string];
  onPicked?: () => void;
}) {
  const [query, setQuery] = useState("");
  const { groups, archived } = group(query);
  return (
    <nav className="ss-side" aria-label={label}>
      {newAction}
      <input
        className="ss-search"
        type="search"
        placeholder={searchLabel}
        aria-label={searchLabel}
        value={query}
        onChange={(e) => setQuery(e.target.value)}
      />
      {groups.length === 0 && archived.length === 0 && (
        <p className="muted small">{query ? emptyText[1] : emptyText[0]}</p>
      )}
      {groups.map((g) => (
        <section key={g.key} className="ss-group" aria-label={g.label}>
          <h3 className="ss-group-head">{g.label}</h3>
          <ul className="ss-list">
            {g.rows.map((r) => (
              <Row key={r.id} row={r} selected={r.id === selected} onPicked={onPicked} />
            ))}
          </ul>
        </section>
      ))}
      {archived.length > 0 && (
        <details className="ss-archived" open={archived.some((r) => r.id === selected) || undefined}>
          <summary>Archived ({archived.length})</summary>
          <ul className="ss-list">
            {archived.map((r) => (
              <Row key={r.id} row={r} selected={r.id === selected} onPicked={onPicked} />
            ))}
          </ul>
        </details>
      )}
    </nav>
  );
}
