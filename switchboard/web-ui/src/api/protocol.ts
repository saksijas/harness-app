// 054 Task 6 (spec 2026-11-03-054 §1, §2): the scorecard (GET /api/scorecard)
// and the knobs (GET /api/knobs, POST /api/knobs/{key}/pin). Pinning tells
// crew never to tune that knob; it refreshes the list.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, unwrap } from "./client";
import type { components } from "./schema";

export type Scorecard = components["schemas"]["ScorecardOut"];
export type Knobs = components["schemas"]["KnobsOut"];
export type Knob = components["schemas"]["KnobOut"];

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
