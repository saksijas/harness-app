// 086 T3 (spec §3, R17, R21, R24): a task's changed files, each flagged by Core
// when the approved plan does not name it (GET /api/worktrees/detail; the same
// query key as the Sessions panel's), and one file's diff, fetched only when it
// is opened (GET /api/worktrees/diff, which refuses a path outside the list).
import { useQuery } from "@tanstack/react-query";
import { api, unwrap } from "./client";
import { keys } from "./queries";
import type { components } from "./schema";

type S = components["schemas"];
export type WorktreeDetail = S["WorktreeDetailOut"];
export type ChangedFile = S["FileChangeOut"];
export type FileDiff = S["FileDiffOut"];

export const useChanges = (taskId: string, enabled = true) =>
  useQuery({
    queryKey: keys.worktreeDetail(taskId),
    queryFn: () => unwrap(api.GET("/api/worktrees/detail", { params: { query: { task_id: taskId } } })),
    enabled: enabled && taskId !== "",
  });

export const useFileDiff = (taskId: string, path: string, enabled: boolean) =>
  useQuery({
    queryKey: keys.fileDiff(taskId, path),
    queryFn: () => unwrap(api.GET("/api/worktrees/diff", { params: { query: { task_id: taskId, path } } })),
    enabled,
  });

/** How many files Core flagged; null when there is no approved plan. */
export function outsideCount(d: WorktreeDetail): number | null {
  if (!d.plan) return null;
  return d.files.filter((f) => f.outside_plan === true).length;
}

const files = (n: number) => `${n} ${n === 1 ? "file" : "files"}`;

/** "… outside the plan", and "in the first 200" when Core cut the list
 * (worktrees.MAX_CHANGED_FILES): the count is of the listed files only. */
export function outsideText(d: WorktreeDetail, out: number, { unit = false } = {}): string {
  const cut = d.total > d.files.length ? ` in the first ${d.files.length}` : "";
  return `${unit ? files(out) : out} outside the plan${cut}`;
}

/** "Changes · 12 files · 2 outside the plan" (R24); no plan: "Changes · 12 files". */
export function changesLinkText(d: WorktreeDetail): string {
  const out = outsideCount(d);
  return ["Changes", files(d.total), out === null ? null : outsideText(d, out)].filter(Boolean).join(" · ");
}

export { files as filesText };
