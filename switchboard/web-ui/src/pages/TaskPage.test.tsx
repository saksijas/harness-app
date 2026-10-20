// P2e Task 4: the task page in every state of the plan's Review Focus 2, from
// the backend's own worlds (tests/e2e/artifacts/p2e_stage.e2e.json, Task 3).
// Ways the page can fail, written first:
// 1. a state shows the wrong pill, sentence or stepper, or more than one primary action;
// 2. an open_pr action with a bad URL becomes a link (the receipt URL is raw);
// 3. the current stage's card is folded, or a non-current card is open;
// 4. on a phone the engineer data (ids, Done, Cancel) is on the first screen, or the
//    Details button opens nothing; on a desktop Details is not a column;
// 5. the plan gate has no buttons, or on a phone they are in the card instead of the
//    sticky bar; Approve does not name the version;
// 6. the task body (issue or Linear text) is rendered as HTML or Markdown;
// 7. the PR card reads a CLI line instead of a PrRow; the Build card hides the notes to fix;
//    the Check card hides the failed command.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, test } from "vitest";
import type { Stage, TaskDetail as Detail } from "../api/types";
import { candidate, delivery, output, receipt, run, task, verdict } from "../test/fixtures";
import { json, mockApi, mockMatchMedia, renderPage } from "../test/utils";
import { TaskDetail } from "./TaskDetail";

type World = { status: string; mode: string; stage: Stage; next_action: Detail["next_action"] };
const worlds = JSON.parse(
  readFileSync(resolve(process.cwd(), "../tests/e2e/artifacts/p2e_stage.e2e.json"), "utf8"),
) as { worlds: Record<string, World[]> };
const world = (name: string): World => worlds.worlds[name]![0]!;

const DELIVERY_STATUS: Record<string, string> = {
  draft: "draft", cancelled: "cancelled", merged: "delivered", pr_failing_checks: "delivered",
};

function detailOf(name: string, extra: Partial<Detail> = {}): Detail {
  const w = world(name);
  const base = task({ id: "t_1", title: "Invoice export", status: w.status, mode: w.mode, stage: w.stage, next_action: w.next_action });
  const d = w.stage.kind === "delivery" ? delivery({ status: DELIVERY_STATUS[name] ?? "active" }) : null;
  return {
    ...base,
    runs: [run({ id: "r1", status: "running" })],
    events: [],
    delivery: d,
    ...(w.stage.kind === "stack" ? { stack_review_id: "sr_1" } : {}),
    ...extra,
  } as Detail;
}

function serve(detail: Detail, more: Record<string, () => Response> = {}) {
  return mockApi({
    "GET /api/tasks/t_1": () => json(detail),
    "GET /api/workflows/wf_1/candidates": () => json([]),
    "GET /api/runs/r1/activity": () => json({ events: [], next_before: null }),
    "GET /api/tasks/t_1/health": () => json({ detail: "no" }, 404),
    "GET /api/stack-reviews/sr_1": () => json({ detail: "no" }, 404),
    ...more,
  });
}

const open = () => renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });

// world -> [pill word, sentence, the one action's name (null: none)]
const STATES: Record<string, [string, string, string | null]> = {
  draft: ["Draft", "Not started yet.", "Start delivery"],
  plan_gate: ["Needs you", "Waiting for you to approve the plan.", "Review plan"],
  build_round_2: ["Working", "Builder is fixing review notes (round 2 of 3).", "Open run"],
  checks_failed: ["Working", "Builder is fixing failed checks (round 1 of 3).", "Open run"],
  review_changes: ["Working", "Builder is fixing review notes (round 1 of 3).", "Open run"],
  pr_failing_checks: ["Failed", "PR #1 is open, but its checks are failing.", "Open on GitHub"],
  merged: ["Done", "PR #1 was merged.", "Open on GitHub"],
  cancelled: ["Cancelled", "This task was cancelled.", null],
  stuck: ["Stuck", "Builder stopped making progress. Retry it or take over.", "Retry"],
  capacity_blocked: ["Waiting", "Waiting for a free account to plan.", "See accounts"], // P2e Task 5 (R6)
};

describe("every state of Review Focus 2", () => {
  beforeEach(() => mockMatchMedia(true));
  for (const [name, [word, sentence, action]] of Object.entries(STATES)) {
    test(name, async () => {
      serve(detailOf(name));
      open();
      const header = (await screen.findByRole("heading", { level: 1, name: "Invoice export" })).closest("header")!;
      expect(screen.getAllByRole("heading", { level: 1 })).toHaveLength(1);
      expect(within(header).getByTestId("task-status")).toHaveTextContent(word);
      expect(within(header).getByText(sentence)).toBeInTheDocument();
      const actions = header.querySelectorAll(".page-action a, .page-action button");
      expect(actions).toHaveLength(action ? 1 : 0);
      if (action) expect(actions[0]).toHaveTextContent(action);
      // the stepper marks the server's current stage (none for a closed one)
      const stage = world(name).stage;
      const stepper = screen.getByRole("list", { name: "Stages" });
      const current = stepper.querySelector("[aria-current=step]");
      expect(current?.getAttribute("data-stage") ?? null).toBe(stage.states[stage.current ?? ""] === "current" ? stage.current : null);
      // the current stage's card is the one open card
      const opened = [...document.querySelectorAll(".stage-card[data-open=true]")].map((c) => c.getAttribute("data-stage"));
      expect(opened).toEqual(stage.states[stage.current ?? ""] === "skipped" ? [] : [stage.current]);
    });
  }

  test("an open_pr URL that is not https is no link", async () => {
    const d = detailOf("merged");
    serve({ ...d, next_action: { ...d.next_action, href: "javascript:alert(1)" } });
    open();
    await screen.findByText("The pull request was merged."); // the number comes from a PR URL
    expect(screen.queryByRole("link", { name: "Open on GitHub" })).toBeNull();
  });
});

describe("Details: a column on a desktop, a sheet on a phone", () => {
  test("desktop", async () => {
    mockMatchMedia(true);
    serve(detailOf("build_round_2"));
    open();
    const details = await screen.findByRole("region", { name: "Details" });
    expect(within(details).getByText("t_1")).toBeInTheDocument();
    expect(within(details).getByRole("button", { name: "Done" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Details" })).toBeNull();
  });

  test("phone: first screen is progress; the Details button opens the sheet", async () => {
    mockMatchMedia(false);
    serve(detailOf("build_round_2"));
    open();
    await screen.findByText("Builder is fixing review notes (round 2 of 3).");
    expect(screen.queryByRole("button", { name: "Done" })).toBeNull();
    expect(screen.queryByText("t_1")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Details" }));
    const sheet = await screen.findByRole("dialog", { name: "Details" });
    expect(within(sheet).getByText("t_1")).toBeInTheDocument();
    expect(within(sheet).getByRole("button", { name: "Done" })).toBeInTheDocument();
    expect(within(sheet).getByRole("button", { name: "Cancel task" })).toBeInTheDocument();
  });
});

describe("the plan gate", () => {
  const gated = () =>
    detailOf("plan_gate", {
      delivery: delivery({
        status: "waiting_operator",
        question_id: "q_gate",
        latest_plan_id: "so_1",
        plans: [{ id: "so_1", step_id: "st_1", version: 2, author: "agent", sha256: "0".repeat(64), summary_plain: "Add a CSV export", created_at: "2026-10-01T12:00:00+00:00", mockups: [] }],
        questions: [
          {
            id: "q_gate", run_id: null, kind: "approval", status: "pending", answer: null, answered_by: null,
            answered_via: null, answered_at: null, created_at: "2026-10-01T12:00:00+00:00",
            body: { gate: "plan", plan_output_id: "so_1", version: 2 },
          } as never,
        ],
      }),
    });

  test("desktop: the summary list and the gate's buttons in the Plan card; Approve names the version", async () => {
    mockMatchMedia(true);
    const calls = serve(gated(), {
      "GET /api/workflows/wf_1/outputs/so_1": () => json(output({ id: "so_1", body: { summary_plain: "Add a CSV export", acceptance_criteria: ["a CSV per invoice", "a button"] } })),
      "POST /api/questions/q_gate/answer": () => json({ status: "answered" }),
    });
    open();
    const plan = await screen.findByTestId("stage-plan");
    expect(await within(plan).findByText("a CSV per invoice")).toBeInTheDocument();
    expect(within(plan).getByRole("link", { name: "Read full plan ›" })).toHaveAttribute("href", "/tasks/t_1/plan");
    expect(within(plan).getByRole("link", { name: "Request changes" })).toHaveAttribute("href", "/tasks/t_1/plan?changes=1");
    expect(screen.queryByTestId("sticky-bar")).toBeNull(); // the card's own group is the decision here
    await userEvent.click(within(plan).getByRole("button", { name: "Approve plan" }));
    await waitFor(() =>
      expect(calls.find((c) => c.method === "POST" && c.path.endsWith("/answer"))?.body).toEqual({ answer: { action: "approve", plan_output_id: "so_1" } }), // Pair Task 16: not the ack
    );
  });

  test("phone: the gate's buttons are the sticky bar, not the card", async () => {
    mockMatchMedia(false);
    serve(gated(), { "GET /api/workflows/wf_1/outputs/so_1": () => json(output({ id: "so_1" })) });
    open();
    const bar = await screen.findByRole("group", { name: "Plan decision" });
    expect(within(bar).getByRole("button", { name: "Approve plan" })).toBeInTheDocument();
    expect(within(screen.getByTestId("stage-plan")).queryByRole("button", { name: "Approve plan" })).toBeNull();
  });

  // P2e final fix: Approve on the bar removed the bar and dropped focus on <body>.
  test("phone: after Approve the bar leaves and focus lands on the page heading", async () => {
    mockMatchMedia(false);
    let answered = false;
    mockApi({
      "GET /api/tasks/t_1": () => json(answered ? detailOf("build_round_2") : gated()),
      "GET /api/workflows/wf_1/candidates": () => json([]),
      "GET /api/workflows/wf_1/outputs/so_1": () => json(output({ id: "so_1" })),
      "POST /api/questions/q_gate/answer": () => {
        answered = true;
        return json({ status: "answered" });
      },
    });
    open();
    const bar = await screen.findByRole("group", { name: "Plan decision" });
    await userEvent.click(within(bar).getByRole("button", { name: "Approve plan" }));
    await waitFor(() => expect(screen.queryByTestId("sticky-bar")).toBeNull());
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("heading", { level: 1 })));
  });
});

test("the brief is plain text: no HTML, no Markdown", async () => {
  mockMatchMedia(true);
  const body = "**Bold** <img src=x onerror=alert(1)> [link](javascript:alert(1))";
  serve({ ...detailOf("draft"), body });
  const { container } = open();
  await userEvent.click(await screen.findByRole("button", { name: /^Brief/ }));
  expect(screen.getByText(body)).toBeInTheDocument();
  expect(container.querySelector("img, strong, .brief-text a")).toBeNull();
});

test("Build shows the round and the review notes to fix; Check its failed command; PR a PrRow", async () => {
  mockMatchMedia(true);
  const failedRun = receipt({ seq: 2, name: "tests", status: "failed", exit_code: 1, output_tail: "AssertionError: 500" });
  const cands = [
    candidate({
      id: "cd_1",
      seq: 1,
      validations: [{ id: "va_1", attempt: 1, status: "failed", evidence_digest: null, receipts: [receipt(), failedRun] }],
      verdicts: [verdict({ verdict: "corrections_required", summary_plain: "One problem left.", packets: [{ id: "P1", summary_plain: "The CSV drops its header row.", file: "csv.py", line_start: 3, line_end: 4 }] })],
    }),
  ];
  const d = detailOf("build_round_2");
  serve(
    {
      ...d,
      delivery: { ...d.delivery!, steps: [{ id: "st_b", seq: 5, kind: "build", purpose: "correction", state: "running", run_id: "r1", candidate_id: null, output_id: null, error: null, created_at: "2026-10-01T12:00:00+00:00", started_at: "2026-10-01T12:00:00+00:00", finished_at: null }] },
    },
    { "GET /api/workflows/wf_1/candidates": () => json(cands) },
  );
  open();
  const build = await screen.findByTestId("stage-build");
  expect(within(build).getByRole("heading")).toHaveTextContent("Build · round 2 of 3");
  expect(await within(build).findByText("The CSV drops its header row.")).toBeInTheDocument();
  expect(within(build).getByRole("link", { name: "Open run ›" })).toHaveAttribute("href", "/runs/r1");
  await userEvent.click(within(screen.getByTestId("stage-check")).getByRole("button"));
  expect(screen.getByText("AssertionError: 500")).toBeInTheDocument();
  await userEvent.click(within(screen.getByTestId("stage-review")).getByRole("button"));
  expect(within(screen.getByTestId("stage-review")).getByText("csv.py:3-4")).toBeInTheDocument();
});

test("the PR card is a PrRow with the watch's counts", async () => {
  mockMatchMedia(true);
  const d = detailOf("pr_failing_checks");
  serve({
    ...d,
    delivery: { ...d.delivery!, pr: { number: 1, url: "https://github.com/octo/app/pull/1", draft: false, not_approved: false, adopted: false, head_sha: "a".repeat(40) } },
    pr_watch: { id: "pw_1", state: "watching", checks: "failed", checks_passed: 2, checks_failing: 1, checks_total: 3, open_comments: 1, judge_error: null, slug: "octo/app", number: 1, url: "https://github.com/octo/app/pull/1", stop_reason: null, pr_state: "OPEN" },
  });
  open();
  const pr = await screen.findByTestId("stage-pr");
  const row = within(pr).getByTestId("pr-row");
  for (const part of ["Open", "#1", "Invoice export", "1 failing", "1 open comment"]) {
    expect(within(row).getByText(part)).toBeInTheDocument();
  }
  expect(within(pr).getByRole("button", { name: /^PR/ })).toHaveTextContent("Open · 1 failing");
});
