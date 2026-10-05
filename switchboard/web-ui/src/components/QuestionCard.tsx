import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useId, useState } from "react";
import { Link } from "react-router";
import { ApiError, api, unwrap } from "../api/client";
import { keys } from "../api/queries";
import type { Question } from "../api/types";
import { useHotkeys } from "../lib/hotkeys";

// Answer shapes follow RunManager.validate_answer and the M1 page/Telegram:
// permission/approval {allow, message}, failure {action: one of body.actions},
// decision {answers: {<question text>: <label | "a, b" | other text>}}.
type Answer = Record<string, unknown>;

interface DecisionOption {
  label: string;
  description?: string;
}

interface DecisionQuestion {
  question: string;
  header?: string;
  options?: DecisionOption[];
  multiSelect?: boolean;
}

type Body = Record<string, unknown>;

const TITLES: Record<string, string> = {
  permission: "Permission",
  approval: "Approval",
  decision: "Decision",
  routine: "Question",
  failure: "Run failed",
};

const DENIED = "Denied by the operator.";

function str(value: unknown): string {
  return typeof value === "string" ? value : "";
}

/** The server's message, or a plain statement when the request never arrived. */
export function answerErrorMessage(error: Error): string {
  return error instanceof ApiError ? error.message : "Network error — not sent";
}

/** A short name for the question: its title, else its tool, else its kind. */
export function questionLabel(question: Question): string {
  const body = question.body;
  return str(body.title) || str(body.tool) || TITLES[question.kind] || question.kind;
}

function isOption(value: unknown): value is DecisionOption {
  return Boolean(value) && typeof (value as DecisionOption).label === "string";
}

/** The decision's questions, dropping any entry the agent sent malformed. */
function decisionQuestions(body: Body): DecisionQuestion[] {
  const items = Array.isArray(body.questions) ? (body.questions as unknown[]) : [];
  return items.flatMap((item) => {
    if (!item || typeof item !== "object") return [];
    const q = item as Record<string, unknown>;
    if (typeof q.question !== "string") return [];
    return [
      {
        question: q.question,
        header: str(q.header) || undefined,
        multiSelect: q.multiSelect === true,
        options: Array.isArray(q.options) ? q.options.filter(isOption) : [],
      },
    ];
  });
}

/** Only string actions the question itself offers (validate_answer checks them). */
function failureActions(body: Body): string[] {
  return Array.isArray(body.actions)
    ? body.actions.filter((a): a is string => typeof a === "string")
    : [];
}

/** Answer a question. `onError` is hook-level: TanStack runs it even when the
 * card unmounted mid-request (a live update removed it), unlike a per-call
 * `mutate(..., { onError })`. */
export function useAnswer(questionId: string, onError?: (error: Error) => void) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (answer: Answer) =>
      unwrap(
        api.POST("/api/questions/{question_id}/answer", {
          params: { path: { question_id: questionId } },
          body: { answer },
        }),
      ),
    onError: (error: Error) => onError?.(error),
    // Success or a 409 (answered elsewhere): refetch, so the card shows who answered.
    onSettled: () => {
      void client.invalidateQueries({ queryKey: keys.inbox });
      void client.invalidateQueries({ queryKey: keys.overview });
      void client.invalidateQueries({ queryKey: keys.question(questionId) });
    },
  });
}

interface Props {
  question: Question;
  /** The keyboard-selected card: `a` / `d` answer it (permission, approval). */
  focused?: boolean;
  showRunLink?: boolean;
  /** Clicking the card selects it (the questions page). */
  onSelect?: () => void;
  /** Called with every failed answer: the page can keep a 409 visible after the
   * refetch removes this card. */
  onAnswerError?: (question: Question, error: Error) => void;
}

export function QuestionCard({
  question,
  focused = false,
  showRunLink = true,
  onSelect,
  onAnswerError,
}: Props) {
  const answer = useAnswer(question.id, (error) => onAnswerError?.(question, error));
  const [reason, setReason] = useState("");
  const body = question.body;
  const pending = question.status === "pending";
  const yesNo = question.kind === "permission" || question.kind === "approval";
  const title = TITLES[question.kind] ?? question.kind;
  // After a success, nothing more is sent until the refetch shows the answer.
  const busy = answer.isPending || answer.isSuccess;
  const send = (value: Answer) => {
    if (!pending || busy) return;
    answer.mutate(value);
  };
  const decide = (allow: boolean) =>
    send({ allow, message: reason.trim() || (allow ? "" : DENIED) });
  useHotkeys({ a: () => decide(true), d: () => decide(false) }, focused && yesNo && pending);

  return (
    <article
      className={`card question${focused ? " focused" : ""}`}
      aria-label={`${title} question`}
      data-question-id={question.id}
      onClick={onSelect}
    >
      <header className="row">
        <strong>{title}</strong>
        {/* M4 Task 9: a workflow question has no run; it links its task. */}
        {showRunLink && question.run_id && (
          <Link className="muted small" to={`/runs/${question.run_id}`}>
            run {question.run_id}
          </Link>
        )}
        {showRunLink && !question.run_id && question.task_id && (
          <Link className="muted small" to={`/tasks/${question.task_id}`}>
            {question.task_title ?? question.task_id}
          </Link>
        )}
        {/* end M4 Task 9 */}
      </header>
      {yesNo && <ToolRequest body={body} />}
      {question.kind === "failure" && <Failure body={body} />}
      {question.kind === "routine" && <p>{str(body.question) || str(body.text)}</p>}
      {question.kind === "decision" && !pending && <DecisionSummary body={body} />}

      {!pending && (
        <p className="muted">
          {question.status === "cancelled"
            ? "Cancelled."
            : `Answered by ${question.answered_by ?? "?"} via ${question.answered_via ?? "?"}.`}
        </p>
      )}
      {pending && yesNo && (
        <>
          <input
            type="text"
            aria-label="Reason (optional)"
            placeholder="Reason (optional)"
            value={reason}
            onChange={(event) => setReason(event.target.value)}
          />
          <div className="actions">
            <button
              type="button"
              className="primary"
              disabled={busy}
              onClick={() => decide(true)}
            >
              Allow{focused && <kbd>a</kbd>}
            </button>
            <button
              type="button"
              className="danger"
              disabled={busy}
              onClick={() => decide(false)}
            >
              Deny{focused && <kbd>d</kbd>}
            </button>
          </div>
        </>
      )}
      {pending && question.kind === "failure" && (
        <FailureActions body={body} busy={busy} onSend={send} />
      )}
      {pending && question.kind === "decision" && (
        <DecisionForm body={body} disabled={busy} onSubmit={send} />
      )}
      {pending && question.kind === "routine" && (
        <p className="muted">The orchestrator answers routine questions.</p>
      )}
      {answer.error && (
        <p role="alert" className="error">
          {answerErrorMessage(answer.error)}
        </p>
      )}
    </article>
  );
}

function ToolRequest({ body }: { body: Body }) {
  const tool = str(body.tool);
  return (
    <>
      <p>{str(body.title) || (tool ? `${tool} needs your approval` : "Approve?")}</p>
      {tool && (
        <p className="small">
          Tool: <code>{tool}</code>
        </p>
      )}
      {body.input !== undefined && (
        <pre className="input">{JSON.stringify(body.input, null, 2)}</pre>
      )}
      {str(body.text) && <pre className="input">{str(body.text)}</pre>}
    </>
  );
}

function Failure({ body }: { body: Body }) {
  const limit = limitLine(body);
  return (
    <>
      <p>
        <code>{str(body.error_kind) || "error"}</code>
      </p>
      {str(body.detail) && <pre className="input">{str(body.detail)}</pre>}
      {limit && <p className="muted">{limit}</p>}
    </>
  );
}

// M3c Task 12: "retry on another account".
const RETRY_OTHER = "retry_other_account";

/** The accounts the run may move to: only strings the question listed
 * (validate_answer accepts only those). */
function otherAccounts(body: Body): string[] {
  return Array.isArray(body.other_accounts)
    ? body.other_accounts.filter((a): a is string => typeof a === "string" && a !== "")
    : [];
}

/** `weekly limit, resets <local time>` from the run's cooldown, or "". */
function limitLine(body: Body): string {
  const limit = body.limit;
  if (!limit || typeof limit !== "object") return "";
  const { kind, until } = limit as Record<string, unknown>;
  if (typeof kind !== "string" || typeof until !== "string") return "";
  const at = new Date(until);
  if (Number.isNaN(at.getTime())) return "";
  const when = at.toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
  return `${kind} limit, resets ${when}`;
}

/** One button per offered action (raw labels, as before M3c). "Retry on
 * another account" opens a choice of the listed accounts: nothing is sent
 * until one is picked, and it is hidden when the question lists none. */
function FailureActions({
  body,
  busy,
  onSend,
}: {
  body: Body;
  busy: boolean;
  onSend: (answer: Answer) => void;
}) {
  const [choosing, setChoosing] = useState(false);
  const groupId = useId();
  const others = otherAccounts(body);
  const actions = failureActions(body).filter((a) => a !== RETRY_OTHER || others.length > 0);
  return (
    <>
      <div className="actions">
        {actions.map((action) =>
          action === RETRY_OTHER ? (
            <button
              key={action}
              type="button"
              aria-expanded={choosing}
              aria-controls={groupId}
              disabled={busy}
              onClick={() => setChoosing((c) => !c)}
            >
              Retry on another account
            </button>
          ) : (
            <button key={action} type="button" disabled={busy} onClick={() => onSend({ action })}>
              {action}
            </button>
          ),
        )}
      </div>
      {/* Always on the page (hidden while collapsed) so aria-controls points
          at an element. */}
      {actions.includes(RETRY_OTHER) && (
        <div
          id={groupId}
          className="actions"
          role="group"
          aria-label="Retry on another account"
          hidden={!choosing}
        >
          {others.map((alias) => (
            <button
              key={alias}
              type="button"
              aria-label={`Retry on ${alias}`}
              disabled={busy}
              onClick={() => onSend({ action: RETRY_OTHER, account: alias })}
            >
              {alias}
            </button>
          ))}
        </div>
      )}
    </>
  );
}

function DecisionSummary({ body }: { body: Body }) {
  return (
    <ul>
      {decisionQuestions(body).map((q, i) => (
        <li key={i}>{q.question}</li>
      ))}
    </ul>
  );
}

function DecisionForm({
  body,
  disabled,
  onSubmit,
}: {
  body: Body;
  disabled: boolean;
  onSubmit: (answer: Answer) => void;
}) {
  const questions = decisionQuestions(body);
  const [chosen, setChosen] = useState<string[][]>(() => questions.map(() => []));
  const [other, setOther] = useState<string[]>(() => questions.map(() => ""));

  const toggle = (index: number, label: string, multi: boolean) =>
    setChosen((all) =>
      all.map((labels, i) => {
        if (i !== index) return labels;
        if (!multi) return [label];
        return labels.includes(label) ? labels.filter((l) => l !== label) : [...labels, label];
      }),
    );

  // "Other" text wins; multi-select labels are joined in the options' order.
  const value = (i: number): string => {
    const text = other[i]?.trim();
    if (text) return text;
    const picked = chosen[i] ?? [];
    return (questions[i]?.options ?? [])
      .map((o) => o.label)
      .filter((label) => picked.includes(label))
      .join(", ");
  };

  const complete = questions.length > 0 && questions.every((_, i) => value(i) !== "");

  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        if (!complete) return;
        const answers: Record<string, string> = {};
        questions.forEach((q, i) => {
          answers[q.question] = value(i);
        });
        onSubmit({ answers });
      }}
    >
      {questions.map((q, i) => (
        <fieldset key={i}>
          <legend>
            {q.header && <span className="muted">{q.header}: </span>}
            {q.question}
          </legend>
          {(q.options ?? []).map((option, k) => (
            <label key={k} className="option">
              <input
                type={q.multiSelect ? "checkbox" : "radio"}
                name={`q${i}`}
                checked={(chosen[i] ?? []).includes(option.label)}
                onChange={() => toggle(i, option.label, Boolean(q.multiSelect))}
              />
              <span>
                {option.label}
                {option.description && <span className="muted"> — {option.description}</span>}
              </span>
            </label>
          ))}
          <input
            type="text"
            aria-label={`Other answer to: ${q.question}`}
            placeholder="Other…"
            value={other[i] ?? ""}
            onChange={(event) =>
              setOther((all) => all.map((v, j) => (j === i ? event.target.value : v)))
            }
          />
        </fieldset>
      ))}
      <button type="submit" className="primary" disabled={disabled || !complete}>
        Answer
      </button>
    </form>
  );
}
