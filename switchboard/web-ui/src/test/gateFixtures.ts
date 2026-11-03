// 034 Task 6: GET /api/gate as the tile and page tests read it.
export const gateView = (over: Record<string, unknown> = {}) => ({
  checks: [
    {
      id: "G1",
      title: "Jam round trip on a real repo",
      how: "Chat, distil a spec, revise, Publish.",
      source: "034",
      latest: {
        id: 1,
        check_id: "G1",
        result: "pass",
        note: "PR opened",
        evidence_url: "https://github.com/octo/app/pull/7",
        by: "operator",
        via: "web",
        message_id: null,
        recorded_at: "2026-11-03T09:00:00+00:00",
      },
      history: [],
    },
    { id: "L3-030", title: "Long build without auto-compact", how: "A real long build.", source: "030", latest: null, history: [] },
  ],
  passed: 1,
  total: 2,
  passes: false,
  interrupts: {
    today: 3,
    target: 5,
    days: ["10-28", "10-29", "10-30", "10-31", "11-01", "11-02", "11-03"].map((d, i) => ({
      day: `2026-${d}`,
      count: [0, 2, 7, 1, 0, 4, 3][i],
    })),
  },
  ...over,
});
