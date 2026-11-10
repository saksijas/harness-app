// 052 Task 6: GET /api/crew as the Fleet section reads it.
export const crewView = (over: Record<string, unknown> = {}) => ({
  enabled: true,
  available: true,
  error: null,
  drain: null,
  stop_all: null,
  captain: [
    { position: 1, number: 45, repo: "octo/app", reason: "migration: switchboard/src/switchboard/core/migrations.py" },
    { position: 2, number: 47, repo: "octo/app", reason: "stacked on crew/12" },
  ],
  note: null,
  ...over,
});

export const drainFlag = { by: "saksijas", at: "2026-11-03T20:00:00+00:00", reason: "night" };
