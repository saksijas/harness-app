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
  create_delivery: "Started a delivery",
  answer_question: "Answered a routine question",
  escalate_question: "Passed a question to you",
  deliver_linear_issue: "Picked up a Linear issue",
  create_stack_review: "Started a stack review",
  rerun_stack_review: "Reran a stack review",
  propose_grant: "Proposed a permission grant",
  watch_pr: "Started watching a pull request",
  pr_watch_status: "Checked a pull request watch",
  deliver_github_issue: "Picked up a GitHub issue",
};

export function toolLine(tool: unknown): string {
  const name = typeof tool === "string" ? tool.replace(/^mcp__switchboard__/, "") : "";
  if (Object.hasOwn(LINES, name)) return LINES[name]!;
  if (/^(read|list|get)_/.test(name)) return "Checked on the agents";
  return "Used a tool";
}
