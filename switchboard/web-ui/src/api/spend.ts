// 056 Task 6 (spec 2026-11-03-056 D8, D10, D12): token spend. The view
// (GET /api/spend?period=day|week), Home's controls (GET /api/spend/controls),
// the budget mode switch (POST /api/spend/mode) and Lift (POST
// /api/spend/lift), which refresh the controls.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, unwrap } from "./client";
import type { components } from "./schema";

type S = components["schemas"];
export type Spend = S["SpendViewOut"];
export type SpendAgent = S["SpendAgentOut"];
export type SpendControls = S["SpendControlsOut"];
export type SpendPeriod = "day" | "week";
export type BudgetMode = "frugal" | "normal" | "wild";

export const spendKeys = {
  all: ["spend"] as const,
  view: (period: SpendPeriod) => ["spend", "view", period] as const,
  controls: ["spend", "controls"] as const,
};

export const useSpend = (period: SpendPeriod) =>
  useQuery({
    queryKey: spendKeys.view(period),
    queryFn: () => unwrap(api.GET("/api/spend", { params: { query: { period } } })),
    refetchInterval: 30_000,
  });

export const useSpendControls = () =>
  useQuery({
    queryKey: spendKeys.controls,
    queryFn: () => unwrap(api.GET("/api/spend/controls")),
    refetchInterval: 30_000,
  });

function useControl<T>(fn: (arg: T) => Promise<SpendControls>) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: fn,
    onSuccess: (data) => client.setQueryData(spendKeys.controls, data),
  });
}

/** null goes back to the config's mode. */
export const useSetBudgetMode = () =>
  useControl((mode: BudgetMode | null) => unwrap(api.POST("/api/spend/mode", { body: { mode } })));

export const useLiftCap = () => useControl((_: void) => unwrap(api.POST("/api/spend/lift")));

/** "$1,234.56"; a cost with no price is "no price", never $0. */
export function usd(v: number | null | undefined): string {
  if (v == null) return "no price";
  return `$${v.toLocaleString("en", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

/** 1234567 -> "1.2M", 12345 -> "12.3k". */
export function tokens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 10_000) return `${(n / 1_000).toFixed(1)}k`;
  return n.toLocaleString("en");
}

export const MODE_TEXT: Record<BudgetMode, string> = {
  frugal: "Helpers, judges and asks use the cheaper model; no spare-quota jobs start.",
  normal: "As configured.",
  wild: "Spare-quota jobs may use the whole weekly window.",
};
