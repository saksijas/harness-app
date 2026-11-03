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
  trial: null,
  ...over,
});

// crew v1.2's latest trial of a knob (GET /api/knobs `trial`)
export const trial = (over: Record<string, unknown> = {}) => ({
  outcome: "running",
  old_value: 3,
  new_value: 2,
  signal: "switchboard.stops.error_failed",
  started_at: "2026-11-03T23:00:00+00:00",
  trial_until: "2026-11-04T23:00:00+00:00",
  ended_at: null,
  numbers: null,
  reason: null,
  ...over,
});

export const knobsView = (over: Record<string, unknown> = {}) => ({
  enabled: true,
  note: null,
  knobs: [
    knob({
      key: "tasks.retry_limit",
      label: "Retries per task",
      default: 3,
      effective: 2,
      crew_value: 2,
      min: 1,
      max: 5,
      state: "moved by crew",
      trial: trial({
        outcome: "kept",
        ended_at: "2026-11-04T23:00:00+00:00",
        numbers: { day: "2026-11-04", trial: { tokens_per_merged_pr: 700 }, baseline: { tokens_per_merged_pr: 1000 } },
      }),
    }),
    knob({
      key: "max_concurrent_runs",
      label: "Runs at once",
      default: 2,
      effective: 1,
      crew_value: 1,
      min: 1,
      max: 4,
      state: "on trial",
      trial: trial({ old_value: 2, new_value: 1 }),
    }),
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
