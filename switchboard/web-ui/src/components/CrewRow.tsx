// repolish Task 17: the crew (spec §13.1, R9). Every string from an agent is a
// React text child: no Markdown, no HTML.
import { type KeyboardEvent, type MouseEvent, useRef, useState } from "react";
import { Link } from "react-router";
import { useInboxItems, useOverview } from "../api/queries";
import { isTyping, step } from "../lib/hotkeys";
import { pillOf, roleName, statusOf, statusOfTask, type Pill, type Status } from "../lib/status";
import { StatusPill } from "./StatusPill"; // P2e Task 3
import { ErrorNotice } from "./Notice";
import { ListSkeleton } from "./Skeleton";

export type CrewItem = {
  id: string;
  href: string;
  name: string;
  role: string | null;
  status: Status;
  pill: Pill; // P2e Task 3: what the ring and the label show
  note: string;
  at: string;
  questionId?: string | null;
};

const ORDER: Status[] = ["needs_you", "stuck", "working", "starting", "quiet", "waiting", "up_next"];
const NOTE_MAX = 60;
const COLLAPSED_KEY = "sb.crewCollapsed";

export function noteOf(run: { latest?: { step?: { kind: string; text: string } | null } | null }): string {
  const s = run.latest?.step;
  if (!s || s.kind === "hidden" || !s.text) return "Working";
  return s.text.length <= NOTE_MAX ? s.text : `${s.text.slice(0, NOTE_MAX - 1).trimEnd()}…`;
}

// repolish C33: the note follows the status. A run that needs you says what
// it asks (its Inbox title), else "Needs you"; never its last step.
export function noteFor(
  status: Status,
  run: Parameters<typeof noteOf>[0],
  asks: string | null | undefined,
): string {
  if (status !== "needs_you") return noteOf(run);
  const t = asks?.trim();
  if (!t) return "Needs you";
  return t.length <= NOTE_MAX ? t : `${t.slice(0, NOTE_MAX - 1).trimEnd()}…`;
}
// end repolish C33

export function crewOrder(items: CrewItem[]): CrewItem[] {
  const rank = (s: Status) => {
    const i = ORDER.indexOf(s);
    return i === -1 ? ORDER.length : i;
  };
  return [...items].sort((a, b) => rank(a.status) - rank(b.status) || b.at.localeCompare(a.at));
}

/** Scroll the chat to a question's card, if the thread has it. */
export function revealQuestion(questionId: string): boolean {
  const id = CSS.escape(questionId);
  const card = document.querySelector(`li[data-key="c:${id}"], li[data-key="q:${id}"]`);
  if (!card) return false;
  card.scrollIntoView({ block: "center", behavior: "smooth" });
  return true;
}

function useCrew(): { items: CrewItem[]; pending: boolean; error: Error | null; retry: () => void } {
  const overview = useOverview();
  const runs = overview.data?.runs ?? [];
  const queued = (overview.data?.queue ?? []).filter((t) => t.status === "queued");
  // repolish C33: what each waiting question is about, by question id
  const inbox = useInboxItems();
  const asks = new Map((inbox.data?.items ?? []).filter((i) => i.question_id).map((i) => [i.question_id, i.title]));
  const items: CrewItem[] = [
    // The overview's ActiveRunOut has no heartbeat, so a run here is never "quiet".
    ...runs.map((run): CrewItem => ({
      id: run.id,
      href: `/runs/${run.id}`,
      name: run.short_title || run.title || roleName(run.role), // repolish final fix (B-M5): never the id
      role: run.role,
      status: statusOf(run),
      pill: pillOf(statusOf(run)), // P2e Task 3
      note: noteFor(statusOf(run), run, run.pending_question_id ? asks.get(run.pending_question_id) : null), // repolish C33
      at: run.last_activity_at,
      questionId: run.pending_question_id,
    })),
    ...queued.map((task): CrewItem => ({
      id: task.id,
      href: `/tasks/${task.id}`,
      name: task.short_title || task.title,
      role: null,
      status: statusOfTask(task).key, // P2e Task 3
      pill: statusOfTask(task), // P2e Task 3
      note: "Up next",
      at: task.created_at,
    })),
  ];
  return { items: crewOrder(items), pending: overview.isPending, error: overview.isError ? overview.error : null, retry: () => void overview.refetch() };
}

const labelOf = (item: CrewItem) => `${item.name}, ${item.pill.word}`; // P2e Task 3

function Avatar({ item }: { item: CrewItem }) {
  const initial = (item.role ? roleName(item.role) : item.name).trim().charAt(0).toUpperCase() || "?";
  return (
    <span className="crew-avatar" data-role={item.role ?? "task"} aria-hidden="true">
      <span className="crew-initial">{initial}</span>
      <span className="crew-ring">
        <StatusPill status={item.pill} showWord={false} />
      </span>
    </span>
  );
}

const onOpen = (item: CrewItem) => (event: MouseEvent) => {
  if (item.questionId && revealQuestion(item.questionId)) event.preventDefault();
};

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
