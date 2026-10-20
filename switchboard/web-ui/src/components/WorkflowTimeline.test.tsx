/*
 * Failure modes for the delivery timeline (M4 Task 19, written first):
 * 1. Phases out of order, or a correction build not saying which cycle it is.
 * 2. "cycle n of cap" missing or wrong.
 * 3. A failed validation hides which command failed, or its output tail is
 *    rendered as HTML.
 * 4. A review packet's plain summary is buried under technical detail, or
 *    its `file:line` is lost; the technical part is not expandable.
 * 5. The PR link is missing, or a not-approved draft looks approved.
 * 6. A waiting delivery does not say why it waits.
 * 7. Agent text (build summary, verdict summary) becomes markup.
 */
import { screen, within } from "@testing-library/react";
import { expect, test } from "vitest";
import {
  candidate,
  delivery,
  output,
  receipt,
  step,
  task,
  verdict,
} from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { WorkflowTimeline } from "./WorkflowTimeline";

const steps = [
  step({ id: "st_plan", seq: 1, kind: "plan", output_id: "so_1" }),
  step({ id: "st_gate", seq: 2, kind: "plan_gate" }),
  step({ id: "st_b1", seq: 3, kind: "build", output_id: "so_b1" }),
  step({ id: "st_f1", seq: 4, kind: "freeze", candidate_id: "cd_1" }),
  step({ id: "st_v1", seq: 5, kind: "validate", candidate_id: "cd_1", state: "failed" }),
  step({ id: "st_b2", seq: 6, kind: "build", purpose: "correction" }),
  step({ id: "st_f2", seq: 7, kind: "freeze", candidate_id: "cd_2" }),
  step({ id: "st_v2", seq: 8, kind: "validate", candidate_id: "cd_2" }),
  step({ id: "st_r1", seq: 9, kind: "review", candidate_id: "cd_2" }),
  step({ id: "st_b3", seq: 10, kind: "build", purpose: "correction" }),
  step({ id: "st_f3", seq: 11, kind: "freeze", candidate_id: "cd_3" }),
  step({ id: "st_v3", seq: 12, kind: "validate", candidate_id: "cd_3" }),
  step({ id: "st_r2", seq: 13, kind: "review", candidate_id: "cd_3" }),
  step({ id: "st_pub", seq: 14, kind: "publish", candidate_id: "cd_3" }),
];

const packet = {
  id: "P1",
  severity: "Important",
  file: "core/runs.py",
  line_start: 41,
  line_end: 58,
  evidence: "the lock is never released",
  acceptance_criterion: "runs release their lock",
  required_correction: "release it in finally",
  required_tests: ["test_lock_released"],
  summary_plain: "The run keeps its lock after a crash.",
};

const candidates = [
  candidate({
    id: "cd_3",
    seq: 3,
    head_sha: "3".repeat(40),
    validations: [
      { id: "va_3", attempt: 1, status: "passed", evidence_digest: `sha256:${"9".repeat(64)}`, receipts: [receipt()] },
    ],
    verdicts: [verdict({ id: "vd_2", step_id: "st_r2", reviewed_sha: "3".repeat(40) })],
  }),
  candidate({
    id: "cd_2",
    seq: 2,
    head_sha: "2".repeat(40),
    validations: [
      { id: "va_2", attempt: 1, status: "passed", evidence_digest: null, receipts: [receipt()] },
    ],
    verdicts: [
      verdict({
        id: "vd_1",
        step_id: "st_r1",
        verdict: "corrections_required",
        summary_plain: "One problem <b>left</b>.",
        packets: [packet],
      }),
    ],
  }),
  candidate({
    id: "cd_1",
    seq: 1,
    head_sha: "abc1234".padEnd(40, "0"),
    base_sha: "def5678".padEnd(40, "0"),
    files_changed: 3,
    agent_config_paths: [".claude/settings.json"],
    validations: [
      {
        id: "va_1",
        attempt: 1,
        status: "failed",
        evidence_digest: null,
        receipts: [
          receipt({ seq: 1, name: "lint", argv: ["ruff", "check", "."], output_tail: "ok" }),
          receipt({
            seq: 2,
            name: "tests",
            status: "failed",
            exit_code: 1,
            output_tail: "FAILED test_health <script>x</script>",
          }),
        ],
      },
    ],
  }),
];

const wf = delivery({
  status: "delivered",
  cycles_used: 2,
  cycle_cap: 5,
  latest_plan_id: "so_1",
  approved_plan_id: "so_1",
  steps,
  plans: [
    { id: "so_1", step_id: "st_plan", version: 1, author: "agent", sha256: "0".repeat(64), summary_plain: "Add GET /health", created_at: "2026-10-01T12:00:00+00:00", mockups: [] },
  ],
  pr: { number: 1, url: "https://github.com/octo/app/pull/1", draft: false, not_approved: false, adopted: false, head_sha: "3".repeat(40) },
});

function show(d = wf) {
  mockApi({
    "GET /api/workflows/wf_1/candidates": () => json(candidates),
    "GET /api/workflows/wf_1/outputs/so_b1": () =>
      json(
        output({
          id: "so_b1",
          kind: "build",
          schema_id: "switchboard.build/1",
          version: null,
          text: null,
          body: { summary_plain: "Added the <i>endpoint</i>.", addressed: [], blockers: [], tests_run: [] },
        }),
      ),
    "GET /api/workflows/wf_1/publication": () => json([]),
  });
  return renderPage(
    <WorkflowTimeline task={{ ...task(), runs: [], events: [], delivery: d }} delivery={d} />,
  );
}

test("phases in order, cycles, failed command, packets and the PR", async () => {
  show();
  const rail = screen.getByRole("list", { name: "Delivery phases" });
  await within(rail).findByRole("heading", { name: "Candidate c3" });
  const headings = within(rail)
    .getAllByRole("heading")
    .map((h) => h.textContent);
  expect(headings).toEqual([
    "Brief",
    "Plan v1",
    "Plan approval",
    "Build #1",
    "Candidate c1",
    "Validation of c1",
    "Build #2 (correction 1)",
    "Candidate c2",
    "Validation of c2",
    "Review r1",
    "Build #3 (correction 2)",
    "Candidate c3",
    "Validation of c3",
    "Review r2",
    "Publish",
    "PR #1",
  ]);
  expect(screen.getByText(/cycle 2 of 5/)).toBeInTheDocument();
  // The failed command and its tail, as text.
  expect(await screen.findByText("FAILED test_health <script>x</script>")).toBeInTheDocument();
  expect(document.querySelector("script, b, i")).toBeNull();
  expect(screen.getByText(/tests failed \(exit 1\)/)).toBeInTheDocument();
  expect(screen.getAllByText("✓ 1/1").length).toBe(2);
  // Candidate facts and the agent-configuration flag.
  expect(screen.getByText(/abc1234 on def5678/)).toBeInTheDocument();
  // M4S Task 18 (deliberate change: agent or CI configuration wording)
  expect(screen.getByText("agent or CI configuration")).toBeInTheDocument();
  // The packet: plain summary first, file:line, technical detail folded.
  const summary = screen.getByText("The run keeps its lock after a crash.");
  expect(summary).toBeInTheDocument();
  expect(screen.getByText("core/runs.py:41-58")).toBeInTheDocument();
  const details = summary.closest("li")?.querySelector("details");
  expect(details).not.toBeNull();
  expect(details).not.toHaveAttribute("open");
  expect(within(details as HTMLElement).getByText(/release it in finally/)).toBeInTheDocument();
  expect(screen.getByText("One problem <b>left</b>.")).toBeInTheDocument();
  expect(await screen.findByText("Added the <i>endpoint</i>.")).toBeInTheDocument();
  // The PR link.
  const pr = screen.getByRole("link", { name: "PR #1" });
  expect(pr).toHaveAttribute("href", "https://github.com/octo/app/pull/1");
  expect(pr).toHaveAttribute("rel", "noreferrer noopener");
  expect(screen.queryByText("not approved")).toBeNull();
});

test("a draft PR is marked draft and not approved", async () => {
  show({
    ...wf,
    pr: { ...wf.pr!, draft: true, not_approved: true },
  });
  expect(await screen.findByText("draft")).toBeInTheDocument();
  expect(screen.getByText("not approved")).toBeInTheDocument();
});

// M4 final product: a PR URL is a link only when it is https (a recorded
// javascript:/http: URL is shown as text, never followed).
test.each(["javascript:alert(1)", "http://github.com/octo/app/pull/1", "//evil/x"])(
  "a PR url %s is not a link",
  async (url) => {
    show({ ...wf, pr: { ...wf.pr!, url } });
    expect(await screen.findByText("PR #1")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "PR #1" })).toBeNull();
  },
);

test("a waiting delivery says why and links the plan page", async () => {
  show(
    delivery({
      status: "waiting_operator",
      latest_plan_id: "so_1",
      question_id: "q_gate",
      waiting_reason: "waiting for your plan approval",
      open_step: step({ id: "st_gate", seq: 2, kind: "plan_gate", state: "running" }),
      steps: [
        step({ id: "st_plan", seq: 1, kind: "plan", output_id: "so_1" }),
        step({ id: "st_gate", seq: 2, kind: "plan_gate", state: "running" }),
      ],
      plans: wf.plans,
    }),
  );
  expect(await screen.findByText("Waiting: waiting for your plan approval")).toBeInTheDocument();
  expect(screen.getAllByRole("link", { name: /Open the plan/ })[0]).toHaveAttribute(
    "href",
    "/tasks/t_1/plan",
  );
});
