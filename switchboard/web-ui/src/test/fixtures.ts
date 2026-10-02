import type {
  ActiveRun,
  ApiEvent,
  Message,
  Overview,
  Question,
  Run,
  Task,
} from "../api/types";

const AT = "2026-10-01T12:00:00+00:00";

export function task(overrides: Partial<Task> = {}): Task {
  return {
    id: "t_1",
    title: "Fix the README",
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
  return { ...run(), title: "Fix the README", latest: null, pending_question_id: null, ...overrides };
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
    ...overrides,
  };
}
