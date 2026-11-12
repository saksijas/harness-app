// 086 T2 (spec §2, R11 to R16): the one permission prompt. It renders the
// inbox's permission question (QuestionCard) from Core's card, and its action
// block is the chat's single approval card's too (ApprovalCard), so the two
// cannot drift. Every word of the request is Core's (heading, exact lines,
// offer, `destructive`); the agent's own description is shown as its words.
// All of it is React text, never HTML or Markdown.
//
// Order: Deny, then Allow once, then the "More options" disclosure (closed by
// default, its contents not rendered, so not in the tab order) with Core's
// offer and "Always allow". Always sends only the question id; Core
// recomputes the grant. No key reaches it: a and d stay with the caller and
// map to Allow once and Deny. A destructive card's Allow once is `danger` and
// has no disclosure; a card with no offer has none either.
import { type ReactNode, useId, useState } from "react";
import { useAlwaysAllow, useApprovalCard } from "../api/approvals";
import { ApiError } from "../api/client";
import type { ApprovalCardData, Question } from "../api/types";
import { plainError } from "./Notice";
import { Badge, Button } from "./ui";

type Offer = ApprovalCardData["offer"];

const LOADING = "Loading the exact command…";
const FALLBACK = "Showing the agent's request; the exact command could not be loaded";
const REVOKE = "Revoke it in Settings › Repositories";

function errorText(error: Error): string {
  return error instanceof ApiError ? plainError(error) : "Network error — not sent";
}

/** A permission question of a run is a card (core/approvals.is_card). */
export function isCardQuestion(question: Question): boolean {
  return question.kind === "permission" && Boolean(question.run_id);
}

function Key({ k, show }: { k: string; show: boolean }) {
  return show ? (
    <kbd className="keycap" aria-hidden="true">
      {k}
    </kbd>
  ) : null;
}

/** Deny, Allow once and, when Core offers one and the command is not
 * destructive, "More options" with "Always allow". */
export function PermissionActions({
  questionId,
  offer,
  destructive,
  busy,
  onDecide,
  keys = false,
}: {
  questionId: string;
  /** Core's offer; null (or the fallback) shows no disclosure. */
  offer: Offer;
  destructive: boolean;
  busy: boolean;
  onDecide: (allow: boolean) => void;
  /** Show the a and d keycaps. */
  keys?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const panel = useId();
  const always = useAlwaysAllow(questionId);
  const off = busy || always.isPending || always.isSuccess;
  const disclosure = offer !== null && !destructive && !always.isSuccess;
  return (
    <div className="permission-actions">
      {!always.isSuccess && <div className="permission-choices" aria-busy={off || undefined}>
        <Button disabled={off} onClick={() => onDecide(false)}>
          Deny
          <Key k="D" show={keys} />
        </Button>
        <Button variant={destructive ? "danger" : "primary"} disabled={off} onClick={() => onDecide(true)}>
          Allow once
          <Key k="A" show={keys} />
        </Button>
      </div>}
      {disclosure && (
        <div className="permission-disclosure">
          <Button
            variant="ghost"
            aria-expanded={open}
            aria-controls={open ? panel : undefined}
            onClick={() => setOpen((o) => !o)}
          >
            More options
          </Button>
          {open && (
            <div id={panel} className="permission-more" role="group" aria-label="More options">
              <p className="permission-offer">{offer.label}</p>
              <p className="muted small">
                Covers: <code>{offer.kinds.join(", ")}</code>
              </p>
              <p className="muted small">{REVOKE}</p>
              <Button
                disabled={off}
                onClick={() => {
                  if (off) return;
                  always.mutate();
                }}
              >
                Always allow
              </Button>
            </div>
          )}
        </div>
      )}
      {always.data && (
        <p role="status" className="muted small">
          {always.data.text}
        </p>
      )}
      {always.error && (
        <p role="alert" className="error">
          {errorText(always.error)}
        </p>
      )}
    </div>
  );
}

/** Core's request: its heading, kind, exact lines and the agent's note. */
export function PermissionRequest({ card }: { card: ApprovalCardData }) {
  return (
    <>
      <p className="permission-heading">{card.heading}</p>
      {card.destructive && <Badge tone="danger">Destructive</Badge>}
      <p className="muted small">Needs: {card.kind_label}</p>
      {card.lines.length > 0 && <pre className="permission-command" tabIndex={0} /* 086 T9: it scrolls, so it takes focus (axe scrollable-region-focusable) */>
          {card.lines.join("\n")}
        </pre>}
      {card.description && <p className="muted small">Agent&apos;s note (its own words): {card.description}</p>}
    </>
  );
}

/** The inbox prompt. `fallback` is the agent's request as the client reads
 * it, shown only while Core's card loads, when its read fails, or for a
 * question that is not a card (R15, R16). `pending` comes from the question;
 * the card can say it was answered meanwhile (a grant, Telegram, a batch),
 * and the prompt then collapses to Core's answered line. */
export function PermissionPrompt({
  question,
  fallback,
  pending,
  busy,
  focused = false,
  note,
  onNote,
  onDecide,
}: {
  question: Question;
  fallback: ReactNode;
  pending: boolean;
  busy: boolean;
  focused?: boolean;
  note: string;
  onNote: (text: string) => void;
  onDecide: (allow: boolean) => void;
}) {
  const isCard = isCardQuestion(question);
  const read = useApprovalCard(isCard ? question.id : null);
  const card = read.data ?? null;
  const answeredMeanwhile = pending && card !== null && card.status !== "pending";
  const open = pending && !answeredMeanwhile;
  return (
    <div className="permission-prompt" data-destructive={card?.destructive ? "true" : undefined}>
      {card ? <PermissionRequest card={card} /> : fallback}
      {isCard && !card && read.isPending && (
        <p className="muted small" role="status">
          {LOADING}
        </p>
      )}
      {isCard && !card && read.isError && <p className="muted small permission-fallback">{FALLBACK}</p>}
      {answeredMeanwhile && <p className="muted">{card.outcome_line || "Answered."}</p>}
      {open && (
        <>
          <label className="permission-note">
            <span>Note to the agent (optional)</span>
            <input type="text" value={note} onChange={(event) => onNote(event.target.value)} />
          </label>
          <PermissionActions
            questionId={question.id}
            offer={card?.offer ?? null}
            destructive={card?.destructive ?? false}
            busy={busy}
            keys={focused}
            onDecide={onDecide}
          />
        </>
      )}
    </div>
  );
}
