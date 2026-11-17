// 088 T10: the Crew desk (spec 2026-11-17-088 §3, §6). GET
// /api/crew-platform/inbox is the stored `crew needs` snapshot, one person's
// slice in groups; ruling, bulk defaults, refresh and the verdict approval
// answer 202 {job_id} and settle as jobs (settleJob, as api/crew.ts does).
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, unwrap } from "./client";
import { settleJob } from "./jobs";
import type { components } from "./schema";

type S = components["schemas"];
export type CrewInbox = S["CrewInboxOut"];
export type CrewAsk = S["CrewAskOut"];
export type CrewVerdict = S["CrewVerdictOut"];
export type CrewGroup = keyof CrewInbox["groups"];
export type RuleIn = S["RuleIn"];

/** What `crew rule` answered (the rule job's result). */
export type RuleResult = {
  linear?: string | null;
  slack?: string | null;
  ruling?: string | null;
  line?: string | null;
  reason?: string | null;
};
/** One ask of a bulk Apply defaults. */
export type BulkItem = { ask_id: string; status: string; error?: string | null; result?: RuleResult | null };
/** The verdict job's result (`crew_verdicts.ApproveResult`). */
export type ApproveResult = { ok: boolean; reason?: string | null; title?: string | null; head?: string | null };

export const crewDeskKeys = {
  all: ["crew-desk"] as const,
  inbox: (person?: string) => ["crew-desk", "inbox", person ?? ""] as const,
};

/** The groups in the page's order, with their headings. */
export const GROUPS: { key: CrewGroup; label: string }[] = [
  { key: "t2", label: "Needs you" },
  { key: "past_due", label: "Past due" },
  { key: "open", label: "Open" },
  { key: "alarms", label: "Alarms" },
  { key: "decided", label: "Decided without you" },
];

export const useCrewInbox = (person?: string) =>
  useQuery({
    queryKey: crewDeskKeys.inbox(person),
    queryFn: () => unwrap(api.GET("/api/crew-platform/inbox", { params: { query: person ? { person } : {} } })),
    refetchInterval: 30_000,
    placeholderData: keepPreviousData, // another person's slice: the old list stays until it comes
  });

function useJobMutation<In, Out>(post: (body: In) => Promise<unknown>) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async (body: In) => settleJob<Out>((await post(body)) as Out),
    onSettled: () => void client.invalidateQueries({ queryKey: crewDeskKeys.all }),
  });
}

export const useRule = () =>
  useJobMutation<RuleIn, RuleResult>((body) => unwrap(api.POST("/api/crew-platform/rule", { body })));

export const useBulkDefaults = () =>
  useJobMutation<string[], BulkItem[]>((ask_ids) => unwrap(api.POST("/api/crew-platform/rule/bulk", { body: { ask_ids } })));

export const useCrewRefresh = () =>
  useJobMutation<void, unknown>(() => unwrap(api.POST("/api/crew-platform/refresh")));

export const useApproveVerdict = () =>
  useJobMutation<S["CrewVerdictIn"], ApproveResult>((body) => unwrap(api.POST("/api/crew-platform/verdict", { body })));

export function useSkip() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (ask_id: string) => unwrap(api.POST("/api/crew-platform/skip", { body: { ask_id } })),
    onSettled: () => void client.invalidateQueries({ queryKey: crewDeskKeys.all }),
  });
}

/** The card's heading: the plain-words name first, then the id. */
export function askTitle(a: CrewAsk): string {
  const id = a.issue ?? a.subject ?? "";
  if (a.title) return id ? `${a.title} (${id})` : a.title;
  return id || a.question;
}

/** "17:00 ET · in 3 h" for the next sitting. */
export function sittingText(iso: string, now = Date.now()): string {
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return "";
  const clock = at.toLocaleTimeString("en-US", { hour: "2-digit", minute: "2-digit", hour12: false, timeZone: "America/New_York" });
  const min = Math.round((at.getTime() - now) / 60_000);
  const when = min <= 0 ? "now" : min < 60 ? `in ${min} min` : `in ${Math.round(min / 60)} h`;
  return `${clock} ET · ${when}`;
}

/** "asked 5 h ago" from the ask's age in hours. */
export function ageText(hours: number | null | undefined): string | null {
  if (hours === null || hours === undefined) return null;
  if (hours < 1) return `asked ${Math.max(1, Math.round(hours * 60))} min ago`;
  if (hours < 48) return `asked ${Math.round(hours)} h ago`;
  return `asked ${Math.round(hours / 24)} days ago`;
}
