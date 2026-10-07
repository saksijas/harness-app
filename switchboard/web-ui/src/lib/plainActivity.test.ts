import { expect, test } from "vitest";
import { activeRun, event } from "../test/fixtures";
import { agentState, plainActivity, runActivity, sortAgents } from "./plainActivity";

const ev = (kind: string, data: Record<string, unknown>) => event({ kind, data });

// Failure modes (AGENTS.md: written before the code):
//  1. a raw command, grep pattern, path or JSON from a tool event shows up
//  2. an event kind nobody mapped prints its internal kind name
//  3. agent text with bidi/control characters or an essay reaches the panel
//  4. a waiting run is not first
//  5. a run waiting on a question is shown as "running"

test.each([
  [ev("run.tool", { tool: "Read", summary: "/abs/src/quota.py" }), "Reading a file"],
  [ev("run.tool", { tool: "Grep", summary: "secret_[a-z]+" }), "Searching the code"],
  [ev("run.tool", { tool: "Glob", summary: "**/*.py" }), "Searching the code"],
  [ev("run.tool", { tool: "Edit", summary: "x" }), "Editing a file"],
  [ev("run.tool", { tool: "Write", summary: "x" }), "Writing a file"],
  [ev("run.tool", { tool: "Bash", summary: "grep -rn token ." }), "Running a command"],
  [ev("run.tool", { tool: "WebFetch", summary: "https://x" }), "Reading a web page"],
  [ev("run.tool", { tool: "Task", summary: "x" }), "Handing part of the work to a helper"],
  [ev("run.tool", { tool: "mcp__github__create_pr", summary: "x" }), "Using a tool"],
  [ev("run.tool", { summary: "x" }), "Using a tool"],
  [ev("run.message", { text: "Reading the quota code.\nThen more." }), "Reading the quota code."],
  [ev("run.message", { text: "   " }), "Thinking it through"],
  [ev("run.message", {}), "Thinking it through"],
  [ev("run.status", { status: "running" }), "Now working"],
  [ev("run.status", { status: "idle" }), "Finished its turn"],
  [ev("run.status", { status: "failed", error_kind: "crash" }), "Stopped after an error"],
  [ev("run.status", { status: "waiting" }), "Waiting for you"],
  [ev("run.status", { status: "weird" }), "Status changed"],
  [ev("run.created", { runtime: "claude", account: "a" }), "Starting up"],
  [ev("run.interrupted", {}), "Interrupted"],
  [ev("run.session", {}), "Session started"],
  [ev("run.account_chosen", { account: "work" }), "Picked an account"],
  [ev("run.account_switched", { from: "a", to: "b" }), "Moved to another account"],
  [ev("run.account_switch_refused", { reason: "x" }), "Could not move to another account"],
  [ev("run.session_not_copied", { reason: "x" }), "Started a fresh session"],
])("%# plain line for each event kind", (e, line) => {
  expect(plainActivity(e)).toBe(line);
});

test("an unknown event kind gets a fixed fallback, never its kind or data", () => {
  const line = plainActivity(ev("run.brand_new", { summary: "grep -rn token", text: "{json}" }));
  expect(line).toBe("Working");
  expect(plainActivity(ev("orchestrator.tool", { tool: "Bash", summary: "rm -rf" }))).toBe("Working");
});

test("an activity sentence from the server wins, but only as a string", () => {
  expect(plainActivity(ev("run.tool", { tool: "Read", activity: "Reading quota.py" }))).toBe(
    "Reading quota.py",
  );
  expect(plainActivity(ev("run.tool", { tool: "Read", activity: { x: 1 } }))).toBe("Reading a file");
  expect(plainActivity(ev("run.tool", { tool: "Read", activity: "" }))).toBe("Reading a file");
});

test("agent text is stripped of control and bidi characters and capped", () => {
  const line = plainActivity(ev("run.message", { text: "Hi‮there\u0007 world" }));
  expect(line).toBe("Hithere world");
  const long = plainActivity(ev("run.message", { text: "word ".repeat(100) }));
  expect(long.length).toBeLessThanOrEqual(120);
  expect(long.endsWith("…")).toBe(true);
});

test("hostile text stays a string (rendered inert by React)", () => {
  expect(plainActivity(ev("run.message", { text: "<img src=x onerror=alert(1)>" }))).toBe(
    "<img src=x onerror=alert(1)>",
  );
});

test("the state: a pending question wins over every status", () => {
  expect(agentState(activeRun({ status: "running" }))).toBe("running");
  expect(agentState(activeRun({ status: "starting" }))).toBe("running");
  expect(agentState(activeRun({ status: "waiting" }))).toBe("running");
  expect(agentState(activeRun({ status: "idle" }))).toBe("idle");
  expect(agentState(activeRun({ status: "failed" }))).toBe("failed");
  expect(agentState(activeRun({ status: "running", pending_question_id: "q" }))).toBe("waiting on you");
  expect(agentState(activeRun({ status: "failed", pending_question_id: "q" }))).toBe("waiting on you");
});

test("a run's line: waiting question, no event yet, or its latest event", () => {
  expect(runActivity(activeRun({ pending_question_id: "q" }))).toBe("Waiting for you to answer a question");
  expect(runActivity(activeRun({ latest: null, status: "starting" }))).toBe("Starting up");
  expect(runActivity(activeRun({ latest: null, status: "running" }))).toBe("Getting started");
  expect(runActivity(activeRun({ latest: ev("run.tool", { tool: "Grep" }) }))).toBe("Searching the code");
});

test("order: waiting on you, running, idle, failed; ties keep the server's order", () => {
  const runs = [
    activeRun({ id: "f", status: "failed" }),
    activeRun({ id: "i", status: "idle" }),
    activeRun({ id: "r1", status: "running" }),
    activeRun({ id: "w", status: "waiting", pending_question_id: "q" }),
    activeRun({ id: "r2", status: "starting" }),
  ];
  expect(sortAgents(runs).map((r) => r.id)).toEqual(["w", "r1", "r2", "i", "f"]);
  expect(runs[0]?.id).toBe("f"); // input untouched
});
