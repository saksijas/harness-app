// 034 Task 6 (spec 2026-11-03-034 UI): the gate checklist and the interrupt
// counter (GET /api/gate), and recording a result (POST
// /api/gate/{check_id}/results). The Home tile and the Gate tab share one
// query; a record refreshes it.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, unwrap } from "./client";
import type { components } from "./schema";

export type Gate = components["schemas"]["GateOut"];
export type GateCheck = components["schemas"]["GateCheckOut"];
export type GateResult = components["schemas"]["GateResultOut"];
export type GateRecord = components["schemas"]["GateRecordIn"];

export const gateKeys = { all: ["gate"] as const };

export const useGate = () =>
  useQuery({ queryKey: gateKeys.all, queryFn: () => unwrap(api.GET("/api/gate")) });

export function useRecordGate() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ checkId, body }: { checkId: string; body: GateRecord }) =>
      unwrap(api.POST("/api/gate/{check_id}/results", { params: { path: { check_id: checkId } }, body })),
    onSettled: () => void client.invalidateQueries({ queryKey: gateKeys.all }),
  });
}

/** "2026-11-03 09:00 UTC" (Core stores UTC; the gate's days are UTC days). */
export function gateStamp(iso: string): string {
  return `${iso.slice(0, 16).replace("T", " ")} UTC`;
}
