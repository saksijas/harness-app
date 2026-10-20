// repolish Task 17: the crew row (phones) and the crew panel (desktop).
// CLI Chat Task 2: the shared code lives in ./Crew; Task 3 deletes this file.
import { type KeyboardEvent, useRef, useState } from "react";
import { Link } from "react-router";
import { isTyping, step } from "../lib/hotkeys";
import { Avatar, labelOf, onOpen, useCrew } from "./Crew";
import { ErrorNotice } from "./Notice";
import { ListSkeleton } from "./Skeleton";

const COLLAPSED_KEY = "sb.crewCollapsed";

/** Phones: a horizontally scrolling row above the chat. */
export function CrewRow() {
  const { items } = useCrew();
  if (items.length === 0) return null;
  return (
    <div className="crew-wrap">
      <nav aria-label="Crew" className="crew-row">
        {items.map((item) => (
          <Link
            key={item.id}
            to={item.href}
            className="crew-item"
            aria-label={labelOf(item)}
            onClick={onOpen(item)}
          >
            <Avatar item={item} />
            <span className="crew-name">{item.name}</span>
            <span className="crew-note">{item.note}</span>
          </Link>
        ))}
      </nav>
    </div>
  );
}

export function readCollapsed(): boolean { // repolish final fix: ChatPage reads the same one
  try {
    return localStorage.getItem(COLLAPSED_KEY) === "1";
  } catch {
    return false;
  }
}

/** Desktop: a right-hand panel, collapsible to avatars. j/k move between
 * cards only while focus is inside the panel. */
export function CrewPanel({ onCollapsedChange }: { onCollapsedChange?: (collapsed: boolean) => void }) {
  const { items, pending, error, retry } = useCrew();
  const [collapsed, setCollapsed] = useState(readCollapsed);
  const [selected, setSelected] = useState(-1);
  const root = useRef<HTMLElement>(null);

  const toggle = () => {
    const next = !collapsed;
    setCollapsed(next);
    onCollapsedChange?.(next);
    try {
      localStorage.setItem(COLLAPSED_KEY, next ? "1" : "0");
    } catch {
      // private mode: keep the choice for this visit only
    }
  };

  const onKeyDown = (event: KeyboardEvent<HTMLElement>) => {
    if (event.key !== "j" && event.key !== "k") return;
    if (event.metaKey || event.ctrlKey || event.altKey || isTyping(event.target)) return;
    const rows = Array.from(root.current?.querySelectorAll<HTMLElement>("ul.crew-list > li") ?? []);
    if (rows.length === 0) return;
    event.preventDefault();
    const here = rows.findIndex((row) => row.contains(event.target as Node));
    const from = here === -1 ? selected : here;
    const next = from === -1 ? 0 : step(from, event.key === "j" ? 1 : -1, rows.length);
    setSelected(next);
    rows[next]!.querySelector<HTMLElement>("a")?.focus();
  };

  return (
    <aside
      aria-label="Crew"
      className="crew-panel"
      data-collapsed={collapsed ? "true" : "false"}
      ref={root}
      onKeyDown={onKeyDown}
    >
      <div className="crew-head">
        {!collapsed && <h2>Crew</h2>}
        <button type="button" className="crew-toggle" onClick={toggle}>
          {collapsed ? "Expand" : "Collapse"}
        </button>
      </div>
      {pending && !collapsed && <ListSkeleton rows={3} />}
      {error && <ErrorNotice error={error} onRetry={retry} />}
      {!pending && !error && items.length === 0 && !collapsed && <p className="muted">No agents running.</p>}
      <ul className="crew-list">
        {items.map((item, i) => (
          <li key={item.id} className={i === selected ? "selected" : undefined} data-status={item.status}>
            <Link to={item.href} className="crew-card" aria-label={labelOf(item)} onClick={onOpen(item)}>
              <Avatar item={item} />
              {!collapsed && (
                <span className="crew-text">
                  <span className="crew-name">{item.name}</span>
                  <span className="crew-state">{item.pill.word}</span>
                  <span className="crew-note">{item.note}</span>
                </span>
              )}
            </Link>
          </li>
        ))}
      </ul>
    </aside>
  );
}
