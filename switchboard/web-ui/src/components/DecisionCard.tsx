import { type ReactNode, useLayoutEffect, useRef } from "react"; // Pair Task 26: useRef, useLayoutEffect
import { Link } from "react-router";
import type { Delivered, Question } from "../api/types";
import { roleName, type Status } from "../lib/status";
import { StatusRing } from "./StatusRing";
import { AlertIcon, FileIcon, HelpCircleIcon, ShieldIcon } from "./icons"; // Pair Task 26

// P2e Task 6: the one decision card (merges ActionCard, ApprovalCard's frame
// and the Inbox row's shape). Plan gates, questions and grants, plus the
// delivery and task-draft cards that share the frame, render through it: an
// avatar with its status ring, a title, an optional body, one primary button,
// at most two secondary ones and a "more" row. An answered card is one line
// ("You allowed this · 9:41 · on Telegram").
// (The frame began as repolish Task 19's ActionCard, spec §13.3.)

export type DecisionKind = "plan_gate" | "question" | "grant" | "delivery" | "task_draft" | "crew_ask"; // 088 T10: crew_ask

export interface DecisionChoice {
  label: string;
  onChoose: () => void;
  /** "primary" is the one main button (at most one per card); "danger" is a
   * quiet secondary for a refusal. */
  tone?: "primary" | "danger";
  /** A keycap hint inside the button (aria-hidden: the name stays the label). */
  shortcut?: string;
}

// Pair Task 26: the one-row form of a question in Chat and its dock.
export interface CompactRow {
  /** The kind in words ("Plan approval"): the kind icon's name and tooltip. */
  kind: string;
  /** Which kind icon. */
  icon: "plan" | "ask" | "grant" | "failure";
  /** The task title (bold); the first line of the question follows it. */
  headline: string;
  preview: string;
  /** Pair Task 26 fix 2: text shown in monospace after the preview (a command
   * or path the operator is about to allow). */
  previewCode?: string;
  /** Called with whether the row's text is cut off (measured), on every resize. */
  onOverflow?: (cut: boolean) => void;
  /** The one button-styled link or button at the right (none while expanded, for
   * a button the expanded card repeats). */
  action?: { label: string; ariaLabel?: string; href?: string; onChoose?: () => void; shortcut?: string };
  expanded: boolean;
  onToggle: () => void;
}
// end Pair Task 26

export type DecisionCardProps = {
  /** What is being decided; it sets the card's accessible name. */
  kind: DecisionKind;
  avatar: { role: string | null; status: Status };
  /** The card's heading (an h3). */
  title: string;
  body?: ReactNode;
  /** One primary button plus at most two secondary ones (three in all). */
  choices: DecisionChoice[];
  /** Extra links or buttons under the choices ("More…"). */
  more?: { label: string; href?: string; onChoose?: () => void }[];
  /** Once answered the card collapses to this line. `via` names the surface
   * when it was not the dashboard ("Telegram" reads "· on Telegram"). */
  resolved?: { text: string; at: string; via?: string };
  /** Pair Task 26: render as one row; `body`, `choices` and `more` show only
   * while it is expanded. */
  compact?: CompactRow;
  /** 075 Task 3: an answer is in flight; every button is off and the card
   * says "Sending…" (the resolved line, after the refetch, is "done"). */
  busy?: boolean;
};

export const MAX_CHOICES = 3;

/** The card's accessible name by kind (the title is its heading). */
const NAMES: Record<DecisionKind, string> = {
  plan_gate: "Plan to approve",
  question: "Question",
  grant: "Approval request",
  delivery: "PR ready",
  task_draft: "Task draft",
  crew_ask: "Crew ask", // 088 T10
};

function clockOf(at: string): string {
  const when = new Date(at);
  return Number.isNaN(when.getTime())
    ? ""
    : when.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

// Pair Task 26
const KIND_ICONS = { plan: FileIcon, ask: HelpCircleIcon, grant: ShieldIcon, failure: AlertIcon };

type Avatar = DecisionCardProps["avatar"];

/** The row's left part: avatar, status ring, the kind icon, title and preview. */
function CompactLead({ row, avatar, line }: { row: CompactRow; avatar: Avatar; line: string }) {
  const role = roleName(avatar.role ?? "");
  const Kind = KIND_ICONS[row.icon];
  return (
    <>
      <span className="action-avatar" aria-hidden="true" data-initial={role.charAt(0)} />
      <StatusRing status={avatar.status} showLabel={false} />
      <span className="compact-kind" role="img" aria-label={row.kind} title={row.kind}>
        <Kind size={16} />
      </span>
      <span className="compact-text">
        <strong className="compact-title">{row.headline}</strong>
        {(line || row.previewCode) && (
          <span className="compact-sub">
            {line && <span className="compact-preview muted"> · {line}</span>}
            {row.previewCode && <code className="compact-code"> {row.previewCode}</code>}
          </span>
        )}
      </span>
    </>
  );
}

/** An answered row: one line, nothing to press. */
export function CompactResolved({ row, avatar, line }: { row: CompactRow; avatar: Avatar; line: string }) {
  return (
    <div className="compact-row resolved">
      <CompactLead row={row} avatar={avatar} line={line} />
    </div>
  );
}

/** An open row: the toggle button (aria-expanded) and, beside it, the action. */
export function CompactHead({ row, avatar, busy = false }: { row: CompactRow; avatar: Avatar; busy?: boolean }) { // 075 Task 3: busy
  const toggle = useRef<HTMLButtonElement>(null);
  const { action, onOverflow } = row;
  // Is any of the row's text cut off by its ellipsis? (Re-measured on resize.)
  useLayoutEffect(() => {
    const el = toggle.current?.querySelector<HTMLElement>(".compact-text");
    if (!el || !onOverflow) return;
    const measure = () =>
      onOverflow(
        [el, ...el.querySelectorAll<HTMLElement>(".compact-sub")].some(
          (e) => e.scrollWidth > e.clientWidth,
        ),
      );
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const watch = new ResizeObserver(measure);
    watch.observe(el);
    return () => watch.disconnect();
  });
  return (
    // a click on the row's empty space toggles too; the button and link do their own thing
    <div
      className="compact-row"
      onClick={(event) => {
        if (event.target === event.currentTarget) toggle.current?.click();
      }}
    >
      <button ref={toggle} type="button" className="compact-toggle" aria-expanded={row.expanded} onClick={row.onToggle}>
        <CompactLead row={row} avatar={avatar} line={row.preview} />
      </button>
      {action?.href ? (
        <Link className="compact-action button-primary" to={action.href} aria-label={action.ariaLabel}>
          {action.label}
        </Link>
      ) : action ? (
        <button type="button" className="compact-action primary" aria-label={action.ariaLabel} onClick={action.onChoose} disabled={busy}>
          {action.label}
          {action.shortcut && (
            <kbd className="keycap" aria-hidden="true">
              {action.shortcut}
            </kbd>
          )}
        </button>
      ) : null}
    </div>
  );
}
// end Pair Task 26

export function DecisionCard({ kind, avatar, title, body, choices, more, resolved, compact, busy = false }: DecisionCardProps) { // 075 Task 3: busy
  // Logging instead of throwing keeps a bad server payload from blanking the chat.
  if (choices.length > MAX_CHOICES && import.meta.env.DEV) {
    console.error(`DecisionCard: ${choices.length} choices; at most ${MAX_CHOICES}`);
  }
  const shown = choices.slice(0, MAX_CHOICES);
  const role = roleName(avatar.role ?? "");
  const when = resolved ? clockOf(resolved.at) : "";
  return (
    <article
      className={`action-card action-${kind}${resolved ? " resolved" : ""}${compact ? " compact" : ""}`}
      aria-label={NAMES[kind]}
      tabIndex={compact ? -1 : undefined} // Pair Task 26: a focus target for "Answer"
    >
      {/* Pair Task 26 */}
      {compact &&
        (resolved ? (
          <CompactResolved
            row={compact}
            avatar={avatar}
            line={`${resolved.text}${when ? ` · ${when}` : ""}${resolved.via ? ` · on ${resolved.via}` : ""}`}
          />
        ) : (
          <CompactHead row={compact} avatar={avatar} busy={busy} />
        ))}
      {/* end Pair Task 26 */}
      {!compact && <header className="action-head">
        {/* The initial is CSS content, so it is no part of the card's text. */}
        <span className="action-avatar" aria-hidden="true" data-initial={role.charAt(0)} />
        <StatusRing status={avatar.status} showLabel={false} />
        <h3 className="action-title" title={title}>{title}</h3>
      </header>}
      {compact && resolved ? null : resolved ? (
        <p className="action-resolved muted small">
          {resolved.text}
          {when && ` · ${when}`}
          {resolved.via && ` · on ${resolved.via}`}
        </p>
      ) : compact && !compact.expanded ? null : (
        <>
          {body && <div className="action-body">{body}</div>}
          {shown.length > 0 && (
            <div className="action-choices" aria-busy={busy || undefined}>
              {shown.map((c) => (
                <button key={c.label} type="button" className={c.tone ?? ""} onClick={c.onChoose} disabled={busy}>
                  {c.label}
                  {c.shortcut && (
                    <kbd className="keycap" aria-hidden="true">
                      {c.shortcut}
                    </kbd>
                  )}
                </button>
              ))}
            </div>
          )}
          {/* 075 Task 3 */}
          {busy && !resolved && (
            <p className="action-busy muted small" role="status">
              Sending…
            </p>
          )}
          {more && more.length > 0 && (
            <div className="action-more">
              {more.map((m) =>
                m.href ? (
                  <Link key={m.label} to={m.href}>
                    {m.label}
                  </Link>
                ) : (
                  <button key={m.label} type="button" onClick={m.onChoose}>
                    {m.label}
                  </button>
                ),
              )}
            </div>
          )}
        </>
      )}
    </article>
  );
}

/** The collapsed line of an answered or cancelled question: the surface
 * (`answered_via`) when it was not the dashboard, else what you chose. */
export function resolvedText(q: Question): string {
  if (q.status === "cancelled") return "Cancelled";
  switch (q.answered_via) {
    case "telegram":
      return "Answered on Telegram";
    case "orchestrator":
      return "The orchestrator answered";
    case "grant":
      return "Auto-allowed by a grant";
    case "cli":
      return "Answered from the command line";
  }
  const answer = (q.answer ?? {}) as Record<string, unknown>;
  if (answer.allow === true || answer.action === "allow") return "You allowed this";
  if (answer.allow === false || answer.action === "deny") return "You denied this";
  return "You answered";
}

export interface DeliveryCardData {
  key: string;
  taskId: string;
  at: string;
  shortTitle: string;
  title: string;
  url: string;
  resolved?: { text: string; at: string };
}

/** One card per delivered task (the server lists newest first, so a task
 * delivered twice keeps its newest PR); a refetch never adds a second card.
 * A task that is done or cancelled reads "Closed". An item with no time has
 * no place in the thread and is left out. */
export function deliveryCards(delivered: Delivered[], closedTaskIds: Set<string>): DeliveryCardData[] {
  const seen = new Set<string>();
  const out: DeliveryCardData[] = [];
  for (const d of delivered) {
    if (seen.has(d.task_id) || !d.delivered_at) continue;
    seen.add(d.task_id);
    const shortTitle = d.short_title || d.title;
    const closed = closedTaskIds.has(d.task_id);
    out.push({
      key: `d:${d.task_id}`,
      taskId: d.task_id,
      at: d.delivered_at,
      shortTitle,
      // CLI Chat Task 6: an open card shows the full task title; the thread's
      // row cuts it with an ellipsis and the heading's title attribute shows
      // all of it on hover. A Closed card keeps the short title.
      title: `PR ready: ${closed ? shortTitle : d.title || shortTitle}`,
      url: d.pr.url,
      resolved: closed ? { text: "Closed", at: d.delivered_at } : undefined,
    });
  }
  return out;
}
// end repolish Task 19
