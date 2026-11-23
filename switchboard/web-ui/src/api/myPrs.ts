// 090 Task 7: the My PRs page's API. GET /api/my-prs is a snapshot (as_of,
// refreshing, refresh_error); GET /api/my-prs/people is a second one. A 404 on
// the first means `my_prs.repo` is not set: the page's off state.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, unwrap } from "./client";
import type { components } from "./schema";

type S = components["schemas"];
export type MyPrs = S["MyPrsOut"];
export type PrCard = S["PrCard"];
export type Bucket = PrCard["bucket"];
export type People = S["PeopleOut"];
export type Person = S["Person"];
export type PingIn = S["PingIn"];
export type PingResult = S["PingResult"];
export type Rerequest = S["RerequestOut"];

export const myPrsKeys = { all: ["my-prs"] as const, people: ["my-prs", "people"] as const };

export const useMyPrs = () =>
  useQuery({
    queryKey: myPrsKeys.all,
    queryFn: () => unwrap(api.GET("/api/my-prs")),
    refetchInterval: 15_000,
  });

export const useMyPrsPeople = (enabled: boolean) =>
  useQuery({
    queryKey: myPrsKeys.people,
    queryFn: () => unwrap(api.GET("/api/my-prs/people")),
    refetchInterval: 60_000,
    enabled,
  });

export function useMyPrsRefresh() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: () => unwrap(api.POST("/api/my-prs/refresh")),
    onSuccess: (data) => client.setQueryData(myPrsKeys.all, data),
    onSettled: () => void client.invalidateQueries({ queryKey: myPrsKeys.all }),
  });
}

/** What a Run answered: the new task, or a refusal that may name the task already on it. */
export type RunAnswer = { ok: true; task_id: string } | { ok: false; reason: string; task_id: string | null };

/** `unwrap` keeps only `detail`; a refused Run also carries `task_id`, so this reads the body itself. */
export async function runPr(number: number): Promise<RunAnswer> {
  const { data, error, response } = await api.POST("/api/my-prs/{number}/run", { params: { path: { number } } });
  if (response.ok) return { ok: true, task_id: String((data as { task_id: string }).task_id) };
  const body = (error ?? {}) as { detail?: unknown; task_id?: unknown };
  const reason =
    typeof body.detail === "string" && body.detail ? body.detail : `Could not start the run (HTTP ${response.status})`;
  return { ok: false, reason, task_id: typeof body.task_id === "string" ? body.task_id : null };
}

export function useRerequest() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (number: number) =>
      unwrap(api.POST("/api/my-prs/{number}/rerequest", { params: { path: { number } } })),
    onSettled: () => void client.invalidateQueries({ queryKey: myPrsKeys.all }),
  });
}

export function usePing(number: number) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (body: PingIn) =>
      unwrap(api.POST("/api/my-prs/{number}/ping", { params: { path: { number } }, body })),
    onSettled: () => {
      void client.invalidateQueries({ queryKey: myPrsKeys.all });
      void client.invalidateQueries({ queryKey: myPrsKeys.people });
    },
  });
}

/** The page's buckets in order, with their headings. */
export const BUCKETS: { key: Bucket; label: string }[] = [
  { key: "changes_requested", label: "Changes requested" },
  { key: "review_needed", label: "Review needed" },
  { key: "approved", label: "Approved" },
  { key: "no_review", label: "No review yet" },
  { key: "draft", label: "Draft" },
];

// 090 final fix: before the first Slack read the scopes are a placeholder
export const READING_PEOPLE = "Reading Slack people…";
export const SLACK_UNREAD = "Ping is off. Slack could not be read.";

/** Why Ping is off, or null when it can be used. Until Slack was read once the
 * scopes say nothing: it is still being read, or the read failed. */
export function pingOffReason(people: People | undefined): string | null {
  if (!people) return null;
  if (people.as_of == null) return people.refresh_error ? SLACK_UNREAD : READING_PEOPLE;
  // end 090 final fix
  if (people.scopes.ok) return null;
  const missing = people.scopes.missing ?? [];
  return missing.length
    ? `Ping is off. Slack token lacks ${missing.join(", ")}: add it to the user token and reinstall.`
    : "Ping is off. Add a Slack user token and reinstall the app.";
}
