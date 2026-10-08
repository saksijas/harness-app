import { type KeyboardEvent, useEffect, useRef, useState } from "react";
import { Link } from "react-router";
import { useOverview } from "../api/queries";
import { isTyping, step } from "../lib/hotkeys";
import { sortAgents } from "../lib/plainActivity";
import { AgentsPanel } from "./AgentsPanel";
import "../chat-agents.css";

/** Scroll the chat to a question's card, if the thread has it. */
export function revealQuestion(questionId: string): boolean {
  const id = CSS.escape(questionId);
  const card = document.querySelector(`li[data-key="c:${id}"], li[data-key="q:${id}"]`);
  if (!card) return false;
  card.scrollIntoView({ block: "center", behavior: "smooth" });
  return true;
}

const FOCUSABLE = "a[href], button:not([disabled]), input, [tabindex]:not([tabindex='-1'])";

/** The agents and queued tasks of the Chat page (chat-agents). j/k move
 * between rows only while focus is inside the panel. */
export function ChatAgents({ onNavigate }: { onNavigate?: () => void }) {
  const overview = useOverview();
  const [selected, setSelected] = useState(-1);
  const root = useRef<HTMLDivElement>(null);
  const runs = sortAgents(overview.data?.runs ?? []);
  const queued = (overview.data?.queue ?? []).filter((t) => t.status === "queued");

  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key !== "j" && event.key !== "k") return;
    if (event.metaKey || event.ctrlKey || event.altKey || isTyping(event.target)) return;
    const rows = Array.from(root.current?.querySelectorAll<HTMLElement>("ul.agents > li") ?? []);
    if (rows.length === 0) return;
    event.preventDefault();
    const here = rows.findIndex((row) => row.contains(event.target as Node));
    const from = here === -1 ? selected : here;
    const next = from === -1 ? 0 : step(from, event.key === "j" ? 1 : -1, rows.length);
    setSelected(next);
    rows[next]!.querySelector<HTMLElement>("a")?.focus();
  };

  return (
    <div className="chat-agents-body" ref={root} onKeyDown={onKeyDown}>
      <h2 id="chat-agents-heading">Agents</h2>
      {overview.isPending && <p className="muted">Loading…</p>}
      {overview.isError && <p role="alert">{overview.error.message}</p>}
      {overview.data && (
        <AgentsPanel
          runs={runs}
          selected={selected}
          reviewLabel="Question waiting"
          onReview={(id) => {
            const done = revealQuestion(id);
            if (done) onNavigate?.();
            return done;
          }}
        />
      )}
      {queued.length > 0 && (
        <>
          <h3>Queued</h3>
          <ol className="queue-mini" aria-label="Queued tasks">
            {queued.map((task) => (
              <li key={task.id}>
                <Link to={`/tasks/${task.id}`}>{task.title}</Link>
              </li>
            ))}
          </ol>
        </>
      )}
    </div>
  );
}

/** True at 1100px or wider (and where matchMedia is missing). */
export function useWide(): boolean {
  const query = "(min-width: 1100px)";
  const read = () => (typeof window.matchMedia === "function" ? window.matchMedia(query).matches : true);
  const [wide, setWide] = useState(read);
  useEffect(() => {
    if (typeof window.matchMedia !== "function") return;
    const mql = window.matchMedia(query);
    const on = () => setWide(mql.matches);
    mql.addEventListener("change", on);
    on();
    return () => mql.removeEventListener("change", on);
  }, []);
  return wide;
}

/** The slide-over drawer under 1100px: scrim, Esc, focus trap. */
export function AgentsDrawer({ onClose }: { onClose: () => void }) {
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const opener = document.activeElement as HTMLElement | null;
    box.current?.querySelector<HTMLElement>(FOCUSABLE)?.focus();
    return () => opener?.focus?.();
  }, []);
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key === "Escape") {
      event.stopPropagation();
      onClose();
      return;
    }
    if (event.key !== "Tab") return;
    const items = Array.from(box.current?.querySelectorAll<HTMLElement>(FOCUSABLE) ?? []);
    if (items.length === 0) return;
    const first = items[0]!;
    const last = items[items.length - 1]!;
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  };
  return (
    <>
      <div className="agents-scrim" data-testid="agents-scrim" onClick={onClose} aria-hidden="true" />
      <div
        ref={box}
        className="chat-agents drawer"
        role="dialog"
        aria-modal="true"
        aria-label="Agents"
        onKeyDown={onKeyDown}
      >
        <button type="button" className="drawer-close" onClick={onClose}>
          Close
        </button>
        <ChatAgents onNavigate={onClose} />
      </div>
    </>
  );
}
