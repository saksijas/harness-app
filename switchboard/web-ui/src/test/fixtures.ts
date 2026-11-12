import type {
  ActiveRun,
  ApiEvent,
  Message,
  Overview,
  Question,
  Run,
  Task,
} from "../api/types";

import type { ApprovalCardData } from "../api/types"; // chat approvals

const AT = "2026-10-01T12:00:00+00:00";

// chat approvals: one approval card as Core sends it (GET /api/approvals).
export function approvalCard(overrides: Partial<ApprovalCardData> = {}): ApprovalCardData {
  return {
    question_id: "q_1",
    run_id: "r_1",
    task_id: "t_1",
    task_title: "Queue 409",
    role: "planner",
    role_label: "Planner",
    repo: "app",
    runtime: "claude",
    kind: "read",
    kind_label: "reads code",
    tool: "Bash",
    heading: "Agent wants to run a command",
    description: "",
    lines: ["$ cat docs/ledger.md", "$ grep -n TODO src/a.py"],
    status: "pending",
    outcome: "pending",
    outcome_line: "",
    created_at: "2026-10-07T14:02:00+00:00",
    answered_at: null,
    offer: { label: "Always allow reading code for Planner on app", kinds: ["read", "bash_read"] },
    group: '["read","planner","app","claude",["read","bash_read"]]',
    note: "",
    grant_id: null,
    destructive: false, // 086 T2
    ...overrides,
  };
}
// end chat approvals

// Pair Task 5: a task is also a valid Moving row
export type MovingTask = Task & { step: string | null; cycle: number | null; age_seconds: number; unread: boolean };
export function task(overrides: Partial<MovingTask> = {}): MovingTask {
  return {
    id: "t_1",
    title: "Fix the README",
    short_title: "Fix the README", // repolish Task 3
    body: "",
    repo: "app",
    linear_id: null,
    parent_id: null,
    status: "queued",
    queue_pos: 1,
    phase: "brainstorm",
    default_runtime: "claude",
    worktree: null,
    branch: null,
    created_at: AT,
    mode: "code",
    persona_id: null,
    workflow: "manual", // 031 Task 10
    // P2e Task 3: a queued manual task
    stage: { kind: "manual", current: null, states: { build: "waiting" }, round: null, round_cap: null, reason: "queued" },
    next_action: { kind: "none", label: "", href: "/tasks/t_1" },
    // end P2e Task 3
    step: null,
    cycle: null,
    age_seconds: 0,
    unread: false,
    // end Pair Task 5
    ...overrides,
  };
}

export function run(overrides: Partial<Run> = {}): Run {
  return {
    id: "r_1",
    task_id: "t_1",
    runtime: "claude",
    role: "build",
    account: "claude-a",
    worktree: "/wt/app/t_1",
    branch: "sb/t_1",
    session_id: "s-1",
    status: "running",
    last_activity_at: AT,
    created_at: AT,
    ...overrides,
  };
}

export function event(overrides: Partial<ApiEvent> = {}): ApiEvent {
  return {
    id: 1,
    at: AT,
    subject_type: "run",
    subject_id: "r_1",
    kind: "run.message",
    data: { text: "Reading the code" },
    ...overrides,
  };
}

export function activeRun(overrides: Partial<ActiveRun> = {}): ActiveRun {
  return { ...run(), title: "Fix the README", short_title: "Fix the README", /* repolish Task 3 */ latest: null, pending_question_id: null, ...overrides };
}

export function question(overrides: Partial<Question> = {}): Question {
  return {
    id: "q_1",
    run_id: "r_1",
    kind: "permission",
    body: { tool: "Bash", input: { command: "git push" }, title: "Claude wants to push" },
    status: "pending",
    answer: null,
    answered_by: null,
    answered_via: null,
    answered_at: null,
    created_at: AT,
    mockups: [], // mockups Task 6
    auto_answer_eligible: false, // 075c
    ...overrides,
  };
}

export function message(overrides: Partial<Message> = {}): Message {
  return {
    id: "m_1",
    direction: "user_to_orch",
    channel: "api",
    text: "hello",
    question_id: null,
    created_at: AT,
    attachments: [], // attachments Task 5
    ...overrides,
  };
}

export function overview(overrides: Partial<Overview> = {}): Overview {
  return {
    queue: [],
    drafts: [],
    runs: [],
    pending_questions: 0,
    last_event_id: 10,
    needs_you: 0, // repolish Task 14
    ...overrides,
  };
}

// personas (Task 9)
// Imported here (not in the list above) so this block merges as one piece.
import type { Persona, PersonaSnapshot, Setup } from "../api/types";

export function persona(overrides: Partial<Persona> = {}): Persona {
  return {
    id: "p_1",
    name: "Planner",
    description: "Plans",
    role: "plan",
    runtime: "claude",
    model: null,
    effort: "high",
    instructions: "You are the Planner.",
    skills: [],
    plugins: [],
    capability: "read_only",
    preferred_accounts: [],
    archived: false,
    preset: true,
    improve_only: false, // P5a final
    pair_only: false, // Pair Task 8
    created_at: AT,
    updated_at: AT,
    available: true,
    unavailable_reason: null,
    warnings: [],
    ...overrides,
  };
}

// run setup fixtures (Task 10)
export function personaSnapshot(overrides: Partial<PersonaSnapshot> = {}): PersonaSnapshot {
  return { persona_id: "p_1", name: "Planner", role: "plan", runtime: "claude", model: null,
    effort: "high", instructions: "", skills: [], plugins: [], capability: "read_only",
    preferred_accounts: [], mode: "plan", ...overrides };
}

export function setupOut(overrides: Partial<Setup> = {}): Setup {
  return { role: "plan", runtime: "claude", mapped_skill: null, mapped_skill_found: false,
    listed_skills: [], plugins: [], plugins_dropped: [], allow_mcp: false, disable_mcp: [],
    warnings: [], instructions: "",
    repo: { claude_md: false, agents_md: false, claude_skills: [], agents_skills: [],
      claude_agents: [], hooks: [], mcp_claude: [], mcp_codex: [], enabled_plugins: {}, problems: [] },
    ...overrides };
}

// M4 Task 19: delivery read models.
import type { Candidate, Delivery, Output, Receipt, Repo, Step, Verdict } from "../api/types";

export function step(overrides: Partial<Step> = {}): Step {
  return {
    id: "st_1",
    seq: 1,
    kind: "plan",
    purpose: "initial",
    state: "succeeded",
    run_id: null,
    candidate_id: null,
    output_id: null,
    error: null,
    created_at: AT,
    started_at: AT,
    finished_at: AT,
    ...overrides,
  };
}

export function delivery(overrides: Partial<Delivery> = {}): Delivery {
  return {
    id: "wf_1",
    status: "active",
    cycles_used: 0,
    cycle_cap: 5,
    personas: {
      build: { id: "p_build", name: "Builder", runtime: "claude" },
      plan: { id: "p_plan", name: "Planner", runtime: "claude" },
      review: { id: "p_review", name: "Reviewer", runtime: "codex" },
    },
    branch: "sb/t_1",
    base_ref: "main",
    repo_slug: "octo/app",
    start_sha: "a".repeat(40),
    approved_plan_id: null,
    latest_plan_id: null,
    open_step: null,
    waiting_reason: null,
    question_id: null,
    steps: [],
    pr: null,
    plans: [],
    questions: [],
    admitted_by: "operator",
    admitted_via: "api",
    source: "form",
    events_truncated: false,
    ...overrides,
  };
}

export function output(overrides: Partial<Output> = {}): Output {
  return {
    id: "so_1",
    step_id: "st_1",
    kind: "plan",
    schema_id: "switchboard.plan/1",
    author: "agent",
    status: "accepted",
    version: 1,
    body: { summary_plain: "Add GET /health", acceptance_criteria: ["returns 200"] },
    text: "# Health endpoint\n\nAdd it.",
    sha256: "0".repeat(64),
    problems: [],
    created_at: AT,
    ...overrides,
  };
}

export function receipt(overrides: Partial<Receipt> = {}): Receipt {
  return {
    seq: 1,
    name: "tests",
    argv: ["uv", "run", "pytest", "-q"],
    cwd: ".",
    required: true,
    network: false,
    status: "passed",
    exit_code: 0,
    timed_out: false,
    duration_ms: 1200,
    output_sha256: "1".repeat(64),
    output_bytes: 10,
    output_tail: "3 passed",
    receipt_sha256: "2".repeat(64),
    ...overrides,
  };
}

export function verdict(overrides: Partial<Verdict> = {}): Verdict {
  return {
    id: "vd_1",
    verdict: "approved",
    status: "accepted",
    runtime: "codex",
    account: "codex-b",
    persona_id: "p_review",
    reviewed_sha: "c".repeat(40),
    summary_plain: "Looks right.",
    packets: [],
    resolved: [],
    notes: [],
    base_sha: "a".repeat(40),
    evidence_digest: `sha256:${"d".repeat(64)}`,
    step_id: "st_review",
    created_at: AT,
    ...overrides,
  };
}

export function candidate(overrides: Partial<Candidate> = {}): Candidate {
  return {
    id: "cd_1",
    seq: 1,
    status: "frozen",
    head_sha: "c".repeat(40),
    base_sha: "a".repeat(40),
    target_sha: "a".repeat(40),
    files_changed: 2,
    insertions: 10,
    deletions: 1,
    changed: [],
    agent_config_paths: [],
    validations: [],
    verdicts: [],
    tree_sha: "e".repeat(40),
    step_id: "st_freeze",
    correction_of: null,
    created_at: AT,
    ...overrides,
  };
}

export function repo(overrides: Partial<Repo> = {}): Repo {
  return {
    alias: "app",
    default_branch: "main",
    roles: {},
    allow_mcp: false,
    github: null,
    validation: null,
    macos_network: false,
    checklist: null,
    publish_draft: false,
    ...overrides,
  };
}
// end M4 Task 19

// M4L Task 12
import type { LinearIssue, LinearLink, LinearOp, LinearStatus } from "../api/types";

export function linearStatus(overrides: Partial<LinearStatus> = {}): LinearStatus {
  return {
    on: true, // M4L final fixes (9)
    waiting: 0, // M4L final fixes (17)
    next_poll_at: null, // M4L final fixes (18)
    ticket_judge: false, // 082
    configured: true,
    signed_in: true,
    viewer: "Mustafa",
    workspace: "Acme",
    last_poll_at: AT,
    last_error: null,
    backoff_until: null,
    open: 1,
    max_open: 3,
    truncated: false,
    skipped: [],
    problem: null,
    fix: null,
    ...overrides,
  };
}

/** What GET /api/linear answers while the daemon has no Linear intake. */
export function linearOff(): LinearStatus {
  return linearStatus({
    on: false,
    configured: false,
    signed_in: false,
    viewer: null,
    workspace: null,
    last_poll_at: null,
    open: 0,
    max_open: 0,
    problem: "Linear is off (linear_config_dir is not set)",
    fix: "switchboard linear login, then restart the daemon",
  });
}

export function linearIssue(overrides: Partial<LinearIssue> = {}): LinearIssue {
  return {
    issue_id: "uuid-1",
    identifier: "ENG-1",
    url: "https://linear.app/acme/issue/ENG-1",
    title: "Fix the login redirect",
    team_key: "ENG",
    project_name: null,
    state_name: "Todo",
    repo: "app",
    intake: "needs_confirmation",
    reason: "labelled by Ana",
    fix: null,
    task_id: null,
    workflow_status: null,
    pr_url: null,
    changed_at: null,
    changes: [],
    detached: null,
    first_seen_at: AT,
    ...overrides,
  };
}

export function linearOp(overrides: Partial<LinearOp> = {}): LinearOp {
  return {
    id: "lop_1",
    kind: "comment",
    milestone: "plan_approved",
    state: "succeeded",
    attempts: 1,
    next_attempt_at: null,
    error: null,
    adopted: false,
    updated_at: AT,
    ...overrides,
  };
}

export function linearLink(overrides: Partial<LinearLink> = {}): LinearLink {
  return {
    identifier: "ENG-1",
    intake: "admitted", // M4L final fixes (18)
    url: "https://linear.app/acme/issue/ENG-1",
    changed_at: null,
    changes: [],
    detached: null,
    ops: [],
    ...overrides,
  };
}
// end M4L Task 12

// repolish Task 15: one Inbox item as GET /api/inbox/items sends it.
import type { InboxItem } from "../api/types";

export function inboxItem(overrides: Partial<InboxItem> = {}): InboxItem {
  return {
    key: "question:q_1",
    kind: "question",
    section: "needs_you",
    title: "Builder has a question",
    detail: "Fix the README",
    at: AT,
    role: "build",
    href: "/questions/q_1",
    primary: "Answer",
    run_id: "r_1",
    question_id: "q_1",
    task_id: "t_1",
    ...overrides,
  };
}
// end repolish Task 15

// P2e Task 5: Home and the Tasks list
import type { Home, InboxItem as HomeItem, TaskRowData } from "../api/types";

export function prLine(overrides: Partial<NonNullable<TaskRowData["pr"]>> = {}): NonNullable<TaskRowData["pr"]> {
  return {
    id: "w_1", state: "watching", checks: "passed", checks_passed: 3, checks_failing: 0, checks_total: 3,
    open_comments: 0, judge_error: null,
    slug: "octo/app", number: 412, url: "https://github.com/octo/app/pull/412",
    merge_allowed: false, // 071
    ...overrides,
  };
}

/** Tasks in each state of the Tasks list. */
export const tasks = {
  gate: task({
    id: "t_gate", title: "Invoice export", short_title: "Invoice export", status: "active", mode: "deliver", queue_pos: null,
    stage: { kind: "delivery", current: "plan", states: { plan: "current", build: "waiting", check: "waiting", review: "waiting", pr: "waiting" }, round: 0, round_cap: 3, reason: "plan_gate" },
    next_action: { kind: "approve_plan", label: "Review plan", href: "/tasks/t_gate/plan" },
  }),
  building: task({
    id: "t_build", title: "Search filters", short_title: "Search filters", status: "active", mode: "deliver", queue_pos: null,
    stage: { kind: "delivery", current: "build", states: { plan: "done", build: "current", check: "waiting", review: "waiting", pr: "waiting" }, round: 1, round_cap: 3, reason: "building" },
    next_action: { kind: "open_run", label: "Open run", href: "/runs/r_9" },
  }),
  capacity: task({
    id: "t_cap", title: "Login bug", short_title: "Login bug", status: "active", mode: "deliver", queue_pos: null,
    stage: { kind: "delivery", current: "plan", states: { plan: "current", build: "waiting", check: "waiting", review: "waiting", pr: "waiting" }, round: 0, round_cap: 3, reason: "capacity" },
    next_action: { kind: "none", label: "", href: "/tasks/t_cap" },
  }),
  delivered: task({
    id: "t_pr", title: "Invoice CSV", short_title: "Invoice CSV", status: "done", mode: "deliver", queue_pos: null,
    stage: { kind: "delivery", current: "pr", states: { plan: "done", build: "done", check: "done", review: "done", pr: "current" }, round: 1, round_cap: 3, reason: "watching" },
    next_action: { kind: "open_pr", label: "Open on GitHub", href: "https://github.com/octo/app/pull/412" },
  }),
  merged: task({
    id: "t_done", title: "Docs drift", short_title: "Docs drift", status: "done", mode: "deliver", queue_pos: null,
    stage: { kind: "delivery", current: "pr", states: { plan: "done", build: "done", check: "done", review: "done", pr: "done" }, round: 1, round_cap: 3, reason: "merged" },
    next_action: { kind: "open_pr", label: "Open on GitHub", href: "https://github.com/octo/app/pull/7" },
  }),
};

export function taskRow(overrides: Partial<TaskRowData> = {}): TaskRowData {
  return { task: tasks.building, section: "moving", pinned: false, snoozed_until: null, pr: null, unread: false, ...overrides };
}

export function home(overrides: Partial<Home> = {}, items: HomeItem[] = []): Home {
  return {
    needs_you: items.filter((i) => i.section === "needs_you"),
    needs_you_tasks: [],
    moving: [],
    ready: [],
    review: items.filter((i) => i.section !== "needs_you"),
    capacity: [],
    counts: { needs_you: items.filter((i) => i.section === "needs_you").length, moving: 0, ready: 0, snoozed: 0, done: 0 },
    ...overrides,
  };
}
// end P2e Task 5

// P2b Task 10
import type {
  GitHubIssue,
  GitHubIssueLink,
  GitHubIssueOp,
  GitHubIssuesStatus,
} from "../api/types";

export function githubIssuesStatus(
  overrides: Partial<GitHubIssuesStatus> = {},
): GitHubIssuesStatus {
  return {
    on: true,
    repos: ["acme/web"],
    operator_login: "operator",
    last_poll_at: AT,
    last_ok_at: AT,
    last_error: null,
    failures: 0,
    backoff_until: null,
    next_poll_at: null,
    paused: false,
    open: 1,
    max_open: 3,
    waiting: 0,
    needs_confirmation: 0,
    problem: null,
    fix: null,
    repo_errors: {},
    lines: [{ name: "gh login", level: "ok", detail: "signed in as gh-user" }],
    ...overrides,
  };
}

export function githubIssuesOff(): GitHubIssuesStatus {
  return githubIssuesStatus({
    on: false,
    repos: [],
    operator_login: null,
    last_poll_at: null,
    last_ok_at: null,
    open: 0,
    max_open: 0,
    lines: [],
    problem: "GitHub issues are off (github_issues.enabled is not set)",
    fix: "set github_issues.enabled: true in switchboard.yaml and restart the daemon",
  });
}

export function githubIssue(overrides: Partial<GitHubIssue> = {}): GitHubIssue {
  return {
    node_id: "I_acme_web_12",
    ref: "acme/web#12",
    slug: "acme/web",
    number: 12,
    url: "https://github.com/acme/web/issues/12",
    agent_title: "GitHub issue acme/web#12",
    title: "Fix the login redirect",
    state: "open",
    repo: "web",
    intake: "needs_confirmation",
    reason: "labelled by alice",
    fix: null,
    task_id: null,
    workflow_status: null,
    pr_url: null,
    changed_at: null,
    changes: [],
    detached: null,
    first_seen_at: AT,
    ...overrides,
  };
}

export function githubIssueOp(overrides: Partial<GitHubIssueOp> = {}): GitHubIssueOp {
  return {
    id: "gop_1",
    kind: "comment",
    milestone: "plan_approved",
    state: "succeeded",
    attempts: 1,
    next_attempt_at: null,
    error: null,
    adopted: false,
    updated_at: AT,
    ...overrides,
  };
}

export function githubIssueLink(overrides: Partial<GitHubIssueLink> = {}): GitHubIssueLink {
  return {
    ref: "acme/web#12",
    intake: "admitted",
    url: "https://github.com/acme/web/issues/12",
    changed_at: null,
    changes: [],
    detached: null,
    ops: [],
    ...overrides,
  };
}
// end P2b Task 10

// Pair Task 17: Home's board (GET /api/board) and its cards
import type { Board, Card } from "../api/types";

export function boardCard(over: Partial<Card> = {}): Card {
  const id = over.task_id ?? "t_1";
  return {
    task_id: id, title: "Add login", state: "working", dot: "working", preview: "", preview_kind: "none",
    repo: "app", branch: `sb/${id}`, age_seconds: 240,
    primary: { label: "Open", action: "open", href: `/tasks/${id}`, question_id: null, item_key: null },
    menu: [{ label: "Open task", action: "open_task", href: `/tasks/${id}`, question_id: null, item_key: null }],
    step: null, children: [], unread: false, settled_at: null,
    declines: [], // 069 Task 4
    ...over,
  };
}

/** A board; `idle` cards are listed only when `idleShown`, counted always. */
export function board(cards: Card[] = [], idleShown = false, capacity: Board["capacity"] = []): Board {
  const of = (s: Card["state"]) => cards.filter((c) => c.state === s);
  return {
    columns: { needs_you: of("needs_you"), working: of("working"), done: of("done"), idle: idleShown ? of("idle") : [] },
    counts: { needs_you: of("needs_you").length, working: of("working").length, done: of("done").length, idle: of("idle").length },
    idle_shown: idleShown,
    capacity,
  };
}
// end Pair Task 17
