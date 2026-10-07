import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api, unwrap } from "../api/client";
import { keys } from "../api/queries";
import type { ApprovalCardData, ApprovalGroupData } from "../api/types";
import { clock } from "../lib/chatTime";
import { headingPath, wantsTo } from "../lib/path";
import { ShieldIcon } from "./icons";
import { PathChip } from "./PathChip";
import { answerErrorMessage, useAnswer } from "./QuestionCard";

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

/** "Always allow" from one card: the server recomputes the grant. */
export function useAlwaysAllow(questionId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: () =>
      unwrap(
        api.POST("/api/approvals/{question_id}/always", {
          params: { path: { question_id: questionId } },
        }),
      ),
    onSettled: () => refresh(client),
  });
}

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

/** Core's kind label: a honey pill for a request outside the workspace, a
 * screen-reader line for the rest (the title already says what it wants). */
function KindPill({ kind, label }: { kind: string; label: string }) {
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

function Key({ letter }: { letter: string }) {
  return (
    <kbd className="keycap" aria-hidden="true">
      {letter}
    </kbd>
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

export function ApprovalCard({ card }: { card: ApprovalCardData }) {
  const answer = useAnswer(card.question_id);
  const pending = card.status === "pending";
  if (!pending) {
    return (
      <div className="approval collapsed muted small" data-question-id={card.question_id}>
        <span className="tile" aria-hidden="true">
          <ShieldIcon size={16} />
        </span>
        <span className="grow">
          {who(card)} — {card.heading}: {card.outcome_line}
        </span>
        <span className={`chip ${card.outcome === "denied" || card.outcome === "cancelled" ? "failed" : "done"}`}>
          {card.outcome === "denied" ? "Denied" : card.outcome === "cancelled" ? "Cancelled" : "Done"}
        </span>
      </div>
    );
  }
  const busy = answer.isPending || answer.isSuccess;
  const path = headingPath(card.heading);
  return (
    <article
      className="card question approval"
      aria-label="Approval request"
      data-question-id={card.question_id}
    >
      <Note text={card.note} />
      <header className="approval-head">
        <Shield />
        <div className="grow">
          <h3 className="approval-title">
            {card.role === "manual" ? "Manual run" : card.role_label} wants to{" "}
            {wantsTo(card.kind, card.tool)}
          </h3>
          <p className="approval-sub">
            {card.task_title} · {card.repo} · {clock(card.created_at)}
          </p>
        </div>
        <KindPill kind={card.kind} label={card.kind_label} />
      </header>
      {path ? <PathChip path={path} /> : <p className="small approval-heading">{card.heading}</p>}
      {card.description && (
        <p className="muted small">Agent&apos;s note (its own words): {card.description}</p>
      )}
      {card.lines.length > 0 && <pre className="input">{card.lines.join("\n")}</pre>}
      <div className="actions">
        <button type="button" className="danger" disabled={busy} onClick={() => answer.mutate(allowAnswer(false))}>
          Deny
          <Key letter="D" />
        </button>
        <button type="button" className="primary" disabled={busy} onClick={() => answer.mutate(allowAnswer(true))}>
          Allow
          <Key letter="A" />
        </button>
        {card.offer && <Always questionId={card.question_id} label={card.offer.label} />}
      </div>
      {answer.error && (
        <p role="alert" className="error">
          {answerErrorMessage(answer.error)}
        </p>
      )}
    </article>
  );
}

/** Two or more pending cards sharing a kind, a role and a repo. */
export function ApprovalGroup({
  group,
  cards,
  expanded: controlled,
  onExpand,
}: {
  group: ApprovalGroupData;
  cards: ApprovalCardData[];
  expanded?: boolean;
  onExpand?: () => void;
}) {
  const many = useAnswerMany();
  const [own, setOwn] = useState(false);
  const expanded = controlled ?? own;
  const members = group.question_ids
    .map((id) => cards.find((c) => c.question_id === id))
    .filter((c): c is ApprovalCardData => Boolean(c));
  if (expanded) {
    return (
      <>
        {members.map((c) => (
          <ApprovalCard key={c.question_id} card={c} />
        ))}
      </>
    );
  }
  const n = group.question_ids.length;
  const busy = many.isPending || many.isSuccess;
  const first = group.question_ids[0];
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
      <ul className="small">
        {members.map((c) => (
          <li key={c.question_id}>
            <span className="muted">{c.task_title}</span>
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
        {group.offer && first && <Always questionId={first} label={group.offer.label} />}
      </div>
      {many.error && (
        <p role="alert" className="error">
          {answerErrorMessage(many.error)}
        </p>
      )}
    </article>
  );
}
