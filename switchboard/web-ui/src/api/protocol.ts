// 054 Task 6 (spec 2026-11-03-054 §1, §2): the scorecard (GET /api/scorecard)
// and the knobs (GET /api/knobs, POST /api/knobs/{key}/pin). Pinning tells
// crew never to tune that knob; it refreshes the list.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, unwrap } from "./client";
import type { components } from "./schema";

export type Scorecard = components["schemas"]["ScorecardOut"];
export type Knobs = components["schemas"]["KnobsOut"];
export type Knob = components["schemas"]["KnobOut"];
export type KnobTrial = components["schemas"]["KnobTrialOut"];

export const protocolKeys = { scorecard: ["scorecard"] as const, knobs: ["knobs"] as const };

export const useScorecard = () =>
  useQuery({ queryKey: protocolKeys.scorecard, queryFn: () => unwrap(api.GET("/api/scorecard")) });

export const useKnobs = () =>
  useQuery({ queryKey: protocolKeys.knobs, queryFn: () => unwrap(api.GET("/api/knobs")) });

export function usePinKnob() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ key, pinned }: { key: string; pinned: boolean }) =>
      unwrap(api.POST("/api/knobs/{key}/pin", { params: { path: { key } }, body: { pinned } })),
    onSuccess: (data) => client.setQueryData(protocolKeys.knobs, data),
    onSettled: () => void client.invalidateQueries({ queryKey: protocolKeys.knobs }),
  });
}

/** "1–5" or "haiku, sonnet": what crew may choose from. */
export function knobBounds(k: Knob): string {
  if (k.choices) return k.choices.join(", ");
  return `${k.min}–${k.max}`;
}

const METRIC: Record<string, string> = {
  gate_pass_rate: "gate pass rate",
  tokens_per_merged_pr: "tokens per merged PR",
  median_ready_to_merge_h: "hours to merge",
  prs_merged: "PRs merged",
};

const utc = (at: string | null | undefined) => (at ? `${at.slice(0, 16).replace("T", " ")} UTC` : "");

/** 054 v1.2: crew's latest trial of a knob, as one line ("" for none). */
export function trialText(t: KnobTrial | null | undefined): string {
  if (!t) return "";
  const move = `${String(t.old_value)} → ${String(t.new_value)}`;
  if (t.outcome === "running") return `On trial: ${move} until ${utc(t.trial_until)}`;
  const base: Record<string, number> = t.numbers?.baseline ?? {};
  const nums = Object.entries(t.numbers?.trial ?? {})
    .filter(([k]) => base[k] !== undefined)
    .map(([k, v]) => `${METRIC[k] ?? k} ${base[k]} → ${v}`);
  const why = t.reason ? ` (${t.reason})` : "";
  const day = t.ended_at ? ` on ${t.ended_at.slice(0, 10)}` : "";
  if (t.outcome === "ended") return `Last trial ended${day}${why}: ${move} not kept`;
  return `Last trial ${t.outcome}${day}: ${move}${why}${nums.length ? `; ${nums.join(", ")}` : ""}`;
}
