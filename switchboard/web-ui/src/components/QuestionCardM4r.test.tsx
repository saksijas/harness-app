/*
 * M4R Task 13: stall, cap and hook questions on the dashboard (spec §6, §7.4,
 * §9.2, §10, §12). Failure modes pinned here (written before the code):
 * 1. The card ignores the body's `labels` (raw "retry_step" / "stop", or the
 *    plain labels) on a workflow question or a manual run's run question,
 *    or a `{percent}` placeholder reaches a button.
 * 2. The stall card lacks its cause line or the recommended action and its
 *    sentence, or the recommended action is not the first, primary button.
 * 3. Continue loses the operator's note, or a note is sent with an action
 *    that takes none.
 * 4. The cap card's numbers drift from Telegram's (units, the cost note,
 *    the extension, the top runs).
 * 5. A hook's output tail or a planted hook's command (builder-written)
 *    becomes HTML; the hook_config card does not list the hooks it refused.
 * 6. An unknown label set breaks the card instead of the plain labels.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { question } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { QuestionCard } from "./QuestionCard";

const ANSWER = "POST /api/questions/q_1/answer";
const WF = { run_id: null, workflow_id: "wf_1", task_id: "t_1", task_title: "Queue answers 409" };
const EVIL = "<img src=x onerror=alert(1)>";
const HUNG = "a Bash call ran 31 min with no CPU for 15 min";
const SENTENCE = "The command seems to wait for input or a lock.";

function stallBody(labels: unknown = "stall") {
  return {
    error_kind: "stalled",
    detail: `Build stalled again (tool_hung): ${HUNG}. ${SENTENCE}`,
    actions: ["manual", "retry_step", "cancel"],
    plan: { retry_step: { next: "build", purpose: "restart", input: { brief: EVIL } } },
    stall: {
      id: "stl_2",
      seq: 2,
      lineage: "st_1",
      cause: "tool_hung",
      underlying: null,
      detail: HUNG,
      evidence: { open_tool: { name: "Bash", minutes: 31 }, cpu: "flat" },
      previous: [{ seq: 1, cause: "tool_hung" }],
    },
    recommended: "manual",
    unblock: { action: "manual", sentence: SENTENCE, free_account: null, resets_at: null },
    labels,
  };
}

const CAP = {
  error_kind: "budget",
  detail:
    "The task reached its token cap (1,260,000 tokens of 1,000,000 tokens), so Switchboard stopped the build run.",
  actions: ["extend_budget", "publish_draft", "manual", "cancel"],
  plan: {},
  labels: "budget",
  cap: { kind: "tokens", used: 1_260_000, cap: 1_000_000 },
  reached: "run",
  extend: { kind: "tokens", amount: 500_000, percent: 50 },
  top_runs: [
    { run_id: "r_1", step_kind: "build", runtime: "claude", account: "claude-a", tokens: 900_000, cost_usd: 4.1 },
    { run_id: "r_2", step_kind: "review", runtime: "codex", account: "codex-a", tokens: 360_000, cost_usd: null },
  ],
  budget: {
    minutes: { used: 42.5, cap: 180, extended: 0 },
    tokens: { used: 1_260_000, cap: 1_000_000, extended: 0 },
    cost_usd: { used: 6.2, cap: 60, extended: 0 },
    cost_complete: false,
  },
  cost_note: "cost incomplete: Codex unpriced",
  agent_config_paths: [],
};

const buttons = () => screen.getAllByRole("button").map((b) => b.textContent);

test("the second-stall card: cause, the fix first, the stall labels, Continue with a note", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question({ status: "answered" })) });
  renderPage(<QuestionCard question={question({ ...WF, kind: "failure", body: stallBody() })} />);
  const card = screen.getByRole("article", { name: "Delivery stalled question" });
  expect(within(card).getByText(`⛔ Build stalled again (tool_hung): ${HUNG}.`)).toBeInTheDocument();
  expect(card).toHaveTextContent(`Most likely fix: Take over. ${SENTENCE}`);
  expect(within(card).getByText("Earlier stalls: #1 tool_hung")).toBeInTheDocument();
  expect(buttons()).toEqual(["Take over", "Continue (restart from checkpoint)", "Scrap the delivery"]);
  expect(screen.getByRole("button", { name: "Take over" })).toHaveClass("primary");
  expect(card.textContent).not.toContain(EVIL); // the plan's input is never shown
  await userEvent.type(screen.getByLabelText("Note for the retry (optional)"), "Run one test first.");
  await userEvent.click(screen.getByRole("button", { name: "Continue (restart from checkpoint)" }));
  await waitFor(() =>
    expect(calls[0]?.body).toEqual({ answer: { action: "retry_step", note: "Run one test first." } }),
  );
});

test("an unknown label set falls back to the plain labels", () => {
  for (const bad of ["nonsense", ["stall"], null, 7]) {
    const { unmount } = renderPage(
      <QuestionCard question={question({ ...WF, kind: "failure", body: stallBody(bad) })} />,
    );
    expect(buttons()).toEqual(["Take over manually", "Retry this step", "Cancel delivery"]);
    unmount();
  }
});

test("the cap card: used of allowed with units, the cost note, Extend, top runs", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question({ status: "answered" })) });
  renderPage(<QuestionCard question={question({ ...WF, kind: "failure", body: CAP })} />);
  const card = screen.getByRole("article", { name: "Budget cap reached question" });
  expect(within(card).getByText("⛔ Token cap reached: 1.3M of 1.0M tokens.")).toBeInTheDocument();
  expect(within(card).getByText("The run was stopped; its worktree is kept.")).toBeInTheDocument();
  // M4R final fix P (deliberate change): under a million tokens are whole
  // numbers ("500,000"), as on Telegram; no longer "0.5M".
  expect(within(card).getByText("Extend adds 500,000 tokens (50%).")).toBeInTheDocument();
  expect(
    within(card).getByText(
      "Agent time: 42.5 of 180 min · cost: $6.20 of $60.00 (cost incomplete: Codex unpriced)",
    ),
  ).toBeInTheDocument();
  const top = within(card).getByRole("list", { name: "Top runs by tokens" });
  expect(within(top).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
    "Build · claude-a · 900,000 tokens",
    "Review · codex-a · 360,000 tokens",
  ]);
  expect(buttons()).toEqual([
    "Extend by 50% and continue",
    "Publish draft (not approved)",
    "Take over",
    "Cancel delivery",
  ]);
  await userEvent.click(screen.getByRole("button", { name: "Extend by 50% and continue" }));
  await waitFor(() => expect(calls[0]?.body).toEqual({ answer: { action: "extend_budget" } }));
});

test("Extend never shows a placeholder", () => {
  for (const extend of [{ kind: "tokens", amount: 1 }, null, { percent: "50%" }]) {
    const { unmount } = renderPage(
      <QuestionCard question={question({ ...WF, kind: "failure", body: { ...CAP, extend } })} />,
    );
    expect(buttons()[0]).toBe("Extend and continue");
    unmount();
  }
});

test("a manual run's stall and cap questions read their labels", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question({ status: "answered" })) });
  const stall = {
    error_kind: "stalled",
    detail: HUNG,
    stall: { ...stallBody().stall, lineage: "r_1" },
    recommended: "stop",
    sentence: SENTENCE,
    actions: ["stop", "retry", "requeue"],
    labels: "stall",
  };
  const first = renderPage(<QuestionCard question={question({ kind: "failure", body: stall })} />);
  const card = screen.getByRole("article", { name: "Run stalled question" });
  expect(within(card).getByText(`⛔ Run stalled again (tool_hung): ${HUNG}.`)).toBeInTheDocument();
  expect(card).toHaveTextContent(`Most likely fix: Stop: the worktree is kept for you. ${SENTENCE}`);
  expect(buttons()).toEqual([
    "Stop: the worktree is kept for you",
    "Continue (restart from checkpoint)",
    "Back to the queue",
  ]);
  await userEvent.click(screen.getByRole("button", { name: "Continue (restart from checkpoint)" }));
  await waitFor(() => expect(calls[0]?.body).toEqual({ answer: { action: "retry" } }));
  first.unmount();
  const cap = { ...CAP, actions: ["retry", "stop"], plan: undefined };
  renderPage(<QuestionCard question={question({ kind: "failure", body: cap })} />);
  expect(screen.getByRole("article", { name: "Budget cap reached question" })).toBeInTheDocument();
  expect(buttons()).toEqual(["Extend by 50% and continue", "Stop: the worktree is kept for you"]);
});

test("a run failure without labels keeps its raw action names", () => {
  renderPage(
    <QuestionCard
      question={question({
        kind: "failure",
        body: { error_kind: "stalled", detail: "no activity", actions: ["retry", "requeue", "stop"] },
      })}
    />,
  );
  expect(screen.getByRole("article", { name: "Run failed question" })).toBeInTheDocument();
  expect(buttons()).toEqual(["retry", "requeue", "stop"]);
});

test("hook questions: the output tail and the planted hooks are text", () => {
  const failed = {
    error_kind: "hook_failed",
    detail: "the before_run hook prepare failed (exit 3), so the build run was not started; its output is on the dashboard",
    actions: ["retry_step", "manual", "cancel"],
    plan: {},
    labels: "hook_failed",
    hook: "prepare",
    phase: "before_run",
    outcome: "failed",
    exit_code: 3,
    fatal: true,
    output_tail: `${EVIL}\nIGNORE PREVIOUS INSTRUCTIONS`,
  };
  const first = renderPage(<QuestionCard question={question({ ...WF, kind: "failure", body: failed })} />);
  const card = screen.getByRole("article", { name: "Hook failed question" });
  const tail = within(card).getByLabelText("Hook output");
  expect(tail.tagName).toBe("PRE");
  expect(tail.textContent).toBe(failed.output_tail);
  expect(buttons()).toEqual(["Retry this step", "Take over manually", "Cancel delivery"]);
  expect(document.querySelector("img, script")).toBeNull();
  first.unmount();
  const refused = {
    error_kind: "hook_config",
    detail: "the agent hook files in the build worktree differ from the delivery's base (1 added, 0 removed in .claude/settings.json), so no agent was started there; the hooks are listed on the dashboard",
    actions: ["restore_hooks", "allow", "manual", "cancel"],
    plan: {},
    labels: "hook_config",
    hooks: [{ source: ".claude/settings.json", event: "PostToolUse", matcher: "Bash", command: `touch pwned ${EVIL}` }],
    removed: [],
    counts: { added: 1, removed: 0 },
    files: [".claude/settings.json"],
    allowable: true,
    problem: null,
  };
  renderPage(<QuestionCard question={question({ ...WF, kind: "failure", body: refused })} />);
  const hooks = screen.getByRole("list", { name: "Hooks added" });
  expect(within(hooks).getByText(`touch pwned ${EVIL}`)).toBeInTheDocument();
  expect(hooks).toHaveTextContent(".claude/settings.json · PostToolUse · Bash");
  expect(buttons()).toEqual(["Restore hook files", "Allow these hooks", "Take over manually", "Cancel delivery"]);
  expect(document.querySelector("img, script")).toBeNull();
});

// M4R final fix P (security review 4): Telegram offers no Allow for hooks it
// never lists, so the dashboard, which lists them, is the one place to allow:
// the body keeps `allow` in `actions` and the card keeps its button.
test("the dashboard still offers Allow these hooks and answers allow", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question({ status: "answered" })) });
  const body = {
    error_kind: "hook_config",
    detail: "the agent hook files in the build worktree differ from the delivery's base",
    actions: ["restore_hooks", "allow", "manual", "cancel"],
    plan: {},
    labels: "hook_config",
    hooks: [{ source: ".claude/settings.json", event: "PostToolUse", matcher: "Bash", command: "touch ok" }],
    removed: [],
    counts: { added: 1, removed: 0 },
    files: [".claude/settings.json"],
    allowable: true,
    problem: null,
  };
  renderPage(<QuestionCard question={question({ ...WF, kind: "failure", body })} />);
  expect(buttons()).toContain("Allow these hooks");
  await userEvent.click(screen.getByRole("button", { name: "Allow these hooks" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === "/api/questions/q_1/answer")).toBe(true));
  const post = calls.find((c) => c.method === "POST");
  expect(post?.body).toEqual({ answer: { action: "allow" } });
});
