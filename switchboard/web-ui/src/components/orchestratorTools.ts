// repolish Task 20 fix (ruling C19): one fixed plain sentence per orchestrator
// tool. Never ids, arguments or summaries.
const LINES: Record<string, string> = {
  status: "Checked on the agents",
  create_task: "Drafted a task",
  reorder_queue: "Reordered the queue",
  start_run: "Started a task",
  send_to_run: "Messaged an agent",
  interrupt_run: "Interrupted an agent",
  stop_run: "Stopped an agent",
  close_task: "Closed a task",
  // 031 Task 14: Deliver's tools went with Deliver; open_task replaces them
  open_task: "Opened a task",
  // end 031 Task 14
  answer_question: "Answered a routine question",
  escalate_question: "Passed a question to you",
  create_stack_review: "Started a stack review",
  rerun_stack_review: "Reran a stack review",
  propose_grant: "Proposed a permission grant",
  watch_pr: "Started watching a pull request",
  pr_watch_status: "Checked a pull request watch",
};

export function toolLine(tool: unknown): string {
  const name = typeof tool === "string" ? tool.replace(/^mcp__switchboard__/, "") : "";
  if (Object.hasOwn(LINES, name)) return LINES[name]!;
  if (/^(read|list|get)_/.test(name)) return "Checked on the agents";
  return "Used a tool";
}
