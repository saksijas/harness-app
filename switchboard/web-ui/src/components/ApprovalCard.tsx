import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api, unwrap } from "../api/client";
import { keys } from "../api/queries";
import type { ApprovalCardData, ApprovalGroupData } from "../api/types";
import { clock } from "../lib/chatTime";
import { headingPath, headingTarget, wantsTo, writesFile } from "../lib/path";
import { ShieldIcon } from "./icons";
import { PathChip } from "./PathChip";
import { PermissionActions } from "./PermissionPrompt"; // 086 T2
import { useAlwaysAllow } from "../api/approvals"; // 086 T2
import { Badge } from "./ui"; // 086 T2
import { answerErrorMessage, useAnswer } from "./QuestionCard";
import { CompactHead, DecisionCard, type CompactRow, type DecisionCardProps } from "./DecisionCard"; // repolish Task 19; Pair Task 26

/** chat approvals: a permission question as an approval card, from Core's
 * data only (core/approvals.py). The kind label, the command lines and the
 * "Always allow" offer are Core's; the agent's description is shown as the
 * agent's words, and the orchestrator's note as the orchestrator's. All of
 * it is React text (never HTML or Markdown). Every button acts on Core's
 * question id. */

const DENIED = "Denied by the operator.";

export function who(card: ApprovalCardData): string {
  return `${card.role === "manual" ? "Manual run" : card.role_label} · ${card.task_title}`;
}

function refresh(client: ReturnType<typeof useQueryClient>) {
  void client.invalidateQueries({ queryKey: keys.approvals });
  void client.invalidateQueries({ queryKey: keys.inbox });
  void client.invalidateQueries({ queryKey: keys.overview });
}

// 086 T2: "Always allow" moved to api/approvals.ts (R53); re-exported here.
export { useAlwaysAllow } from "../api/approvals";

/** Allow all / deny all of exactly these ids. */
export function useAnswerMany() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (args: { ids: string[]; allow: boolean }) =>
      unwrap(
        api.POST("/api/approvals/answer", {
          body: { question_ids: args.ids, allow: args.allow },
        }),
      ),
    onSettled: () => refresh(client),
  });
}

export function allowAnswer(allow: boolean) {
  return { allow, message: allow ? "" : DENIED };
}

function Note({ text }: { text: string }) {
  return text ? <p className="muted small orchestrator-note">Orchestrator: {text}</p> : null;
}

/** Core's kind label: a honey pill for a request outside the workspace (or,
 * Connectors Task 5, a write to a connected workspace), a screen-reader line
 * for the rest (the title already says what it wants). */
function KindPill({ kind, label }: { kind: string; label: string }) {
  if (kind === "connector_write") {
    return (
      <span className="pill honey" data-testid="kind" title={label}>
        Connected workspace
      </span>
    );
  }
  return kind === "outside" ? (
    <span className="pill honey" data-testid="kind" title={label}>
      Outside workspace
    </span>
  ) : (
    <span className="sr-only" data-testid="kind">
      Needs: {label}
    </span>
  );
}

function Shield() {
  return (
    <span className="shield-circle" aria-hidden="true">
      <ShieldIcon size={16} />
    </span>
  );
}

function Always({ questionId, label }: { questionId: string; label: string }) {
  const always = useAlwaysAllow(questionId);
  return (
    <>
      <button type="button" disabled={always.isPending || always.isSuccess} onClick={() => always.mutate()}>
        {label}
      </button>
      {always.data && (
        <p role="status" className="muted small">
          {always.data.text}
        </p>
      )}
      {always.error && (
        <p role="alert" className="error">
          {answerErrorMessage(always.error)}
        </p>
      )}
    </>
  );
}

// repolish Task 19: the approval card renders through the one card frame.
// Its data, its answers (the same ids and shapes) and its 409 line are as
// before; the choices are Deny / Allow / Core's "Always allow" offer.

/** The collapsed line: Core's outcome, in the operator's words. */
export function approvalResolvedText(card: ApprovalCardData): string {
  if (card.outcome === "cancelled" || card.status === "cancelled") return "Cancelled";
  if (card.outcome === "auto") return card.outcome_line;
  // Core's line is "Allowed by you · 14:02": the frame adds the time.
  const line = card.outcome_line.replace(/ · [^·]*$/, "");
  if (line === "Allowed by you") return "You allowed this";
  if (line === "Denied by you") return "You denied this";
  return line || (card.outcome === "denied" ? "Denied" : "Answered");
}

// Pair Task 26: `compact` is one row (Allow at the right; the row expands to the
// full card); `keys` shows the dock's a/d hint on the row's Allow.
export function ApprovalCard({ card, compact = false, keys = false }: { card: ApprovalCardData; compact?: boolean; keys?: boolean }) {
  const [open, setOpen] = useState(false);
  const [cut, setCut] = useState(false); // Pair Task 26 fix 2: the row's command is cut off
  const answer = useAnswer(card.question_id);
  const pending = card.status === "pending";
  const actor = card.role === "manual" ? "Manual run" : card.role_label;
  const title = `${actor} wants to ${wantsTo(card.kind, card.tool)}`;
  const avatar = { role: card.role === "manual" ? null : card.role, status: pending ? "needs_you" : "done" } as const;
  // After a tap nothing more is sent until the refetch shows the answer.
  const busy = answer.isPending || answer.isSuccess;
  const send = (allow: boolean) => {
    if (!busy) answer.mutate(allowAnswer(allow));
  };
  const path = headingPath(card.heading);
  // 086 T2: the single card's actions are the permission prompt's block
  // (Deny, Allow once, Always behind "More options"), inside the body.
  const choices: DecisionCardProps["choices"] = [];
  const error = answer.error;
  // end 086 T2
  // The operator must see all of what they allow: the row shows the command or
  // path in monospace (every line of it, joined). One the row cuts off is not
  // fully visible: the row offers Review (which opens the card) instead of
  // Allow, and the dock's a/d only open it.
  // Pair Task 26 fix 4: a file-writing grant (Edit, MultiEdit, Write,
  // NotebookEdit, by Core's tool name) is Review only, whatever its path looks
  // like; the row names the file (from the heading when it has no "/").
  const writes = writesFile(card.tool, card.heading);
  const shown =
    path ??
    (writes ? headingTarget(card.heading) : null) ??
    (card.lines.length ? card.lines.join("; ") : card.heading);
  // An edit or a write carries lines (the diff or the new text) that the row
  // cannot show: Review only, like a group.
  // 086 T2 review: a destructive command is Review only too (no one-tap
  // Allow on the row, and the dock's a/d only open it).
  const hidden = cut || writes || (path !== null && card.lines.length > 0) || card.destructive;
  const safe = open || !hidden;
  const row: CompactRow | undefined = compact
    ? {
        kind: "Permission",
        icon: "grant",
        headline: card.task_title,
        preview: actor,
        previewCode: shown,
        onOverflow: (c) => setCut((was) => was || c), // once cut, stays Review: never flips back and forth
        expanded: open,
        onToggle: () => setOpen((o) => !o),
        // the expanded card has its own Allow: no second one beside it
        action: open
          ? undefined
          : hidden
            ? { label: "Review", onChoose: () => setOpen(true) }
            : { label: "Allow", onChoose: () => send(true), shortcut: keys ? "A" : undefined },
      }
    : undefined;
  return (
    <div className="approval-wrap" data-question-id={card.question_id} data-hotkey-safe={compact ? String(safe) : undefined}>
      <DecisionCard
        compact={row}
        busy={busy} // 075 Task 3
        kind="grant"
        avatar={avatar}
        title={title}
        resolved={
          pending ? undefined : { text: approvalResolvedText(card), at: card.answered_at ?? card.created_at }
        }
        body={
          <>
            <Note text={card.note} />
            <p className="approval-sub">
              {card.task_title} · {card.repo} · {clock(card.created_at)}
            </p>
            <KindPill kind={card.kind} label={card.kind_label} />
            {path ? <PathChip path={path} /> : <p className="small approval-heading">{card.heading}</p>}
            {card.description && (
              <p className="muted small">Agent&apos;s note (its own words): {card.description}</p>
            )}
            {/* every line of the exact command, Core's `lines` only */}
            {card.lines.length > 0 && <pre className="input">{card.lines.join("\n")}</pre>}
            {/* 086 T2 */}
            {card.destructive && <Badge tone="danger">Destructive</Badge>}
            {pending && (
              <PermissionActions
                questionId={card.question_id}
                offer={card.offer}
                destructive={card.destructive}
                busy={busy}
                keys
                onDecide={send}
              />
            )}
            {/* end 086 T2 */}
          </>
        }
        choices={choices}
      />
      {error && (
        <p role="alert" className="error">
          {answerErrorMessage(error)}
        </p>
      )}
    </div>
  );
}
// end repolish Task 19

/** Two or more pending cards sharing a kind, a role and a repo. */
export function ApprovalGroup({
  group,
  cards,
  expanded: controlled,
  onExpand,
  compact = false,
}: {
  group: ApprovalGroupData;
  cards: ApprovalCardData[];
  expanded?: boolean;
  onExpand?: () => void;
  compact?: boolean; // Pair Task 26: one row; Review opens the full group
}) {
  const many = useAnswerMany();
  const [own, setOwn] = useState(false);
  const [open, setOpen] = useState(false); // Pair Task 26: the compact row is open
  const expanded = controlled ?? own;
  const members = group.question_ids
    .map((id) => cards.find((c) => c.question_id === id))
    .filter((c): c is ApprovalCardData => Boolean(c));
  if (expanded) {
    return (
      <>
        {members.map((c) => (
          <ApprovalCard key={c.question_id} card={c} compact={compact} />
        ))}
      </>
    );
  }
  const n = group.question_ids.length;
  const busy = many.isPending || many.isSuccess;
  const first = group.question_ids[0];
  const detail = (
    <>
      <ul className="small">
        {members.map((c) => (
          <li key={c.question_id}>
            <span className="muted">{c.task_title}</span>
            {/* final review I3: an edit or a write names its file, in full,
                before its diff: Allow all never approves an unnamed file */}
            {c.lines.length > 0 && headingTarget(c.heading) && (
              <p className="small approval-target" data-testid="group-target">
                {headingTarget(c.heading)}
              </p>
            )}
            {/* every line of the exact command, never just the first */}
            <pre className="input">{c.lines.length ? c.lines.join("\n") : c.heading}</pre>
          </li>
        ))}
      </ul>
      <div className="actions">
        <button
          type="button"
          className="primary"
          disabled={busy}
          onClick={() => many.mutate({ ids: group.question_ids, allow: true })}
        >
          Allow all {n}
        </button>
        <button type="button" onClick={() => (onExpand ? onExpand() : setOwn(true))}>
          Review each
        </button>
        {/* 086 T2 review: never a group's Always over a destructive member */}
        {group.offer && first && !members.some((c) => c.destructive) && (
          <Always questionId={first} label={group.offer.label} />
        )}
      </div>
      {many.error && (
        <p role="alert" className="error">
          {answerErrorMessage(many.error)}
        </p>
      )}
    </>
  );
  // Pair Task 26: the one row; Review (or the row) opens the full group below it
  if (compact) {
    const row: CompactRow = {
      kind: "Permission",
      icon: "grant",
      headline: group.title,
      preview: `${n} permission requests`,
      expanded: open,
      onToggle: () => setOpen((o) => !o),
      action: open ? undefined : { label: "Review", onChoose: () => setOpen(true) },
    };
    return (
      <article className="action-card action-grant compact" aria-label="Approval requests" data-hotkey-safe={String(open)}>
        <CompactHead row={row} avatar={{ role: null, status: "needs_you" }} />
        {open && (
          <div className="action-body">
            {members.map((c) => (c.note ? <Note key={c.question_id} text={c.note} /> : null))}
            {detail}
          </div>
        )}
      </article>
    );
  }
  // end Pair Task 26
  return (
    <article className="card question approval group" aria-label="Approval requests">
      {members.map((c) => (c.note ? <Note key={c.question_id} text={c.note} /> : null))}
      <header className="approval-head">
        <Shield />
        <div className="grow">
          <h3 className="approval-title">{group.title}</h3>
          <p className="approval-sub">
            {group.repo} · {clock(group.created_at)}
          </p>
        </div>
        <KindPill kind={group.kind} label={group.kind_label} />
      </header>
      {detail}
    </article>
  );
}
