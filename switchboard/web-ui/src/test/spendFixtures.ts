// 056 Task 6: GET /api/spend and GET /api/spend/controls as the UI reads them.
const agent = (over: Record<string, unknown>) => ({
  source: "run",
  role: "agent · build",
  label: "Add login",
  task_id: "t_1",
  repo: "app",
  account: "claude-a",
  input_tokens: 100,
  output_tokens: 50,
  cache_read_tokens: 9000,
  cache_write_tokens: 10,
  tokens: 160,
  cost_usd: 4.5,
  cost_source: "reported",
  ...over,
});

const day = (d: string, cost_usd: number) => ({ day: d, cost_usd, tokens: Math.round(cost_usd * 1000) });

export const spendView = (over: Record<string, unknown> = {}) => ({
  period: "day",
  start: "2026-11-04T00:00:00+00:00",
  end: "2026-11-05T00:00:00+00:00",
  totals: {
    input_tokens: 120_000,
    output_tokens: 30_000,
    cache_read_tokens: 2_500_000,
    cache_write_tokens: 4_000,
    tokens: 154_000,
    cost_usd: 6.25,
    unpriced: 2,
    agents: 3,
    by_source: { reported: 6.0, estimated: 0.25 },
  },
  top: [
    agent({ agent_id: "r_build" }),
    agent({ agent_id: "ag_chat", source: "session", role: "orchestrator", label: "Orchestrator chat", task_id: null, cost_usd: 1.5 }),
    agent({ agent_id: "r_codex", role: "agent · review", label: "Review login", account: "codex-a", cost_usd: null, cost_source: "none" }),
  ],
  by_role: [
    { role: "agent · build", cost_usd: 4.5, tokens: 160, agents: 1, unpriced: 0 },
    { role: "orchestrator", cost_usd: 1.5, tokens: 160, agents: 1, unpriced: 0 },
  ],
  by_account: [{ account: "claude-a", cost_usd: 6.0, tokens: 320, agents: 2, unpriced: 0 }],
  by_task: [{ task_id: "t_1", title: "Add login", cost_usd: 4.5, tokens: 160 }],
  trend: [
    day("2026-10-29", 1),
    day("2026-10-30", 0),
    day("2026-10-31", 2),
    day("2026-11-01", 3),
    day("2026-11-02", 0.5),
    day("2026-11-03", 8),
    day("2026-11-04", 6.25),
  ],
  ...over,
});

export const spendControls = (over: Record<string, unknown> = {}) => ({
  today_usd: 6.25,
  week_usd: 19.75,
  daily_usd: 10,
  weekly_usd: 0,
  hold: null,
  mode: "normal",
  mode_source: "config",
  crew: true,
  note: null,
  wakes: { count: 12, avg_usd: 0.12, coalesced: 9, skipped: 31 }, // 057 D7
  ...over,
});
