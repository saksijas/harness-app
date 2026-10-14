import type { ReactNode } from "react";
import { Link } from "react-router";
import type { Delivered, Question } from "../api/types";
import { roleName, type Status } from "../lib/status";
import { StatusRing } from "./StatusRing";

// P2e Task 6: the one decision card (merges ActionCard, ApprovalCard's frame
// and the Inbox row's shape). Plan gates, questions and grants, plus the
// delivery and task-draft cards that share the frame, render through it: an
// avatar with its status ring, a title, an optional body, one primary button,
// at most two secondary ones and a "more" row. An answered card is one line
// ("You allowed this · 9:41 · on Telegram").
// (The frame began as repolish Task 19's ActionCard, spec §13.3.)

export type DecisionKind = "plan_gate" | "question" | "grant" | "delivery" | "task_draft";

export interface DecisionChoice {
  label: string;
  onChoose: () => void;
  /** "primary" is the one main button (at most one per card); "danger" is a
   * quiet secondary for a refusal. */
  tone?: "primary" | "danger";
  /** A keycap hint inside the button (aria-hidden: the name stays the label). */
  shortcut?: string;
}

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
};

export const MAX_CHOICES = 3;

/** The card's accessible name by kind (the title is its heading). */
const NAMES: Record<DecisionKind, string> = {
  plan_gate: "Plan to approve",
  question: "Question",
  grant: "Approval request",
  delivery: "PR ready",
  task_draft: "Task draft",
};

function clockOf(at: string): string {
  const when = new Date(at);
  return Number.isNaN(when.getTime())
    ? ""
    : when.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

export function DecisionCard({ kind, avatar, title, body, choices, more, resolved }: DecisionCardProps) {
  // Logging instead of throwing keeps a bad server payload from blanking the chat.
  if (choices.length > MAX_CHOICES && import.meta.env.DEV) {
    console.error(`DecisionCard: ${choices.length} choices; at most ${MAX_CHOICES}`);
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
          {resolved.via && ` · on ${resolved.via}`}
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
