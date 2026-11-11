// P2e Task 4: one pull request as a row (UI review U11): a glyph and a word for
// its state, #n, the title, the checks in counts, open comments, and the actions
// Re-watch, Stop (with Undo) and Open on GitHub. It replaces the CLI-style
// watch line. The URL is the PR receipt's or the watch's raw URL, so it is a
// link only when it is an absolute https URL (PrLink's rule).
// 071: Merge (the operator's one press; Core carries it in), then the press's
// line: "Merging…", "⚠ Merge blocked · <reason>" or "Merge stopped: <detail>",
// and Cancel while nothing was sent to GitHub yet.
import { useRef, useState } from "react"; // P2e Task 10 fix round 2
import { useQueryClient } from "@tanstack/react-query";
import { prWatchKeys, keys, usePrMerge, usePrWatchAction } from "../api/queries"; // 071: usePrMerge
import { stopWatchWithUndo } from "../lib/stopWatch";
import { useUndoScope } from "../lib/undo";
import type { Tone } from "../lib/status";
import { NamedIcon, type IconName } from "./icons";
import { ErrorNotice } from "./Notice";
import { isHttpsUrl } from "./PrLink";

/** What the row reads of a watch (`PrWatchOut` and the task card's `pr_watch`). */
export interface PrRowWatch {
  id: string;
  url: string;
  slug: string;
  number: number;
  state: string;
  stop_reason?: string | null;
  pr_state?: string | null;
  checks: string;
  checks_passed?: number;
  checks_failing?: number;
  checks_total?: number;
  open_comments: number;
  last_error?: string | null;
  judge_error?: string | null;
  e2e?: PrRowE2e | null; // 072: the E2E proof stage (the watch list's rows)
  // 071: the merge lane
  head_sha?: string | null;
  merge_allowed?: boolean;
  merge?: PrRowMerge | null;
}

/** 071: the watch's latest Merge press (`MergeOut`). */
export interface PrRowMerge {
  id: string;
  state: string;
  blocked: boolean;
  reason?: string | null;
  detail?: string | null;
  cancellable: boolean;
}

const MERGE_REASONS: Record<string, string> = { checks: "checks", review: "review", behind: "behind", github: "GitHub" };

/** 071: the press's one line (null when there is nothing to say). */
export function mergeLine(m: PrRowMerge | null | undefined): { text: string; tone: Tone } | null {
  if (!m) return null;
  if (m.state === "merged") return null; // the PR's own state says Merged
  if (m.state === "stopped") {
    if (m.reason === "cancelled") return null;
    return { text: `Merge stopped: ${m.detail ?? "see GitHub"}`, tone: "danger" };
  }
  if (m.blocked) return { text: `⚠ Merge blocked · ${MERGE_REASONS[m.reason ?? "github"] ?? "GitHub"}`, tone: "attention" };
  return { text: m.detail ? `Merging… ${m.detail}` : "Merging…", tone: "neutral" };
}

// 072: the watch's E2E proof run (`E2eOut`): its state in Core's words, the
// button's `can_start` and `why_not`
export interface PrRowE2e {
  state: string;
  text: string;
  task_id: string | null;
  evidence_url: string | null;
  fix_task_id: string | null;
  can_start: boolean;
  why_not: string | null;
}

const E2E_WORDS: Record<string, string> = {
  none: "Not walked yet",
  running: "Walking the PR",
  checking_baseline: "Checking the last release",
  confirmed: "Confirmed",
  not_confirmed: "Not confirmed",
  pre_existing: "Defect is on the last release too",
  blocked: "Blocked",
};

function e2eTone(state: string): Tone {
  if (state === "confirmed") return "success";
  if (state === "not_confirmed" || state === "blocked") return "danger";
  if (state === "pre_existing") return "attention";
  return "neutral";
}
// end 072

type StateKey = "open" | "draft" | "merged" | "closed" | "paused";
const STATES: Record<StateKey, { word: string; icon: IconName; tone: Tone }> = {
  open: { word: "Open", icon: "pr", tone: "success" },
  draft: { word: "Draft", icon: "pr", tone: "neutral" },
  merged: { word: "Merged", icon: "merged", tone: "success" },
  closed: { word: "Closed", icon: "x", tone: "danger" },
  paused: { word: "Watching paused", icon: "pause", tone: "attention" },
};

/** The PR's state: merged or closed (the watch saw it), watching paused, else draft or open. */
export function prStateOf({ draft, watch }: { draft?: boolean; watch?: PrRowWatch | null }) {
  let key: StateKey = draft ? "draft" : "open";
  if (watch) {
    const reason = watch.state === "stopped" ? watch.stop_reason : null;
    if (reason === "merged" || watch.pr_state === "MERGED") key = "merged";
    else if (reason === "closed" || watch.pr_state === "CLOSED") key = "closed";
    else if (watch.state === "parked") key = "paused";
  }
  return { key, ...STATES[key] };
}

/** "3 of 3 passed", "1 failing", "1 of 3 passed, the rest running"; the verdict word in plain words when nothing was counted. */
export function checksText(w: PrRowWatch): string {
  const total = w.checks_total ?? 0;
  const passed = w.checks_passed ?? 0;
  const failing = w.checks_failing ?? 0;
  if (failing > 0) return `${failing} failing`;
  if (total > 0) {
    if (passed === total) return `${passed} of ${total} passed`;
    return `${passed} of ${total} passed, the rest running`;
  }
  switch (w.checks) {
    case "passed": return "Checks passed";
    case "failed": return "Checks failing";
    case "pending":
    case "waiting": return "Checks running";
    case "none": return "No checks";
    default: return "Checks not read yet";
  }
}

function checksTone(w: PrRowWatch): Tone {
  if ((w.checks_failing ?? 0) > 0 || w.checks === "failed") return "danger";
  if (w.checks === "passed") return "success";
  return "neutral";
}

export function PrRow({
  number,
  url,
  title,
  slug,
  draft,
  watch,
}: {
  number: number;
  url: string;
  title?: string;
  slug?: string;
  draft?: boolean;
  watch?: PrRowWatch | null;
}) {
  const act = usePrWatchAction();
  const merge = usePrMerge(); // 071
  // P2e Task 10 fix round 2: Stop waits out its Undo window; leaving the screen sends it
  const client = useQueryClient();
  const [stopping, setStopping] = useState(false);
  const stoppingNow = useRef(false);
  const own = useUndoScope(); // P2e final fix: unmounting sends this row's stop only
  const state = prStateOf({ draft, watch });
  const name = `${slug ?? watch?.slug ?? "PR"}#${number}`;
  const live = watch && watch.state !== "stopped";
  const note = live ? (watch.last_error ? `Last error: ${watch.last_error}` : watch.judge_error) : null;
  return (
    <div className="pr-row" data-testid="pr-row" data-state={state.key}>
      <p className="pr-row-head">
        <span className={`pr-state tone-${state.tone}`}>
          <NamedIcon name={state.icon} size={16} />
          <span>{state.word}</span>
        </span>
        <span className="pr-number">#{number}</span>
        {title && <span className="pr-title">{title}</span>}
      </p>
      {watch && (
        <p className="pr-row-facts small">
          <span className={`pr-checks tone-${checksTone(watch)}`}>{checksText(watch)}</span>
          <span className="muted">
            {watch.open_comments} open comment{watch.open_comments === 1 ? "" : "s"}
          </span>
        </p>
      )}
      {note && <p className="small warn">{note}</p>}
      {/* 072: the E2E proof stage; agent words are React text */}
      {watch?.e2e && (
        <p className="pr-row-facts small" data-testid="pr-e2e">
          <span className={`tone-${e2eTone(watch.e2e.state)}`}>
            E2E: {E2E_WORDS[watch.e2e.state] ?? watch.e2e.state}
          </span>
          {watch.e2e.text && <span className="muted">{watch.e2e.text}</span>}
          {watch.e2e.evidence_url && isHttpsUrl(watch.e2e.evidence_url) && (
            <a href={watch.e2e.evidence_url} target="_blank" rel="noreferrer noopener">
              Screenshots
            </a>
          )}
        </p>
      )}
      {/* end 072 */}
      {(() => {
        // 071: the press's line
        const line = watch ? mergeLine(watch.merge) : null;
        return line && <p className={`small pr-merge tone-${line.tone}`} data-testid="pr-merge">{line.text}</p>;
      })()}
      <div className="pr-row-actions">
        {/* 071: the operator's one Merge press, and its cancel */}
        {watch && watch.merge_allowed && watch.head_sha && (
          <button
            type="button"
            className="primary"
            disabled={merge.isPending}
            aria-label={`Merge ${name}`}
            onClick={() => merge.mutate({ id: watch.id, head: watch.head_sha ?? undefined })}
          >
            Merge
          </button>
        )}
        {watch && watch.merge?.cancellable && (
          <button
            type="button"
            disabled={merge.isPending}
            aria-label={`Cancel the merge of ${name}`}
            onClick={() => merge.mutate({ id: watch.id, cancel: true })}
          >
            Cancel merge
          </button>
        )}
        {watch && watch.state === "parked" && (
          <button
            type="button"
            disabled={act.isPending}
            aria-label={`Re-watch ${name}`}
            onClick={() => act.mutate({ id: watch.id, verb: "rewatch" })}
          >
            Re-watch
          </button>
        )}
        {live && (
          <button
            type="button"
            disabled={act.isPending || stopping}
            aria-label={`Stop watching ${name}`}
            onClick={() => {
              if (stoppingNow.current) return;
              stoppingNow.current = true;
              setStopping(true);
              own(stopWatchWithUndo({
                name,
                id: watch.id,
                send: () => act.mutateAsync({ id: watch.id, verb: "stop" }),
                afterKeepalive: () => {
                  for (const queryKey of [prWatchKeys.all, keys.tasks, keys.home, keys.taskList, keys.boards]) // Pair Task 17
                    void client.invalidateQueries({ queryKey });
                },
                reset: () => {
                  stoppingNow.current = false;
                  setStopping(false);
                },
              }));
            }}
          >
            Stop
          </button>
        )}
        {/* 072 */}
        {live && watch.e2e && (
          <button
            type="button"
            disabled={act.isPending || !watch.e2e.can_start}
            title={watch.e2e.why_not ?? "Walk the PR in a browser on a fresh app database"}
            aria-label={`E2E ${name}`}
            onClick={() => act.mutate({ id: watch.id, verb: "e2e" })}
          >
            E2E
          </button>
        )}
        {/* end 072 */}
        {isHttpsUrl(url) && (
          <a className="button" href={url} target="_blank" rel="noreferrer noopener" aria-label={`Open ${name} on GitHub`}>
            Open on GitHub
          </a>
        )}
      </div>
      {act.error && <ErrorNotice error={act.error} />}
      {merge.error && <ErrorNotice error={merge.error} />}
    </div>
  );
}
