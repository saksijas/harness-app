// 086 T7 (spec §7, R48, R49): the notification monitor. Core computes the
// health (GET /api/notify/health); the client only shows it. "Send a test"
// (POST /api/notify/test) is at most one a minute (429) and 409 while
// Telegram is off.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, api, unwrap } from "./client";
import type { components } from "./schema";

type S = components["schemas"];
export type NotifyHealth = S["NotifyHealthOut"];
export type NotifyCheck = S["NotifyCheckOut"];
export type NotifyTest = S["NotifyTestOut"];

export const notifyKeys = { health: ["notify", "health"] as const };

/** A test on its way (not sent, not refused, not yet late). */
export const testPending = (t: NotifyTest | null | undefined) =>
  !!t && !t.sent_at && !t.late && t.outcome !== "rejected" && t.outcome !== "dropped";

export const useNotifyHealth = () =>
  useQuery({
    queryKey: notifyKeys.health,
    queryFn: () => unwrap(api.GET("/api/notify/health")),
    // every minute (the job's pace); every 2 s while a test is on its way
    refetchInterval: (query) => (testPending(query.state.data?.last_test) ? 2_000 : 60_000),
  });

export const useSendTest = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: () => unwrap(api.POST("/api/notify/test")),
    onSettled: () => client.invalidateQueries({ queryKey: notifyKeys.health }),
  });
};

/** The first failing check, the one the banner names. */
export function firstFailing(h: NotifyHealth | undefined): NotifyCheck | undefined {
  return h?.checks.find((c) => c.status === "fail");
}

/** What the panel says about the last test: "Sent 12:01:04 (1.2 s)",
 * "Not sent (dropped)", "Not sent after 60 s", or "Sending…". */
export function testLine(t: NotifyTest | null | undefined): string | null {
  if (!t) return null;
  if (t.outcome === "rejected") return "Telegram refused the test";
  if (t.sent_at) {
    const at = new Date(t.sent_at).toLocaleTimeString("en-GB", { hour12: false });
    return `Sent ${at} (${(t.seconds ?? 0).toFixed(1)} s)`;
  }
  if (t.outcome === "dropped") return "Not sent (dropped)";
  if (t.late) return "Not sent after 60 s";
  return "Sending…";
}

/** A 429 from "Send a test": one a minute. */
export const tooSoon = (e: unknown) => e instanceof ApiError && e.status === 429;
