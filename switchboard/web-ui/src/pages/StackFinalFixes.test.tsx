/*
 * M4b final fix round (dashboard), failure modes written first:
 * 6. A stack review's question offers "Cancel delivery" or confirms "Cancel
 *    this delivery?"; its failure is titled "Delivery failed"; a delivery's
 *    labels change.
 * 7. A start or rerun refused for wrong_order / not_open is a dead end: no
 *    way to the request form with the suggested PRs, in that order.
 * 8. A stack task's page shows no step timeline and no live run activity;
 *    the review page has no way to the running review's activity.
 * 10. Check now can be pressed while the review runs; a 429/409 refusal is
 *    lost; it checks the latest snapshot while an older one is shown; the
 *    stale banner's Rerun leaves the page on the old snapshot.
 * 11. A merged PR (state change only) reads as "changed".
 * 12. A workflow event leaves the stack views stale.
 * 13. A picked persona that becomes unavailable is silently replaced by the
 *    default; a cooling persona cannot be picked; nothing says GitHub is
 *    being read; the repository picker lists repos of other slugs.
 * 14. A cancelled review reads "Cancelled." instead of naming the last PR
 *    reviewed.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import actionLabels from "../../../src/switchboard/channels/action_labels.json";
import { keys, stackKeys } from "../api/queries";
import type { StackReview } from "../api/types";
import { QuestionCard, questionLabel } from "../components/QuestionCard";
import { StackRequestForm } from "../components/StackRequestForm";
import { changedPrs, freshnessLabel } from "../lib/stack";
import { keysFor } from "../live/LiveEvents";
import { event, persona, question, task } from "../test/fixtures";
import { sha, stackCombined, stackPr, stackReview, stackSnapshot, stackSummary } from "../test/stackFixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { NewTask } from "./NewTask";
import { StackReviewPage } from "./StackReviewPage";
import { TaskDetail } from "./TaskDetail";

afterEach(() => {
  vi.restoreAllMocks();
});

const U = (n: number) => `https://github.com/octo/app/pull/${n}`;

function serve(review: StackReview | (() => StackReview), extra: Parameters<typeof mockApi>[0] = {}) {
  return mockApi({
    "GET /api/stack-reviews/sr_1": () => json(typeof review === "function" ? review() : review),
    ...extra,
  });
}
const openReview = (path = "/stack-reviews/sr_1") =>
  renderPage(<StackReviewPage />, { path, route: "/stack-reviews/:reviewId" });

// --- 6 ------------------------------------------------------------------------

test("6: a stack failure reads Stack review failed and Cancel review; deliveries keep theirs", async () => {
  expect(actionLabels.cancel).toBe("Cancel delivery");
  expect((actionLabels as Record<string, string>)["review_stack.cancel"]).toBe("Cancel review");
  const failure = question({
    id: "q_f",
    run_id: null,
    workflow_id: "wf_stack",
    task_id: "t_stack",
    workflow_kind: "review_stack",
    kind: "failure",
    body: { error_kind: "invalid_output", detail: "x", actions: ["retry_step", "cancel"] },
  });
  expect(questionLabel(failure)).toBe("Stack review failed");
  const calls = mockApi({ "POST /api/questions/q_f/answer": () => json({ ...failure, status: "answered" }) });
  renderPage(<QuestionCard question={failure} />);
  const card = screen.getByRole("article", { name: "Stack review failed question" });
  expect(within(card).queryByRole("button", { name: "Cancel delivery" })).toBeNull();
  await userEvent.click(within(card).getByRole("button", { name: "Cancel review" }));
  const dialog = await screen.findByRole("alertdialog");
  expect(dialog).toHaveTextContent("Cancel this stack review? Nothing more is reviewed.");
  await userEvent.click(within(dialog).getByRole("button", { name: "Cancel review" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));

  const delivery = question({
    id: "q_d",
    run_id: null,
    workflow_id: "wf_d",
    workflow_kind: "deliver",
    kind: "failure",
    body: { error_kind: "build_failed", detail: "x", actions: ["retry_step", "cancel"] },
  });
  expect(questionLabel(delivery)).toBe("Delivery failed");
  renderPage(<QuestionCard question={delivery} />);
  const dcard = screen.getByRole("article", { name: "Delivery failed question" });
  expect(within(dcard).getByRole("button", { name: "Cancel delivery" })).toBeInTheDocument();
});

test("6: the stack gate on the dashboard reads Cancel review", () => {
  mockApi({});
  const gate = question({
    run_id: null,
    workflow_id: "wf_stack",
    workflow_kind: "review_stack",
    kind: "approval",
    body: { gate: "stack_config", paths: [], actions: ["allow", "cancel"] },
  });
  renderPage(<QuestionCard question={gate} />);
  expect(screen.getByRole("button", { name: "Allow these changes" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Cancel review" })).toBeInTheDocument();
});

// --- 7 ------------------------------------------------------------------------

test("7: a refused start offers the request form prefilled in the suggested order", async () => {
  serve(stackReview({ snapshot: null, history: [], draft_task_id: "t_stack" }), {
    "POST /api/stack-reviews/sr_1/start": () =>
      json(
        {
          detail: {
            kind: "not_open",
            reason: "PR #12 is closed; remove it from the list",
            fix: "create a new stack review with #11, #13",
            suggested_order: [11, 13],
          },
        },
        422,
      ),
  });
  openReview();
  await userEvent.click(await screen.findByRole("button", { name: "Start" }));
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("Fix: create a new stack review with #11, #13");
  const link = within(alert).getByRole("link", { name: "New stack review with #11, #13" });
  const href = new URL(link.getAttribute("href") ?? "", "http://x");
  expect(href.pathname).toBe("/tasks/new");
  expect(href.searchParams.get("mode")).toBe("review_stack");
  expect(href.searchParams.get("prs")).toBe([U(11), U(13)].join("\n"));
});

test("7: New task opened with mode and prs shows the stack form prefilled", async () => {
  mockApi({
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main", roles: {}, allow_mcp: false }]),
    "GET /api/personas": () => json([persona({ id: "p_stack", name: "Stack Reviewer", role: "review_stack" })]),
  });
  const q = new URLSearchParams({ mode: "review_stack", prs: [U(11), U(13)].join("\n") });
  renderPage(<NewTask />, { path: `/tasks/new?${q.toString()}`, route: "/tasks/new" });
  const box = await screen.findByLabelText("Pull request links, bottom of the stack first");
  expect(box).toHaveValue([U(11), U(13)].join("\n"));
  expect(screen.getByRole("radio", { name: "Review a stack" })).toBeChecked(); // P2e Task 5
  expect(screen.getByLabelText("Order")).toHaveTextContent("#11 → #13");
});

// --- 8 ------------------------------------------------------------------------

test("8: a stack task shows its step timeline and the running run's activity", async () => {
  mockApi({
    "GET /api/tasks/t_stack": () =>
      json({
        ...task({
          id: "t_stack",
          status: "running",
          mode: "review_stack",
          title: "Stack review: octo/app #11, #12",
          // P2e Task 4: the stack's stages come from the server's stage (Task 3)
          stage: {
            kind: "stack",
            current: "pr:12",
            states: { "pr:11": "done", "pr:12": "current", stack: "waiting" },
            round: null,
            round_cap: null,
            reason: "reviewing",
          },
        }),
        runs: [],
        events: [],
        delivery: null,
        stack_review_id: "sr_1",
      }),
    "GET /api/stack-reviews/sr_1": () =>
      json(
        stackReview({
          snapshot: stackSnapshot({
            workflow_status: "active",
            run_id: "r_9",
            prs: [stackPr(11), stackPr(12, { step_state: "running", verdict: null })],
            combined: stackCombined({ step_state: null, verdict: null }),
          }),
        }),
      ),
    "GET /api/runs/r_9/activity": () =>
      json({
        events: [
          event({
            id: 5,
            subject_id: "r_9",
            data: { text: "Reading core/lock.py" },
            step: { kind: "narration", icon: "say", text: "Reading core/lock.py", group: null, resets_at: null },
          }),
        ],
        next_before: null,
      }),
  });
  renderPage(<TaskDetail />, { path: "/tasks/t_stack", route: "/tasks/:taskId" });
  const steps = await screen.findByRole("list", { name: "Stages" });
  expect(within(steps).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
    "PR #11: done",
    "PR #12: in progress",
    "Whole stack: not started",
  ]);
  const cards = [...document.querySelectorAll(".stage-card")].map((c) => c.querySelector("button")?.textContent);
  expect(cards).toEqual(["PR #11reviewed", "PR #12reviewing", "Whole stackwaiting"]);
  expect(await screen.findByRole("link", { name: "Open run ›" })).toHaveAttribute("href", "/runs/r_9");
  expect(await screen.findByText("Reading core/lock.py")).toBeInTheDocument();
});

test("8: the review page links the running review's activity", async () => {
  serve(stackReview({ snapshot: stackSnapshot({ workflow_status: "active", run_id: "r_9" }) }));
  openReview();
  expect(await screen.findByRole("link", { name: "Open the running review's activity" })).toHaveAttribute(
    "href",
    "/runs/r_9",
  );
});

// --- 10 -----------------------------------------------------------------------

test("10: Check now is disabled while the review runs", async () => {
  serve(stackReview({ snapshot: stackSnapshot({ workflow_status: "active" }) }));
  openReview();
  expect(await screen.findByRole("button", { name: "Check now" })).toBeDisabled();
});

test("10: a 429 says when to try again; the shown snapshot is the one checked", async () => {
  const history = [
    stackSummary({ id: "ss_000000000002", seq: 2 }),
    stackSummary({ id: "ss_000000000001", seq: 1 }),
  ];
  const calls = serve(
    stackReview({ snapshot: stackSnapshot({ id: "ss_000000000001", superseded_by: "ss_000000000002" }), history }),
    {
      "POST /api/stack-reviews/sr_1/check": () =>
        json(
          {
            detail: {
              kind: "too_soon",
              reason: "GitHub was checked moments ago",
              fix: "try again in 7 s",
              suggested_order: null,
            },
          },
          429,
        ),
    },
  );
  openReview("/stack-reviews/sr_1?snapshot=ss_000000000001");
  await userEvent.click(await screen.findByRole("button", { name: "Check now" }));
  const note = await screen.findByRole("status", { name: "Check now" });
  expect(note).toHaveTextContent("GitHub was checked moments ago");
  expect(note).toHaveTextContent("Fix: try again in 7 s");
  expect(calls.find((c) => c.method === "POST")?.path).toBe(
    "/api/stack-reviews/sr_1/check?snapshot=ss_000000000001",
  );
});

test("10: the stale banner's Rerun opens the new snapshot", async () => {
  let rerun = false;
  const old = stackReview({
    snapshot: stackSnapshot({
      freshness: "stale",
      changes: [{ pr: 12, field: "head", was: sha("b"), now: sha("e") }],
    }),
  });
  mockApi({
    // The old snapshot stays what it was; the latest is the rerun's.
    "GET /api/stack-reviews/sr_1": (_b, url) =>
      json(
        url.searchParams.get("snapshot") === "ss_000000000001" || !rerun
          ? old
          : stackReview({ snapshot: stackSnapshot({ id: "ss_000000000002", seq: 2, workflow_status: "active" }) }),
      ),
    "POST /api/stack-reviews/sr_1/rerun": () => {
        rerun = true;
        return json(stackReview({ snapshot: stackSnapshot({ id: "ss_000000000002", seq: 2 }) }));
      },
  });
  openReview("/stack-reviews/sr_1?snapshot=ss_000000000001");
  const banner = await screen.findByRole("status", { name: "Stale review" });
  await userEvent.click(within(banner).getByRole("button", { name: "Rerun" }));
  await userEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Review again" }));
  await waitFor(() => expect(screen.getByText(/Snapshot 2/)).toBeInTheDocument());
  expect(screen.queryByRole("status", { name: "Stale review" })).toBeNull();
  expect(screen.queryByText(/an older snapshot/i)).toBeNull();
});

// --- 11 -----------------------------------------------------------------------

test("11: only head and base changes count as changed", () => {
  const s = stackSnapshot({
    freshness: "stale",
    changes: [
      { pr: 11, field: "state", was: "OPEN", now: "MERGED" },
      { pr: 12, field: "base", was: "stack-a", now: "main" },
    ],
  });
  expect(changedPrs(s)).toEqual([12]);
  expect(freshnessLabel(s)).toBe("stale: #12 changed");
});

// --- 12 -----------------------------------------------------------------------

test("12: a workflow event also refreshes the stack views", () => {
  const stale = keysFor(event({ subject_type: "workflow", subject_id: "wf_1", kind: "workflow.step", data: {} }));
  expect(stale).toContainEqual(stackKeys.all);
  expect(stale).toContainEqual(keys.workflow("wf_1"));
});

// --- 13 -----------------------------------------------------------------------

const REPOS = [
  { alias: "app", default_branch: "main", roles: {}, allow_mcp: false, github: "octo/app" },
  { alias: "app-fork", default_branch: "main", roles: {}, allow_mcp: false, github: "octo/app" },
  { alias: "other", default_branch: "main", roles: {}, allow_mcp: false, github: "octo/other" },
];

test("13: a picked persona that becomes unavailable is shown and blocks Review", async () => {
  let available = true;
  const calls = mockApi({
    "GET /api/personas": () =>
      json([
        persona({ id: "p_stack", name: "Stack Reviewer", role: "review_stack" }),
        persona({ id: "p_codex", name: "Codex Stack", role: "review_stack", runtime: "codex", available,
          unavailable_reason: available ? null : "no account configured for runtime 'codex'" }),
      ]),
    "GET /api/repos": () => json(REPOS),
    "POST /api/stack-reviews": () => json(stackReview(), 201),
  });
  const { client } = renderPage(<StackRequestForm />, { path: "/tasks/new", route: "/tasks/new" });
  await screen.findAllByRole("option", { name: "Codex Stack (codex)" });
  await userEvent.selectOptions(screen.getByLabelText("Per-PR reviewer"), "p_codex");
  await userEvent.type(screen.getByLabelText("Pull request links, bottom of the stack first"), U(11));
  available = false;
  await client.invalidateQueries();
  expect(await screen.findByText(/Codex Stack is no longer available/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Review" })).toBeDisabled();
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
});

test("13: a persona with warnings (cooling accounts) can be picked", async () => {
  mockApi({
    "GET /api/personas": () =>
      json([persona({ id: "p_cool", name: "Cool Stack", role: "review_stack", warnings: ["claude-a is cooling down"] })]),
    "GET /api/repos": () => json(REPOS),
  });
  renderPage(<StackRequestForm />, { path: "/tasks/new", route: "/tasks/new" });
  const [opt] = await screen.findAllByRole("option", { name: "Cool Stack (claude)" });
  expect(opt).not.toBeDisabled();
});

test("13: reading the stack is shown, and the repo picker lists only this slug's repos", async () => {
  let n = 0;
  let release: () => void = () => {};
  mockApi({
    "GET /api/personas": () => json([]),
    "GET /api/repos": () => json(REPOS),
    "POST /api/stack-reviews": async () => {
      n += 1;
      if (n === 1) {
        return json(
          { detail: { kind: "ambiguous_repo", reason: "two repos track octo/app", fix: "pick one", suggested_order: null } },
          422,
        );
      }
      await new Promise<void>((r) => {
        release = r;
      });
      return json(stackReview({ id: "sr_2" }), 201);
    },
  });
  renderPage(<StackRequestForm />, { path: "/tasks/new", route: "/tasks/new" });
  await userEvent.type(screen.getByLabelText("Pull request links, bottom of the stack first"), U(11));
  await userEvent.click(screen.getByRole("button", { name: "Review" }));
  await screen.findByRole("option", { name: "app-fork" });
  expect(screen.queryByRole("option", { name: "other" })).toBeNull();
  await userEvent.selectOptions(screen.getByLabelText("Repository"), "app-fork");
  await userEvent.click(screen.getByRole("button", { name: "Review" }));
  expect(await screen.findByText("Reading the stack from GitHub…")).toBeInTheDocument();
  release();
  await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/stack-reviews/sr_2"));
});

// --- 14 -----------------------------------------------------------------------

test("14: a cancelled review names the last PR reviewed", async () => {
  serve(
    stackReview({
      snapshot: stackSnapshot({
        workflow_status: "cancelled",
        prs: [stackPr(11), stackPr(12), stackPr(13, { step_state: "cancelled", verdict: null })],
        combined: stackCombined({ step_state: null, verdict: null }),
      }),
    }),
  );
  openReview();
  expect(await screen.findByText("Cancelled after PR #12.")).toBeInTheDocument();
});

test("14: a review cancelled before any PR was reviewed says so", async () => {
  serve(
    stackReview({
      snapshot: stackSnapshot({
        workflow_status: "cancelled",
        prs: [stackPr(11, { step_state: "cancelled", verdict: null }), stackPr(12, { step_state: null, verdict: null })],
        combined: stackCombined({ step_state: null, verdict: null }),
      }),
    }),
  );
  openReview();
  expect(await screen.findByText("Cancelled before any PR was reviewed.")).toBeInTheDocument();
});
