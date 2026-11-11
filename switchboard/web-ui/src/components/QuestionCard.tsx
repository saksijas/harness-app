import { type QueryClient, useMutation, useQueryClient } from "@tanstack/react-query";
import { useId, useRef, useState } from "react";
import { Link } from "react-router";
import { ApiError, api, unwrap } from "../api/client";
import { keys, useTask } from "../api/queries";
import { AlertIcon, RefreshIcon } from "./icons";
import type { Question } from "../api/types";
import actionLabels from "../../../src/switchboard/channels/action_labels.json";
import { type HotkeyInfo, useHotkeys } from "../lib/hotkeys";
// repolish final fix
const QUESTION_KEYS: HotkeyInfo = { scope: "question", labels: { a: "Allow this question", d: "Deny this question" } };
// end repolish final fix
import { type CompactRow, DecisionCard, MAX_CHOICES, resolvedText } from "./DecisionCard"; // repolish Task 19; Pair Task 26: CompactRow
// M4R Task 13
import {
  CAP_KINDS,
  CAP_WORDS,
  type CapKind,
  alias,
  amount,
  ident,
  labelFor,
  labelSet,
  num,
  pair,
  stepWord,
  tokens,
} from "../lib/m4r";
import { useConfirm } from "./ConfirmDialog";
import { plainError } from "./Notice";
// end M4R Task 13
import { Mockups, mockupsAt, shownCount } from "./Mockups"; // mockups Task 6
import { useNow } from "./PresetPicker"; // 075c: the deadline countdown
import type { Mockup } from "../api/types"; // mockups Task 6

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
  return error instanceof ApiError ? plainError(error) : "Network error — not sent";
}

/** A short name for the question: its title, else its tool, else its kind. */
export function questionLabel(question: Question): string {
  const body = question.body;
  return (
    str(body.title) ||
    str(body.tool) ||
    workflowTitle(question) || // M4 Task 19
    runTitle(question) || // M4R Task 13
    TITLES[question.kind] ||
    "A question" // repolish final fix (B-M4): never the raw kind
  );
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
// P2e Task 8: the one answer call and its refetches, shared with the command palette.
export function postAnswer(questionId: string, answer: Answer) {
  return unwrap(
    api.POST("/api/questions/{question_id}/answer", {
      params: { path: { question_id: questionId } },
      body: { answer },
    }),
  );
}

/** Success or a 409 (answered elsewhere): refetch, so the card shows who answered. */
export function refreshAfterAnswer(client: QueryClient, questionId: string) {
  void client.invalidateQueries({ queryKey: keys.inbox });
  void client.invalidateQueries({ queryKey: keys.approvals }); // P2e Task 6: the dock moves on at once
  void client.invalidateQueries({ queryKey: keys.overview });
  void client.invalidateQueries({ queryKey: keys.question(questionId) });
}
// end P2e Task 8

export function useAnswer(questionId: string, onError?: (error: Error) => void) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (answer: Answer) => postAnswer(questionId, answer),
    onError: (error: Error) => onError?.(error),
    onSettled: () => refreshAfterAnswer(client, questionId),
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
  /** plan view: a plan question links its whole plan (not on the plan page itself). */
  planLink?: boolean;
}

export function QuestionCard({
  question,
  focused = false,
  showRunLink = true,
  onSelect,
  onAnswerError,
  planLink = true, // plan view
}: Props) {
  const answer = useAnswer(question.id, (error) => onAnswerError?.(question, error));
  const [reason, setReason] = useState("");
  const body = question.body;
  const pending = question.status === "pending";
  // M4 Task 19: a workflow question (no run) is answered with an action,
  // never {allow}, and never by the a/d shortcuts.
  const workflow = !question.run_id && Boolean(question.workflow_id);
  const gate = workflow && question.kind === "approval" ? str(body.gate) : "";
  const compose = composeOf(question); // compose questions fix
  const limit = isLimit(compose); // compose limit questions fix
  // compose limit questions fix: a composed task's budget is a failure the
  // compose parts answer, never the delivery's failure parts.
  const failure = question.kind === "failure" && !limit;
  const yesNo = !workflow && (question.kind === "permission" || question.kind === "approval");
  const title =
    workflowTitle(question) ?? runTitle(question) ?? TITLES[question.kind] ?? "A question"; // M4R Task 13: runTitle; repolish final fix (B-M4)
  // M4R Task 13: a stall or cap question's own lines (as Telegram's).
  const m4r = failure ? failureLines(body, !workflow) : null;
  // end M4 Task 19
  // M4b final fix 6: a stack review's question cancels a review.
  const stack = isStackQuestion(question);
  // After a success, nothing more is sent until the refetch shows the answer.
  const busy = answer.isPending || answer.isSuccess;
  // 075c: Core answered it at its deadline; a later answer is a correction
  const autoAnswered =
    question.status === "answered" && question.answered_by === "core" && question.answered_via === "deadline";
  const send = (value: Answer) => {
    if ((!pending && !autoAnswered) || busy) return;
    answer.mutate(value);
  };
  const decide = (allow: boolean) =>
    send({ allow, message: reason.trim() || (allow ? "" : DENIED) });
  // repolish final fix: on the registry, so one dispatch decides ("g a" never allows)
  useHotkeys({ a: () => decide(true), d: () => decide(false) }, focused && yesNo && pending, QUESTION_KEYS);
  // end repolish final fix

  return (
    <article
      className={`card question${focused ? " focused" : ""}${question.kind === "failure" ? " failure" : ""}`}
      aria-label={`${title} question`}
      data-question-id={question.id}
      onClick={onSelect}
    >
      <header className="row">
        {question.kind === "failure" && (
          <span className="alert-circle">
            <AlertIcon size={16} />
          </span>
        )}
        <strong className="question-title">{title}</strong>
        {failure && !m4r && (
          <span className="pill err">{str(body.error_kind) || "error"}</span>
        )}
        {/* M4 Task 9: a workflow question has no run; it links its task. */}
        {showRunLink && question.run_id && (
          <Link className="muted small" to={`/runs/${question.run_id}`}>
            Open run
          </Link>
        )}
        {showRunLink && !question.run_id && question.task_id && (
          <Link className="muted small" to={`/tasks/${question.task_id}`}>
            {question.task_title ?? "Open task"}
          </Link>
        )}
        {/* end M4 Task 9 */}
      </header>
      {yesNo && <ToolRequest body={body} />}
      {/* M4R Task 13: a stall or cap question reads its facts; a hook
          question adds its output tail or the hooks it refused (as text). */}
      {failure && !m4r && <Failure body={body} />}
      {m4r && <FailureFacts facts={m4r} />}
      {failure && <HookFacts body={body} />}
      {/* end M4R Task 13 */}
      {/* M4 Task 19 */}
      {failure && workflow && <CapDetails body={body} />}
      {gate === "plan" && <PlanGate question={question} />}
      {gate === "agent_config" && <AgentConfig body={body} />}
      {/* M4b Task 16: a stack review's agent-config gate (same body shape). */}
      {gate === "stack_config" && <AgentConfig body={body} />}
      {question.kind === "routine" && <Routine body={body} mockups={question.mockups} />}
      {/* end M4 Task 19 */}
      {/* compose questions fix */}
      {compose === "ask" && <ComposeAsk body={body} />}
      {/* 075c: the deadline countdown and the default */}
      {pending && compose === "ask" && str(body.deadline_at) && (
        <ComposeDeadline body={body} eligible={question.auto_answer_eligible === true} />
      )}
      {compose === "plan" && <ComposePlan body={body} taskId={planLink ? question.task_id : null} />} {/* plan view: taskId */}
      {limit && <ComposeLimit question={question} />}
      {/* end compose questions fix */}
      {question.kind === "decision" && !pending && (
        <DecisionSummary body={body} mockups={question.mockups} />
      )}

      {/* 075c: Core answered at the deadline; the operator may correct it */}
      {autoAnswered && (
        <p className="muted auto-answered">
          Core auto-answered with “{str(body.default_answer)}” (deadline passed). Reply to change it.
        </p>
      )}
      {autoAnswered && !answer.isSuccess && compose === "ask" && (
        <ComposeAskAnswer body={body} busy={busy} onSend={send} />
      )}
      {autoAnswered && answer.isSuccess && <p className="muted">Correction sent to the task.</p>}
      {!pending && !autoAnswered && (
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
      {pending && failure && !workflow && (
        <FailureActions body={body} busy={busy} onSend={send} />
      )}
      {/* M4 Task 19: failure, cap and agent-config questions of a workflow. */}
      {pending && workflow && (failure || gate === "agent_config") && (
        <WorkflowActions
          body={body}
          busy={busy}
          onSend={send}
          confirm={stack ? STACK_CONFIRM : CONFIRM}
          kind={stack ? "review_stack" : undefined}
        />
      )}
      {/* M4b Task 16: Allow / Cancel with Telegram's labels (shared table). */}
      {pending && workflow && gate === "stack_config" && (
        <WorkflowActions body={body} busy={busy} onSend={send} confirm={STACK_CONFIRM} kind="review_stack" />
      )}
      {/* end M4 Task 19 */}
      {pending && question.kind === "decision" && (
        <DecisionForm body={body} mockups={question.mockups} disabled={busy} onSubmit={send} />
      )}
      {/* M4 Task 19: an escalated routine question is the operator's. */}
      {pending && question.kind === "routine" && body.escalated === true && (
        <RoutineAnswer busy={busy} onSend={send} />
      )}
      {pending && question.kind === "routine" && body.escalated !== true && (
        <p className="muted">The orchestrator answers routine questions.</p>
      )}
      {/* end M4 Task 19 */}
      {/* compose questions fix */}
      {pending && compose === "ask" && <ComposeAskAnswer body={body} busy={busy} onSend={send} />}
      {pending && compose === "plan" && <ComposeActions body={body} busy={busy} onSend={send} />}
      {pending && limit && <ComposeActions body={body} busy={busy} onSend={send} />}
      {/* end compose questions fix */}
      {answer.error && (
        <p role="alert" className="error">
          {answerErrorMessage(answer.error)}
        </p>
      )}
    </article>
  );
}

const SPLIT = /\s*(?:&&|;|\n)\s*/;

function oneLine(value: unknown, cap = 200): string {
  const raw = typeof value === "string" ? value : (JSON.stringify(value) ?? "");
  const text = raw.split(/\s+/).filter(Boolean).join(" ");
  return text.length <= cap ? text : `${text.slice(0, cap - 1)}…`;
}

function preview(text: string, mark: string, max = 40): string[] {
  const rows = text.split("\n").map((r) => mark + r);
  return rows.length > max
    ? [...rows.slice(0, max), `…(${rows.length - max} more lines)`]
    : rows;
}

/** A tool request as a heading, the agent's description and a block. It is
 * all agent text, rendered as React text only (never HTML or Markdown). */
export function describeTool(
  tool: string,
  input: unknown,
): { heading: string; note: string; lines: string[] } {
  const data = (input && typeof input === "object" ? input : {}) as Body;
  const note = str(data.description) ? oneLine(data.description, 300) : "";
  const path = oneLine(data.file_path ?? data.path ?? "");
  if (tool === "Bash" && typeof data.command === "string") {
    return {
      heading: "Agent wants to run a command",
      note,
      lines: data.command
        .split(SPLIT)
        .filter((c) => c.trim())
        .map((c) => `$ ${c}`),
    };
  }
  if ((tool === "Edit" || tool === "MultiEdit") && path) {
    const edits = Array.isArray(data.edits) ? (data.edits as Body[]) : [data];
    const lines = edits.flatMap((e) => [
      ...(typeof e.old_string === "string" ? preview(e.old_string, "- ") : []),
      ...(typeof e.new_string === "string" ? preview(e.new_string, "+ ") : []),
    ]);
    return { heading: `Agent wants to edit ${path}`, note: "", lines };
  }
  if (tool === "Write" && path) {
    const lines = typeof data.content === "string" ? preview(data.content, "+ ") : [];
    return { heading: `Agent wants to write ${path}`, note: "", lines };
  }
  if (tool === "Read" || tool === "Glob" || tool === "Grep") {
    const target = [oneLine(data.pattern ?? ""), path].filter(Boolean).join(" in ");
    return { heading: `Agent wants to read ${target || "files"}`, note, lines: [] };
  }
  return {
    heading: `Agent wants to use ${oneLine(tool, 60) || "a tool"}`,
    note: "",
    lines: Object.entries(data).map(([k, v]) => `${oneLine(k, 40)}: ${oneLine(v)}`),
  };
}

function ToolRequest({ body }: { body: Body }) {
  const tool = str(body.tool);
  const d = describeTool(tool, body.input);
  const title = str(body.title) ? oneLine(body.title) : "";
  return (
    <>
      <p>{d.heading}</p>
      {title && <p className="small">{title}</p>}
      {tool && (
        <p className="small">
          Tool: <code>{tool}</code>
        </p>
      )}
      {d.note && <p className="small">{d.note}</p>}
      {d.lines.length > 0 && <pre className="input">{d.lines.join("\n")}</pre>}
      {str(body.text) && <pre className="input">{str(body.text)}</pre>}
    </>
  );
}

function Failure({ body }: { body: Body }) {
  const limit = limitLine(body);
  return (
    <>
      {str(body.detail) && <FailureLog text={str(body.detail)} />}
      {limit && <p className="muted">{limit}</p>}
    </>
  );
}

const LOG_LINES = 4;

/** The error log: at most four lines until expanded. Agent text, shown as
 * React text only. */
export function FailureLog({ text }: { text: string }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const long = text.split("\n").length > LOG_LINES || text.length > 320;
  return (
    <>
      <pre id={id} className={open || !long ? "log" : "log clamped"}>
        {text}
      </pre>
      {long && (
        <button
          type="button"
          className="log-toggle"
          aria-expanded={open}
          aria-controls={id}
          onClick={() => setOpen((o) => !o)}
        >
          {open ? "Show less" : "Show more"}
        </button>
      )}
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
  // M4R Task 13: a body with its own label set (a manual run's stall or cap
  // question) reads Telegram's labels; the recommended action is primary.
  const own = labelSet(body) !== undefined;
  const label = (action: string) => (own ? labelFor(action, { body }) : action);
  const primary = (action: string) => (own && action === str(body.recommended) ? "primary" : undefined);
  // end M4R Task 13
  return (
    <>
      <div className="actions">
        {actions.map((action) =>
          action === RETRY_OTHER ? (
            <button
              key={action}
              type="button"
              className={primary(action)}
              aria-expanded={choosing}
              aria-controls={groupId}
              disabled={busy}
              onClick={() => setChoosing((c) => !c)}
            >
              {own ? label(action) : "Retry on another account"}
            </button>
          ) : (
            <button
              key={action}
              type="button"
              className={primary(action)}
              disabled={busy}
              onClick={() => onSend({ action })}
            >
              {action === "retry" && <RefreshIcon size={14} />}
              <span className="cap">{label(action)}</span>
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

function DecisionSummary({ body, mockups }: { body: Body; mockups?: Mockup[] }) {
  return (
    <ul>
      {decisionQuestions(body).map((q, i) => (
        <li key={i}>
          {q.question}
          {/* mockups Task 6: the question's and its options' */}
          <Mockups mockups={(mockups ?? []).filter((m) => m.question === i)} />
        </li>
      ))}
    </ul>
  );
}

function DecisionForm({
  body,
  mockups, // mockups Task 6
  disabled,
  onSubmit,
}: {
  body: Body;
  mockups?: Mockup[];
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

  // fullaccess multipick: multi-select labels are joined in the options'
  // order; free text goes alongside the picks ("a, b — text"), or alone.
  const value = (i: number): string => {
    const text = other[i]?.trim() ?? "";
    const picked = chosen[i] ?? [];
    const labels = (questions[i]?.options ?? [])
      .map((o) => o.label)
      .filter((label) => picked.includes(label))
      .join(", ");
    return labels && text ? `${labels} — ${text}` : labels || text;
  };
  // end fullaccess multipick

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
          <Mockups mockups={mockupsAt(mockups, i, null)} /> {/* mockups Task 6 */}
          {(q.options ?? []).map((option, k) => (
            <div key={k} className="option-row">
              <label className="option">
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
              {/* mockups Task 6: outside the label, so a thumbnail never picks the option */}
              <Mockups mockups={mockupsAt(mockups, i, k)} />
            </div>
          ))}
          <input
            type="text"
            aria-label={`Other answer to: ${q.question}`}
            placeholder="Other, or a note with your picks…" // fullaccess multipick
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

// M4 Task 19: workflow questions (plan gate, agent-config gate, failures and
// the cycle cap) and escalated routine questions. Answers follow
// workflow/questions.py: {action} (plus an optional `note` for a retry);
// a routine answer is {text}.

const WORKFLOW_TITLES: Record<string, string> = {
  plan: "Plan approval",
  // M4S Task 18: the gate covers CI config too (spec §2 wording).
  agent_config: "Agent or CI configuration",
  // end M4S Task 18
  cycle_cap: "Correction cap reached",
  // M4b Task 16. M4S final fix E (was M4S Task 18's "Agent or CI ..."): a
  // stack gate holds the reviewing agent's configuration only.
  stack_config: "Agent configuration in the stack",
  // end M4S final fix E
  // M4R Task 13
  stalled: "Delivery stalled",
  budget: "Budget cap reached",
  hook_failed: "Hook failed",
  hook_config: "Agent hooks changed",
  // end M4R Task 13
};

/** M4b final fix 6: a question of a stack review's workflow (its kind, or
 * the stack gate for a server that does not send the kind yet). */
function isStackQuestion(question: Question): boolean {
  return question.workflow_kind === "review_stack" || question.body.gate === "stack_config";
}

function workflowTitle(question: Question): string | undefined {
  if (question.run_id || !question.workflow_id) return undefined;
  const body = question.body;
  const compose = composeOf(question); // compose questions fix
  if (compose) return composeTitle(compose);
  if (question.kind === "approval") return WORKFLOW_TITLES[str(body.gate)];
  if (question.kind === "failure" && isStackQuestion(question)) return "Stack review failed";
  if (question.kind === "failure") return WORKFLOW_TITLES[str(body.error_kind)] ?? "Delivery failed";
  return undefined;
}

/** Clear labels for the workflow actions; unknown ones keep their name. */
// M4 final product: the one action-label table, shared with Telegram
// (switchboard/channels/render.py reads the same file).
const ACTION_LABELS: Record<string, string> = actionLabels;

/** M4b final fix 6: a workflow kind's own label (`review_stack.cancel`)
 * before the shared one, as Telegram does. */
export function actionLabel(action: string, kind?: string, body?: Body): string {
  // M4R Task 13: with a body, its label set and Extend's percent too
  // (lib/m4r reads this same table, as render.labelled does).
  if (body !== undefined) return labelFor(action, { kind, body });
  // end M4R Task 13
  return (kind && ACTION_LABELS[`${kind}.${action}`]) || ACTION_LABELS[action] || action;
}

const CONFIRM: Record<string, string> = {
  publish_draft:
    "This opens a draft PR marked not approved: the reviewer has not approved this code. Publish it?",
  // M4 final product: publishing over a moved target is confirmed too.
  publish_anyway:
    "The target branch moved since this candidate was validated. Publish the PR anyway, without rebuilding on the new base?",
  cancel: "Cancel this delivery? Nothing more is built or published.",
};

// M4b Task 16: cancelling a stack review stops a review, not a delivery.
const STACK_CONFIRM: Record<string, string> = {
  cancel: "Cancel this stack review? Nothing more is reviewed.",
};

const NOTE_ACTIONS = ["retry_step", "retry_validation"];

function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : [];
}

function WorkflowActions({
  body,
  busy,
  onSend,
  confirm = CONFIRM, // M4b Task 16
  kind, // M4b final fix 6
}: {
  body: Body;
  busy: boolean;
  onSend: (answer: Answer) => void;
  confirm?: Record<string, string>;
  kind?: string;
}) {
  const [note, setNote] = useState("");
  const actions = failureActions(body);
  const ask = useConfirm();
  const go = (action: string) => {
    const text = note.trim();
    onSend(NOTE_ACTIONS.includes(action) && text ? { action, note: text } : { action });
  };
  const send = (action: string) => {
    const question = confirm[action];
    if (!question) return go(action);
    void ask
      .confirm({ title: "Please confirm", consequence: question, confirmLabel: actionLabel(action, kind, body) })
      .then((ok) => {
        if (ok) go(action);
      });
  };
  return (
    <>
      {ask.dialog}
      {actions.some((a) => NOTE_ACTIONS.includes(a)) && (
        <input
          type="text"
          aria-label="Note for the retry (optional)"
          placeholder="Note for the retry (optional)"
          maxLength={2000}
          value={note}
          onChange={(event) => setNote(event.target.value)}
        />
      )}
      <div className="actions">
        {actions.map((action) => (
          <button
            key={action}
            type="button"
            className={action === "cancel" ? "danger" : action === "publish_draft" || action === "publish_anyway" ? "warn" : recommendedClass(body, action) /* M4R Task 13 */}
            disabled={busy}
            onClick={() => send(action)}
          >
            {actionLabel(action, kind, body) /* M4R Task 13: the body's labels */}
          </button>
        ))}
      </div>
    </>
  );
}

/** The cap question's plain summary, unresolved findings and the agent
 * configuration a draft would publish (plan review I6). */
function CapDetails({ body }: { body: Body }) {
  const packets = Array.isArray(body.packets) ? (body.packets as Body[]) : [];
  const paths = stringList(body.agent_config_paths);
  return (
    <>
      {str(body.summary_plain) && <p>{str(body.summary_plain)}</p>}
      {packets.length > 0 && (
        <ul className="small unresolved" aria-label="Unresolved findings">
          {packets.map((p, i) => (
            <li key={i}>
              {str(p.summary_plain)}
              {str(p.file) && (
                <>
                  {" "}
                  <code>
                    {str(p.file)}
                    {typeof p.line_start === "number" ? `:${p.line_start}` : ""}
                  </code>
                </>
              )}
            </li>
          ))}
        </ul>
      )}
      {paths.length > 0 && (
        <>
          {/* M4S Task 18: agent or CI configuration wording (spec §2) */}
          <p className="small warn">
            A draft would also publish agent or CI configuration (you are asked to allow it first):
          </p>
          <ul className="small paths" aria-label="Agent or CI configuration a draft would publish">
            {paths.map((p) => (
              <li key={p}>
                <code>{p}</code>
              </li>
            ))}
          </ul>
        </>
      )}
    </>
  );
}

/** " (v2)": the plan version the plan page shows, or "" before it is known. */
function usePlanVersion(question: Question): string {
  // M4 final product: the plan page shows the latest version (an operator
  // edit after the gate was asked adds one), so the link names that version;
  // the gate's own version until the task is read.
  const task = useTask(question.task_id ?? "");
  const d = task.data?.delivery;
  const latest = d?.plans.find((p) => p.id === d.latest_plan_id)?.version;
  const shown = typeof latest === "number" ? latest : question.body.version;
  return typeof shown === "number" ? ` (v${shown})` : "";
}

function PlanGate({ question }: { question: Question }) {
  const body = question.body;
  const version = usePlanVersion(question);
  return (
    <>
      {str(body.summary_plain) && <p>{str(body.summary_plain)}</p>}
      <Mockups mockups={question.mockups} /> {/* mockups Task 6: the plan's */}
      {question.task_id && (
        <p>
          <Link to={`/tasks/${question.task_id}/plan`}>Open the plan{version}</Link>
        </p>
      )}
    </>
  );
}

function AgentConfig({ body }: { body: Body }) {
  const stats = new Map(
    (Array.isArray(body.diff_stat) ? (body.diff_stat as Body[]) : []).map((s) => [str(s.path), s]),
  );
  return (
    <>
      {str(body.detail) && <p>{str(body.detail)}</p>}
      {/* M4S Task 18: agent or CI configuration wording (spec §2) */}
      <ul className="small paths" aria-label="Agent or CI configuration paths">
        {stringList(body.paths).map((path) => {
          const s = stats.get(path);
          const added = typeof s?.added === "number" ? ` +${s.added}` : "";
          const deleted = typeof s?.deleted === "number" ? ` −${s.deleted}` : "";
          return (
            <li key={path}>
              <code>{path}</code>
              {added}
              {deleted}
            </li>
          );
        })}
      </ul>
    </>
  );
}

function Routine({ body, mockups }: { body: Body; mockups?: Mockup[] }) {
  const options = stringList(body.options);
  return (
    <>
      <p>{str(body.question) || str(body.text)}</p>
      {str(body.context) && <p className="muted small">{str(body.context)}</p>}
      {options.length > 0 && <p className="small">Options: {options.join(" | ")}</p>}
      <Mockups mockups={mockups} /> {/* mockups Task 6 */}
      {body.escalated === true && (
        <p className="small warn">
          Escalated to you{str(body.note) && `: ${str(body.note)}`}
        </p>
      )}
    </>
  );
}

function RoutineAnswer({ busy, onSend }: { busy: boolean; onSend: (answer: Answer) => void }) {
  const [text, setText] = useState("");
  const ready = text.trim() !== "";
  return (
    <form
      onSubmit={(event) => {
        event.preventDefault();
        if (ready) onSend({ text: text.trim() });
      }}
    >
      <textarea
        aria-label="Your answer"
        rows={3}
        maxLength={8000}
        value={text}
        onChange={(event) => setText(event.target.value)}
      />
      <button type="submit" className="primary" disabled={busy || !ready}>
        Send answer
      </button>
    </form>
  );
}
// end M4 Task 19

// compose questions fix: a composed task's operator questions
// (compose/questions.py) are workflow approvals with `body.compose`, not
// `body.gate`. Answers follow compose.questions.validate: an ask is
// {action: "answer", choice} (one of body.options) or {action: "answer",
// text}; a plan is {action: "approve" | "stop"} or {action: "comment", text}.

const COMPOSE_TITLES: Record<string, string> = {
  ask: "Question from the orchestrator",
  plan: "Plan approval",
  // compose limit questions fix (compose/caps.py)
  idle: "Task idle",
  cap: "Turn limit reached",
  budget: "Budget reached",
  wakes: "Waking the orchestrator often", // 057 D4
};

/** Telegram's words (channels/render.py COMPOSE_LABELS, LIMIT_LABELS). */
const COMPOSE_LABELS: Record<string, string> = {
  approve: "Approve",
  comment: "Comment",
  stop: "Stop",
  extend: "Extend", // compose limit questions fix
  resume: "Resume",
  continue: "Continue", // 057 D4
  pause: "Pause",
};

const COMPOSE_CONFIRM: Record<string, string> = {
  stop: "Stop this task? This cancels the task and stops its agents.",
};

const COMPOSE_TEXT_MAX = 2000; // compose/questions.py COMMENT_MAX

function composeLabel(action: string, body?: Body): string {
  // 068 Task 4: the budget's own words (channels/render.py LIMIT_LABELS)
  if (body && str(body.compose) === "budget") {
    if (action === "stop") return "Drop";
    if (action === "extend") {
      const extend = body.extend;
      const percent =
        extend && typeof extend === "object" && !Array.isArray(extend) ? num((extend as Body).percent) : undefined;
      return `Raise cap +${percent ?? 50}%`;
    }
  }
  // end 068 Task 4
  return COMPOSE_LABELS[action] ?? sentenceCase(action); // compose limit questions fix
}

/** compose limit questions fix: a composed task's question kind ("ask",
 * "plan", "idle", "cap", "budget" or one this page does not know yet), else
 * "". The budget question is a failure; the rest are approvals. */
function composeOf(question: Question): string {
  if (question.run_id || !question.workflow_id) return "";
  if (question.kind !== "approval" && question.kind !== "failure") return "";
  return str(question.body.compose);
}

// compose limit questions fix: every compose kind but ask and plan is
// answered with one of body.actions; an unknown kind is never blank.
function isLimit(compose: string): boolean {
  return compose !== "" && compose !== "ask" && compose !== "plan";
}

function composeTitle(compose: string): string {
  return COMPOSE_TITLES[compose] ?? `Task question (${compose})`;
}

function sentenceCase(word: string): string {
  const text = word.replace(/_/g, " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/** The question's plain sentence; a row raised before the server sent
 * summary_plain gets the same sentence from its own keys. */
function composeSummary(question: Question): string {
  const body = question.body;
  const said = str(body.summary_plain);
  if (said) return said;
  const title = str(body.task_title) || question.task_title || "";
  const Title = title || "This task";
  switch (str(body.compose)) {
    case "idle":
      return `Every agent on ${title || "this task"} is idle and nothing is waiting. Resume the task or stop it?`;
    case "cap": {
      const turns = num(body.turns);
      const cap = num(body.turn_cap);
      const used = turns !== undefined && cap !== undefined ? `used ${turns} of its ${cap}` : "used all its";
      return `${Title} ${used} orchestrator turns. Extend the turn limit or stop the task?`;
    }
    case "budget":
      return str(body.detail) || `${Title} reached its budget. Raise the cap or drop the task?`;
    default:
      return "";
  }
}

const FACTS_HIDDEN = new Set(["compose", "actions", "summary_plain", "task_id", "task_title"]);

/** An unknown kind's body, as key/values (never blank). */
function composeFacts(body: Body): [string, string][] {
  return Object.entries(body)
    .filter(([key, value]) => !FACTS_HIDDEN.has(key) && value !== null && value !== undefined)
    .map(([key, value]) => [key, oneLine(value)]);
}

function ComposeLimit({ question }: { question: Question }) {
  const summary = composeSummary(question);
  const facts = str(question.body.compose) in COMPOSE_TITLES ? [] : composeFacts(question.body);
  return (
    <>
      {summary && <p>{summary}</p>}
      {facts.length > 0 && (
        <dl className="small compose-facts">
          {facts.map(([key, value]) => (
            <div key={key}>
              <dt>{key}</dt>
              <dd>{value}</dd>
            </div>
          ))}
        </dl>
      )}
    </>
  );
}
// end compose limit questions fix

function ComposeAsk({ body }: { body: Body }) {
  return <p>{str(body.question)}</p>;
}

/** The plan's summary, its file (plan_ref is "<task id>:<path>") and commit. */
function ComposePlan({ body, taskId }: { body: Body; taskId?: string | null }) { // plan view: taskId
  const ref = str(body.plan_ref);
  const path = ref.slice(ref.indexOf(":") + 1);
  const commit = str(body.plan_commit).slice(0, 12);
  return (
    <>
      {str(body.summary_plain) && <p>{str(body.summary_plain)}</p>}
      {path && (
        <p className="small">
          Plan: <code>{path}</code>
          {commit && (
            <>
              {" at "}
              <code>{commit}</code>
            </>
          )}
        </p>
      )}
      {/* plan view: the whole text, read before the actions below */}
      {taskId && (
        <p>
          <Link className="read-plan" to={`/tasks/${taskId}/plan`}>
            Read the whole plan<span aria-hidden="true"> ›</span>
          </Link>
        </p>
      )}
      {/* end plan view */}
    </>
  );
}

// 075c: "Deadline in 12 min · Default: X" (minutes, then hours).
export function deadlineLeft(deadlineAt: string, now: number): string {
  const ms = Date.parse(deadlineAt) - now;
  if (Number.isNaN(ms)) return "";
  if (ms <= 0) return "Deadline passed";
  const minutes = Math.max(1, Math.round(ms / 60_000));
  if (minutes < 60) return `Deadline in ${minutes} min`;
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return `Deadline in ${hours} h${rest ? ` ${rest} min` : ""}`;
}

// 075c fix: "Core may answer" only when the server says it would (the flag
// on and outside the exclusion list), never from the agent's label.
function ComposeDeadline({ body, eligible }: { body: Body; eligible: boolean }) {
  const now = useNow(30_000);
  const left = deadlineLeft(str(body.deadline_at), now);
  const fallback = str(body.default_answer);
  if (!left) return null;
  return (
    <p className="small muted question-deadline">
      {left}
      {fallback && (
        <>
          {" · Default: "}
          <strong>{fallback}</strong>
          {eligible ? " (low risk: Core may answer with it)" : ""}
        </>
      )}
    </p>
  );
}

function ComposeAskAnswer({ body, busy, onSend }: { body: Body; busy: boolean; onSend: (answer: Answer) => void }) {
  const [text, setText] = useState("");
  const ready = text.trim() !== "";
  return (
    <>
      <div className="actions">
        {stringList(body.options).map((choice) => (
          <button key={choice} type="button" disabled={busy} onClick={() => onSend({ action: "answer", choice })}>
            {choice}
          </button>
        ))}
      </div>
      <form
        onSubmit={(event) => {
          event.preventDefault();
          if (ready) onSend({ action: "answer", text: text.trim() });
        }}
      >
        <textarea
          aria-label="Your reply"
          placeholder="Or reply in words"
          rows={3}
          maxLength={COMPOSE_TEXT_MAX}
          value={text}
          onChange={(event) => setText(event.target.value)}
        />
        <button type="submit" className="primary" disabled={busy || !ready}>
          Send reply
        </button>
      </form>
    </>
  );
}

/** One button per body.action (a plan's Comment takes its text). */
function ComposeActions({ body, busy, onSend }: { body: Body; busy: boolean; onSend: (answer: Answer) => void }) {
  const [text, setText] = useState("");
  const ask = useConfirm();
  const actions = failureActions(body);
  const send = (action: string) => {
    if (action === "comment") return onSend({ action, text: text.trim() });
    const question = COMPOSE_CONFIRM[action];
    if (!question) return onSend({ action });
    void ask
      .confirm({ title: "Please confirm", consequence: question, confirmLabel: composeLabel(action, body) })
      .then((ok) => {
        if (ok) onSend({ action });
      });
  };
  return (
    <>
      {ask.dialog}
      {actions.includes("comment") && (
        <textarea
          aria-label="Comment on the plan"
          placeholder="Comment on the plan"
          rows={3}
          maxLength={COMPOSE_TEXT_MAX}
          value={text}
          onChange={(event) => setText(event.target.value)}
        />
      )}
      <div className="actions">
        {actions.map((action) => (
          <button
            key={action}
            type="button"
            className={composeTone(action, actions)}
            disabled={busy || (action === "comment" && text.trim() === "")}
            onClick={() => send(action)}
          >
            {composeLabel(action, body)}
          </button>
        ))}
      </div>
    </>
  );
}
/** The first action that is not Stop or Comment is the primary one. */
function composeTone(action: string, actions: string[]): "primary" | "danger" | undefined {
  if (action === "stop") return "danger";
  return action === actions.find((a) => a !== "stop" && a !== "comment") ? "primary" : undefined;
}
// end compose questions fix

// M4R Task 13: stall, cap and hook questions (spec §6, §7.4, §9.2, §10).
// The cause line, the one action that unblocks it, the cap numbers and the
// top runs read exactly as on Telegram (channels/render.py failure_lines),
// from Core's facts only. The plan entries are never shown (a restart's
// input carries the stalled step's). A hook's output tail and a planted
// hook's command are builder-written: plain text, in their own boxes.

/** A manual run's stall or cap question has its own title. */
function runTitle(question: Question): string | undefined {
  if (!question.run_id || question.kind !== "failure") return undefined;
  const body = question.body;
  if (body.error_kind === "stalled" && isRecord(body.stall)) return "Run stalled";
  if (body.error_kind === "budget" && isRecord(body.cap)) return "Budget cap reached";
  return undefined;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

/** The recommended action (listed first by Core) is the primary button. */
function recommendedClass(body: Body, action: string): string | undefined {
  return labelSet(body) !== undefined && action === str(body.recommended) ? "primary" : undefined;
}

interface Facts {
  lines: string[];
  top: string[];
}

const MAX_EARLIER = 5;

function line(value: unknown): string {
  return String(value).split(/\s+/).filter(Boolean).join(" ").slice(0, 400);
}

/** render.failure_lines: a stall or cap question's lines, else null. */
function failureLines(body: Body, run: boolean): Facts | null {
  if (body.error_kind === "stalled" && isRecord(body.stall)) return stallLines(body, body.stall, run);
  if (body.error_kind === "budget" && isRecord(body.cap)) return capLines(body, body.cap);
  return null;
}

function stallLines(body: Body, stall: Record<string, unknown>, run: boolean): Facts {
  const cause = ident(stall.cause) ?? "stalled";
  const seq = typeof stall.seq === "number" && stall.seq >= 1 ? stall.seq : 1;
  const detail = line(str(body.detail));
  const unblock = isRecord(body.unblock) ? body.unblock : undefined;
  const raw = unblock ? unblock.sentence : body.sentence;
  const sentence = typeof raw === "string" ? line(raw) : "";
  let head = run
    ? `Run stalled${seq > 1 ? " again" : ""} (${cause}): ${detail}`
    : sentence && detail.endsWith(` ${sentence}`)
      ? detail.slice(0, -(sentence.length + 1))
      : detail;
  if (!head.endsWith(".") && !head.endsWith(")")) head += ".";
  const lines = [`⛔ ${head}`];
  const recommended = body.recommended;
  if (sentence && typeof recommended === "string" && failureActions(body).includes(recommended)) {
    lines.push(`Most likely fix: ${labelFor(recommended, { body })}. ${sentence}`);
  } else if (sentence && ident(recommended)) {
    const name = String(recommended).replace(/_/g, " ");
    lines.push(`Most likely fix: ${name.charAt(0).toUpperCase()}${name.slice(1)}. ${sentence}`);
  } else if (sentence) {
    lines.push(sentence);
  }
  const previous = Array.isArray(stall.previous) ? stall.previous.slice(0, MAX_EARLIER) : [];
  const earlier = previous.flatMap((p) =>
    isRecord(p) && typeof p.seq === "number" && p.seq >= 1 ? [`#${p.seq} ${ident(p.cause) ?? "stalled"}`] : [],
  );
  if (earlier.length) lines.push(`Earlier stalls: ${earlier.join(", ")}`);
  return { lines, top: [] };
}

function costNote(body: Body): string {
  const note = body.cost_note;
  return typeof note === "string" && note.startsWith("cost incomplete") ? ` (${line(note).slice(0, 100)})` : " (cost incomplete)";
}

function capLines(body: Body, cap: Record<string, unknown>): Facts | null {
  const kind = cap.kind as CapKind;
  const used = num(cap.used);
  const allowed = num(cap.cap);
  if (!CAP_KINDS.includes(kind) || used === undefined || allowed === undefined) return null;
  const budget = isRecord(body.budget) ? body.budget : {};
  const complete = budget.cost_complete !== false;
  let head = `⛔ ${CAP_WORDS[kind]} reached: ${pair(kind, used, allowed)}`;
  if (kind === "cost_usd" && !complete) head += costNote(body);
  const lines = [`${head}.`];
  lines.push(body.reached === "start" ? "The step was not started." : "The run was stopped; its worktree is kept.");
  const extend = isRecord(body.extend) ? body.extend : {};
  const more = num(extend.amount);
  if (extend.kind === kind && more !== undefined) {
    const p = extend.percent;
    const share = typeof p === "number" && Number.isInteger(p) && p > 0 && p <= 1000 ? ` (${p}%)` : "";
    lines.push(`Extend adds ${amount(kind, more)}${share}.`);
  }
  const words: Record<CapKind, string> = { minutes: "Agent time", tokens: "tokens", cost_usd: "cost" };
  const others = CAP_KINDS.flatMap((other) => {
    const part = budget[other];
    if (other === kind || !isRecord(part)) return [];
    const got = num(part.used);
    if (got === undefined) return [];
    let text = pair(other, got, num(part.cap), false);
    if (other === "cost_usd" && !complete) text += costNote(body);
    return [`${words[other]}: ${text}`];
  });
  if (others.length) lines.push(others.join(" · "));
  const top = (Array.isArray(body.top_runs) ? body.top_runs.slice(0, 3) : []).flatMap((r) => {
    if (!isRecord(r) || typeof r.tokens !== "number" || r.tokens < 0) return [];
    return [`${stepWord(r.step_kind)} · ${alias(r.account) ?? "no account"} · ${tokens(r.tokens)} tokens`];
  });
  return { lines, top };
}

function FailureFacts({ facts }: { facts: Facts }) {
  return (
    <div className="m4r-facts">
      {facts.lines.map((text, i) => (
        <p key={i} className={i === 0 ? "cause" : "small"}>
          {text}
        </p>
      ))}
      {facts.top.length > 0 && (
        <>
          <p className="small muted">Top runs by tokens:</p>
          <ul className="small" aria-label="Top runs by tokens">
            {facts.top.map((text, i) => (
              <li key={i}>{text}</li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}

interface ShownHook {
  source: string;
  event: string;
  matcher: string | null;
  command: string;
}

function shownHooks(value: unknown): ShownHook[] {
  return (Array.isArray(value) ? value : []).flatMap((h) =>
    isRecord(h) && typeof h.source === "string" && typeof h.command === "string"
      ? [{ source: h.source, event: str(h.event), matcher: typeof h.matcher === "string" ? h.matcher : null, command: h.command }]
      : [],
  );
}

/** A hook question's builder-written parts, as text: the failed hook's
 * output tail, the hooks a worktree added or removed. */
function HookFacts({ body }: { body: Body }) {
  if (body.error_kind === "hook_failed") {
    const tail = str(body.output_tail);
    if (!tail) return null;
    return (
      <>
        <p className="small muted">The hook's output (from the repo's code; shown as text):</p>
        <pre className="input tail" aria-label="Hook output">
          {tail}
        </pre>
      </>
    );
  }
  if (body.error_kind !== "hook_config") return null;
  const groups: [string, ShownHook[]][] = [
    ["Hooks added", shownHooks(body.hooks)],
    ["Hooks removed", shownHooks(body.removed)],
  ];
  return (
    <>
      {groups.map(([name, hooks]) =>
        hooks.length === 0 ? null : (
          <div key={name}>
            <p className="small muted">{name} (written in the worktree; shown as text):</p>
            <ul className="small hooks" aria-label={name}>
              {hooks.map((h, i) => (
                <li key={i}>
                  <span>
                    {h.source} · {h.event} · {h.matcher ?? "any"}
                  </span>
                  <code className="plain">{h.command}</code>
                </li>
              ))}
            </ul>
          </div>
        ),
      )}
    </>
  );
}
// end M4R Task 13

// repolish Task 19: the chat variant through the one card frame (spec
// §13.3). The answers are the page card's own (same shapes, the same
// confirmations, the same 409 line); only what fits in one tap is a choice.
// A question with more than three choices shows the first two plus "More…",
// which opens the question page; one that needs typing (a routine answer, a
// multi-part decision) links there too. Answered, it is one line.

interface ChatChoice {
  label: string;
  answer: Answer;
  tone?: "primary" | "danger";
  confirm?: string;
}

/** Every answer the chat card could offer, and whether all of them fit in
 * one tap (an account pick, free text or a multi-part form do not). */
function chatChoices(question: Question): { choices: ChatChoice[]; complete: boolean } {
  const body = question.body;
  const workflow = !question.run_id && Boolean(question.workflow_id);
  const gate = workflow && question.kind === "approval" ? str(body.gate) : "";
  if (!workflow && (question.kind === "permission" || question.kind === "approval")) {
    return {
      choices: [
        { label: "Allow", tone: "primary", answer: { allow: true, message: "" } },
        { label: "Deny", tone: "danger", answer: { allow: false, message: DENIED } },
      ],
      complete: true,
    };
  }
  // compose questions fix: the options (ask) or Approve and Stop (plan) in one
  // tap; a free-text reply or a comment is typed on the question's page.
  const compose = composeOf(question);
  if (compose === "ask") {
    return {
      choices: stringList(body.options).map((choice) => ({ label: choice, answer: { action: "answer", choice } })),
      complete: false,
    };
  }
  if (compose === "plan") {
    return {
      choices: failureActions(body)
        .filter((a) => a !== "comment")
        .map((action) => ({
          label: composeLabel(action, body),
          tone: composeTone(action, failureActions(body)),
          answer: { action },
          confirm: COMPOSE_CONFIRM[action],
        })),
      complete: false,
    };
  }
  // compose limit questions fix: one tap per action (a budget too, before
  // the delivery's failure words below)
  if (isLimit(compose)) {
    const actions = failureActions(body);
    return {
      choices: actions.map((action) => ({
        label: composeLabel(action, body),
        tone: composeTone(action, actions),
        answer: { action },
        confirm: COMPOSE_CONFIRM[action],
      })),
      complete: true,
    };
  }
  // end compose questions fix
  if (question.kind === "failure" && !workflow) {
    const own = labelSet(body) !== undefined;
    const all = failureActions(body).filter((a) => a !== RETRY_OTHER || otherAccounts(body).length > 0);
    const tappable = all.filter((a) => a !== RETRY_OTHER);
    return {
      choices: tappable.map((action) => ({
        label: own ? labelFor(action, { body }) : actionLabel(action),
        tone: own && action === str(body.recommended) ? "primary" : undefined,
        answer: { action },
      })),
      complete: tappable.length === all.length,
    };
  }
  if (workflow && (question.kind === "failure" || gate === "agent_config" || gate === "stack_config")) {
    const stack = isStackQuestion(question) || gate === "stack_config";
    const confirm = stack ? STACK_CONFIRM : CONFIRM;
    const kind = stack ? "review_stack" : undefined;
    return {
      choices: failureActions(body).map((action) => ({
        label: actionLabel(action, kind, body),
        tone: action === "cancel" ? "danger" : recommendedClass(body, action) === "primary" ? "primary" : undefined,
        answer: { action },
        confirm: confirm[action],
      })),
      complete: true,
    };
  }
  if (question.kind === "decision") {
    const qs = decisionQuestions(body);
    const one = qs.length === 1 && !qs[0]!.multiSelect ? qs[0]! : null;
    if (!one || !one.options?.length) return { choices: [], complete: false };
    return {
      choices: one.options.map((o) => ({ label: o.label, answer: { answers: { [one.question]: o.label } } })),
      complete: true,
    };
  }
  return { choices: [], complete: gate === "plan" };
}

function ChatQuestionBody({ question, compact = false }: { question: Question; compact?: boolean }) {
  const body = question.body;
  const workflow = !question.run_id && Boolean(question.workflow_id);
  const gate = workflow && question.kind === "approval" ? str(body.gate) : "";
  const limit = isLimit(composeOf(question)); // compose limit questions fix
  const m4r = question.kind === "failure" && !limit ? failureLines(body, !workflow) : null;
  return (
    <>
      {!compact && question.task_id && question.task_title && <p className="muted small">{question.task_title}</p>}
      {!workflow && (question.kind === "permission" || question.kind === "approval") && <ToolRequest body={body} />}
      {question.kind === "failure" && m4r && <FailureFacts facts={m4r} />}
      {question.kind === "failure" && !m4r && !workflow && <Failure body={body} />}
      {question.kind === "failure" && workflow && !limit && str(body.summary_plain) && <p>{str(body.summary_plain)}</p>}
      {gate === "plan" && <PlanGate question={question} />}
      {(gate === "agent_config" || gate === "stack_config") && <AgentConfig body={body} />}
      {question.kind === "routine" && <Routine body={body} mockups={question.mockups} />}
      {/* compose questions fix */}
      {composeOf(question) === "ask" && <ComposeAsk body={body} />}
      {composeOf(question) === "plan" && <ComposePlan body={body} taskId={question.task_id} />} {/* plan view: taskId */}
      {limit && <ComposeLimit question={question} />}
      {/* end compose questions fix */}
      {question.kind === "decision" &&
        decisionQuestions(body).map((q, i) => <p key={i}>{q.question}</p>)}
      {/* mockups Task 6: a decision's mockups (the plan's and a routine
          question's are in their own parts above) */}
      {!compact && question.kind === "decision" && <Mockups mockups={question.mockups} />}
    </>
  );
}

/** A workflow's plan gate (an approval question whose gate is "plan"). */
function isPlanGate(q: Question): boolean {
  const body = (q.body ?? {}) as Record<string, unknown>;
  return !q.run_id && Boolean(q.workflow_id) && q.kind === "approval" && body.gate === "plan";
}

// Pair Task 26: the first line of what the question says, for the one-row form.
function firstLine(text: string): string {
  return (text.split("\n").map((l) => l.trim()).find(Boolean) ?? "").slice(0, 300);
}

function chatPreview(question: Question): string {
  const body = question.body;
  const workflow = !question.run_id && Boolean(question.workflow_id);
  if (question.kind === "routine") return firstLine(str(body.question) || str(body.text));
  if (composeOf(question) === "ask") return firstLine(str(body.question)); // compose questions fix
  // compose limit questions fix
  if (isLimit(composeOf(question))) {
    const fact = composeFacts(body)[0];
    return firstLine(composeSummary(question) || (fact ? `${fact[0]}: ${fact[1]}` : ""));
  }
  if (question.kind === "decision") return firstLine(decisionQuestions(body)[0]?.question ?? "");
  if (!workflow && (question.kind === "permission" || question.kind === "approval")) {
    return firstLine(describeTool(str(body.tool), body.input).heading);
  }
  if (question.kind === "failure") {
    const facts = failureLines(body, !workflow);
    if (facts) return firstLine(facts.lines.join("\n"));
    return firstLine(str(body.summary_plain) || str(body.detail));
  }
  return firstLine(str(body.summary_plain) || str(body.detail) || str(body.text));
}
// end Pair Task 26

// mockups Task 6: the one-row form says how many mockups the card has.
function withMockupHint(preview: string, mockups: Mockup[] | undefined): string {
  const n = shownCount(mockups);
  return n > 0 ? `${preview} 🖼 ${n}`.trim() : preview;
}
// end mockups Task 6

export function ChatQuestionCard({ question, compact = false }: { question: Question; compact?: boolean }) { // Pair Task 26: compact
  const answer = useAnswer(question.id);
  const [open, setOpen] = useState(false); // Pair Task 26
  const wrap = useRef<HTMLDivElement>(null); // Pair Task 26
  const planVersion = usePlanVersion(question); // Pair Task 26
  const pending = question.status === "pending";
  const busy = answer.isPending || answer.isSuccess;
  const title = workflowTitle(question) ?? runTitle(question) ?? TITLES[question.kind] ?? question.kind;
  const { choices, complete } = chatChoices(question);
  const page = `/questions/${question.id}`;
  const fits = complete && choices.length <= MAX_CHOICES;
  const shown = fits ? choices : choices.slice(0, MAX_CHOICES - 1);
  const more = fits ? [] : [{ label: shown.length ? "More…" : "Answer…", href: page }];
  const ask = useConfirm();
  const choose = (c: ChatChoice) => {
    if (!pending || busy) return;
    if (!c.confirm) return answer.mutate(c.answer);
    void ask
      .confirm({ title: "Please confirm", consequence: c.confirm, confirmLabel: c.label })
      .then((ok) => {
        if (ok) answer.mutate(c.answer);
      });
  };
  // Pair Task 26: the one row. Plan approval: Review, to the plan page. A
  // failure or other kind: Open, the task page. A question: Answer, which
  // opens the inline answer (focus lands on the panel, never on a choice, so
  // a stray Enter cannot answer); one that needs typing opens its page.
  const plan = isPlanGate(question) && Boolean(question.task_id);
  const failure = question.kind === "failure" && !isLimit(composeOf(question)); // compose limit questions fix: Answer
  const row: CompactRow | undefined = compact
    ? {
        kind: title,
        icon: plan ? "plan" : failure ? "failure" : question.kind === "permission" || question.kind === "approval" ? "grant" : "ask",
        headline: question.task_title || title,
        preview: withMockupHint(chatPreview(question), question.mockups), // mockups Task 6
        expanded: open,
        onToggle: () => setOpen((o) => !o),
        action: plan
          ? { label: "Review →", ariaLabel: `Review the plan${planVersion}`, href: `/tasks/${question.task_id}/plan` }
          : failure || isPlanGate(question)
            ? { label: "Open", href: question.task_id ? `/tasks/${question.task_id}` : question.run_id ? `/runs/${question.run_id}` : page }
            : fits
              ? {
                  label: "Answer",
                  onChoose: () => {
                    setOpen(true);
                    requestAnimationFrame(() => wrap.current?.querySelector<HTMLElement>(".action-card")?.focus());
                  },
                }
              : { label: "Answer", href: page },
      }
    : undefined;
  // end Pair Task 26
  return (
    <div className="question-wrap" data-question-id={question.id} ref={wrap}>
      {ask.dialog}
      <DecisionCard
        compact={row} // Pair Task 26
        busy={busy} // 075 Task 3
        kind={isPlanGate(question) ? "plan_gate" : "question"} // P2e Task 6
        avatar={{ role: null, status: pending ? "needs_you" : "done" }}
        title={title}
        body={<ChatQuestionBody question={question} compact={compact} />}
        choices={shown.map((c) => ({ label: c.label, tone: c.tone, onChoose: () => choose(c) }))}
        more={more}
        resolved={
          pending ? undefined : { text: resolvedText(question), at: question.answered_at ?? question.created_at }
        }
      />
      {answer.error && (
        <p role="alert" className="error">
          {answerErrorMessage(answer.error)}
        </p>
      )}
    </div>
  );
}
// end repolish Task 19
