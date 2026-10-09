import type { ReactNode } from "react";
import { Link } from "react-router";
import type { Delivered, Question } from "../api/types";
import { roleName, type Status } from "../lib/status";
import { StatusRing } from "./StatusRing";

// repolish Task 19: the one card frame the chat and the Inbox share (spec
// §13.3). Questions, approvals, delivery cards and (Task 24) task drafts all
// render through it: an avatar with its status ring, a title, an optional
// body, at most three choices and a "more" row. A resolved card is one line.

export type ActionCardProps = {
  kind: "question" | "approval" | "delivery" | "task_draft";
  avatar: { role: string | null; status: Status };
  title: string;
  body?: ReactNode;
  choices: { label: string; onChoose: () => void; tone?: "primary" | "danger"; shortcut?: string }[]; // at most 3
  more?: { label: string; href?: string; onChoose?: () => void }[];
  resolved?: { text: string; at: string };
};
// `shortcut` (beyond spec §13.3): the approval card's a / d keycap inside its
// button, as before this frame (ChatPolish.test.tsx). It is aria-hidden, so
// the button's name stays its label.

export const MAX_CHOICES = 3;

/** The card's accessible name by kind (the title is its heading). */
const NAMES: Record<ActionCardProps["kind"], string> = {
  question: "Question",
  approval: "Approval request",
  delivery: "PR ready",
  task_draft: "Task draft",
};

function clockOf(at: string): string {
  const when = new Date(at);
  return Number.isNaN(when.getTime())
    ? ""
    : when.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

export function ActionCard({ kind, avatar, title, body, choices, more, resolved }: ActionCardProps) {
  // Logging instead of throwing keeps a bad server payload from blanking the chat.
  if (choices.length > MAX_CHOICES && import.meta.env.DEV) {
    console.error(`ActionCard: ${choices.length} choices; at most ${MAX_CHOICES}`);
  }
  const shown = choices.slice(0, MAX_CHOICES);
  const role = roleName(avatar.role ?? "");
  const when = resolved ? clockOf(resolved.at) : "";
  return (
    <article
      className={`action-card action-${kind}${resolved ? " resolved" : ""}`}
      aria-label={NAMES[kind]}
    >
      <header className="action-head">
        {/* The initial is CSS content, so it is no part of the card's text. */}
        <span className="action-avatar" aria-hidden="true" data-initial={role.charAt(0)} />
        <StatusRing status={avatar.status} showLabel={false} />
        <h3 className="action-title">{title}</h3>
      </header>
      {resolved ? (
        <p className="action-resolved muted small">
          {resolved.text}
          {when && ` · ${when}`}
        </p>
      ) : (
        <>
          {body && <div className="action-body">{body}</div>}
          {shown.length > 0 && (
            <div className="action-choices">
              {shown.map((c) => (
                <button key={c.label} type="button" className={c.tone ?? ""} onClick={c.onChoose}>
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
    out.push({
      key: `d:${d.task_id}`,
      taskId: d.task_id,
      at: d.delivered_at,
      shortTitle,
      title: `PR ready: ${shortTitle}`,
      url: d.pr.url,
      resolved: closedTaskIds.has(d.task_id) ? { text: "Closed", at: d.delivered_at } : undefined,
    });
  }
  return out;
}
// end repolish Task 19
