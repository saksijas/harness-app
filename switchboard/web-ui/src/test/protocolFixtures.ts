// 054 Task 6: GET /api/scorecard and GET /api/knobs as the UI reads them.
export const scorecardView = (over: Record<string, unknown> = {}) => ({
  enabled: true,
  day: "2026-11-03",
  gate_passed: 2,
  gate_total: 8,
  merged: 2,
  fix_rounds: 1.5,
  findings: { bug: 2, pr_review_comment: 1 },
  restacks: 1,
  conflicts: 0,
  stops: { done: 3, stale: 1 },
  interrupts: 4,
  tokens_per_merged_pr: 120000,
  time_to_merge_min: 95.4,
  reported_day: null,
  ...over,
});

const knob = (over: Record<string, unknown>) => ({
  crew_value: null,
  crew_at: null,
  min: null,
  max: null,
  choices: null,
  pinned: false,
  state: "at default",
  ...over,
});

export const knobsView = (over: Record<string, unknown> = {}) => ({
  enabled: true,
  note: null,
  knobs: [
    knob({ key: "tasks.retry_limit", label: "Retries per task", default: 3, effective: 2, crew_value: 2, min: 1, max: 5, state: "moved by crew" }),
    knob({ key: "max_concurrent_runs", label: "Runs at once", default: 2, effective: 2, crew_value: 2, min: 1, max: 4 }),
    knob({
      key: "pr_watch.judge_model",
      label: "Review model (PR judge)",
      default: "claude-haiku-5-5",
      effective: "claude-haiku-5-5",
      choices: ["claude-haiku-5-5", "claude-sonnet-5-5"],
      pinned: true,
      state: "pinned",
    }),
  ],
  ...over,
});
