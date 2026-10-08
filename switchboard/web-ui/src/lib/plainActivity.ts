import type { ActiveRun, ApiEvent } from "../api/types";

// agents-panel: plain-English lines for what an agent is doing.
//
// Tool events never show the tool's input or summary (a command, a grep
// pattern, a path): only a fixed sentence per tool. Agent messages are the
// agent's own words, shown as text only, one line, capped. Anything not
// understood gets a fixed fallback, never the event kind or its data.

const MAX = 120;
// C0/C1 controls and bidi overrides/isolates/marks.
const UNSAFE = /[\u0000-\u001F\u007F-\u009F‎‏‪-‮⁦-⁩]/g;

function clean(text: string): string {
  const line = text.split("\n").find((l) => l.trim() !== "") ?? "";
  const flat = line.replace(UNSAFE, "").replace(/\s+/g, " ").trim();
  return flat.length > MAX ? `${flat.slice(0, MAX - 1).trimEnd()}…` : flat;
}

const TOOLS: Record<string, string> = {
  Read: "Reading a file",
  Grep: "Searching the code",
  Glob: "Searching the code",
  Edit: "Editing a file",
  MultiEdit: "Editing a file",
  Write: "Writing a file",
  NotebookEdit: "Editing a notebook",
  Bash: "Running a command",
  WebFetch: "Reading a web page",
  WebSearch: "Searching the web",
  Task: "Handing part of the work to a helper",
  Agent: "Handing part of the work to a helper",
  TodoWrite: "Updating its to-do list",
  AskUserQuestion: "Asking you a question",
  Skill: "Using a skill",
};

const STATUS: Record<string, string> = {
  starting: "Now starting up",
  running: "Now working",
  waiting: "Waiting for you",
  idle: "Finished its turn",
  failed: "Stopped after an error",
};

function str(value: unknown): string {
  return typeof value === "string" ? value : "";
}

/** One safe sentence for a Core event. */
export function plainActivity(event: ApiEvent): string {
  // repolish Task 10: the server's plain-English step wins.
  if (event.step && event.step.kind !== "hidden" && event.step.text) return event.step.text;
  // end repolish Task 10
  const d = event.data;
  // A sentence the server already wrote wins; only a non-empty string counts.
  const given = clean(str(d.activity));
  if (given) return given;
  switch (event.kind) {
    case "run.tool": {
      const tool = str(d.tool);
      return (Object.hasOwn(TOOLS, tool) ? TOOLS[tool] : undefined) ?? "Using a tool";
    }
    case "run.message":
      return clean(str(d.text)) || "Thinking it through";
    case "run.status": {
      const status = str(d.status);
      return (Object.hasOwn(STATUS, status) ? STATUS[status] : undefined) ?? "Status changed";
    }
    case "run.created":
      return "Starting up";
    case "run.interrupted":
      return "Interrupted";
    case "run.session":
      return "Session started";
    case "run.account_chosen":
      return "Picked an account";
    case "run.account_switched":
      return "Moved to another account";
    case "run.account_switch_refused":
      return "Could not move to another account";
    case "run.session_not_copied":
      return "Started a fresh session";
    default:
      return "Working";
  }
}

export type AgentState = "waiting on you" | "running" | "idle" | "failed";

/** The chip: a pending question wins over the run's own status. */
export function agentState(run: ActiveRun): AgentState {
  if (run.pending_question_id) return "waiting on you";
  if (run.status === "idle") return "idle";
  if (run.status === "failed") return "failed";
  return "running";
}

/** The chip's words. */
export const STATE_LABEL: Record<AgentState, string> = {
  "waiting on you": "waiting on you",
  running: "working",
  idle: "idle",
  failed: "failed",
};

/** The agent row's line: its question, else its latest event, else its status. */
export function runActivity(run: ActiveRun): string {
  if (run.pending_question_id) return "Waiting for you to answer a question";
  if (run.latest) return plainActivity(run.latest);
  return run.status === "starting" ? "Starting up" : "Getting started";
}

const ORDER: Record<AgentState, number> = { "waiting on you": 0, running: 1, idle: 2, failed: 3 };

/** Waiting on you first, then running, idle, failed; the server's order within. */
export function sortAgents(runs: readonly ActiveRun[]): ActiveRun[] {
  return runs
    .map((run, i) => ({ run, i }))
    .sort((a, b) => ORDER[agentState(a.run)] - ORDER[agentState(b.run)] || a.i - b.i)
    .map((x) => x.run);
}
// end agents-panel
