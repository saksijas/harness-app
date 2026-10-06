// M5 Task 11: executor and graph fixtures for the dashboard tests.
import type { AcceptanceCheck, Executor, ExecutorStatus, GraphNode, GraphOut } from "../api/types";

export function executor(overrides: Partial<Executor> = {}): Executor {
  return {
    name: "langgraph",
    version: "deliver/1",
    reason: "delivery.executor is langgraph",
    available: true,
    thread_id: "wf_1",
    node: "review",
    next: [],
    waiting_on: null,
    invocations: 3,
    diverged: 0,
    updated_at: "2026-10-04T10:00:00Z",
    ...overrides,
  };
}

export const PHASES = ["plan", "plan_gate", "build", "freeze", "validate", "review", "publish"];

export function graphNodes(): GraphNode[] {
  const phases: GraphNode[] = PHASES.map((name, i) => ({
    name,
    kind: "phase",
    edges: PHASES.slice(i + 1, i + 2),
  }));
  return [
    ...phases,
    { name: "await_outcome", kind: "await", edges: PHASES },
    { name: "failure", kind: "failure", edges: [] },
    { name: "finish", kind: "finish", edges: [] },
    { name: "close", kind: "close", edges: [] },
  ];
}

export function graph(overrides: Partial<GraphOut> = {}): GraphOut {
  return {
    graph: "deliver/1",
    nodes: graphNodes(),
    position: executor(),
    history: [],
    ...overrides,
  };
}

export function check(overrides: Partial<AcceptanceCheck> = {}): AcceptanceCheck {
  return { name: "pins", ok: true, detail: "langgraph 1.2.5", fix: "", ...overrides };
}

export function executorStatus(overrides: Partial<ExecutorStatus> = {}): ExecutorStatus {
  return {
    setting: "langgraph",
    new_admissions: "langgraph",
    reason: "delivery.executor is langgraph and acceptance passed",
    acceptance: [check()],
    saves_bytes: 4096,
    ...overrides,
  };
}
