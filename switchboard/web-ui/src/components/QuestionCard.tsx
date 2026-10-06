import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useId, useState } from "react";
import { Link } from "react-router";
import { ApiError, api, unwrap } from "../api/client";
import { keys, useTask } from "../api/queries";
import type { Question } from "../api/types";
import actionLabels from "../../../src/switchboard/channels/action_labels.json";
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
  return (
    str(body.title) ||
    str(body.tool) ||
    workflowTitle(question) || // M4 Task 19
    TITLES[question.kind] ||
    question.kind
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
  // M4 Task 19: a workflow question (no run) is answered with an action,
  // never {allow}, and never by the a/d shortcuts.
  const workflow = !question.run_id && Boolean(question.workflow_id);
  const gate = workflow && question.kind === "approval" ? str(body.gate) : "";
  const yesNo = !workflow && (question.kind === "permission" || question.kind === "approval");
  const title = workflowTitle(question) ?? TITLES[question.kind] ?? question.kind;
  // end M4 Task 19
  // M4b final fix 6: a stack review's question cancels a review.
  const stack = isStackQuestion(question);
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
      {/* M4 Task 19 */}
      {question.kind === "failure" && workflow && <CapDetails body={body} />}
      {gate === "plan" && <PlanGate question={question} />}
      {gate === "agent_config" && <AgentConfig body={body} />}
      {/* M4b Task 16: a stack review's agent-config gate (same body shape). */}
      {gate === "stack_config" && <AgentConfig body={body} />}
      {question.kind === "routine" && <Routine body={body} />}
      {/* end M4 Task 19 */}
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
      {pending && question.kind === "failure" && !workflow && (
        <FailureActions body={body} busy={busy} onSend={send} />
      )}
      {/* M4 Task 19: failure, cap and agent-config questions of a workflow. */}
      {pending && workflow && (question.kind === "failure" || gate === "agent_config") && (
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
        <DecisionForm body={body} disabled={busy} onSubmit={send} />
      )}
      {/* M4 Task 19: an escalated routine question is the operator's. */}
      {pending && question.kind === "routine" && body.escalated === true && (
        <RoutineAnswer busy={busy} onSend={send} />
      )}
      {pending && question.kind === "routine" && body.escalated !== true && (
        <p className="muted">The orchestrator answers routine questions.</p>
      )}
      {/* end M4 Task 19 */}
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
};

/** M4b final fix 6: a question of a stack review's workflow (its kind, or
 * the stack gate for a server that does not send the kind yet). */
function isStackQuestion(question: Question): boolean {
  return question.workflow_kind === "review_stack" || question.body.gate === "stack_config";
}

function workflowTitle(question: Question): string | undefined {
  if (question.run_id || !question.workflow_id) return undefined;
  const body = question.body;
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
export function actionLabel(action: string, kind?: string): string {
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
  const send = (action: string) => {
    const ask = confirm[action];
    if (ask && !window.confirm(ask)) return;
    const text = note.trim();
    onSend(NOTE_ACTIONS.includes(action) && text ? { action, note: text } : { action });
  };
  return (
    <>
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
            className={action === "cancel" ? "danger" : action === "publish_draft" || action === "publish_anyway" ? "warn" : undefined}
            disabled={busy}
            onClick={() => send(action)}
          >
            {actionLabel(action, kind)}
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

function PlanGate({ question }: { question: Question }) {
  const body = question.body;
  // M4 final product: the plan page shows the latest version (an operator
  // edit after the gate was asked adds one), so the link names that version;
  // the gate's own version until the task is read.
  const task = useTask(question.task_id ?? "");
  const d = task.data?.delivery;
  const latest = d?.plans.find((p) => p.id === d.latest_plan_id)?.version;
  const shown = typeof latest === "number" ? latest : body.version;
  const version = typeof shown === "number" ? ` (v${shown})` : "";
  return (
    <>
      {str(body.summary_plain) && <p>{str(body.summary_plain)}</p>}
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

function Routine({ body }: { body: Body }) {
  const options = stringList(body.options);
  return (
    <>
      <p>{str(body.question) || str(body.text)}</p>
      {str(body.context) && <p className="muted small">{str(body.context)}</p>}
      {options.length > 0 && <p className="small">Options: {options.join(" | ")}</p>}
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
