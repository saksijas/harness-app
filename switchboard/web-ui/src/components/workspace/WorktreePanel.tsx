// workspace Task 8 (spec §4, §5): a worktree's panel. Tabs: Changes (the
// task's changed files; one opens its diff, `?diff=<path>` in the URL so
// Back works on a phone), Commits (newest first) and PR (the PR and its
// checks). A repo's main checkout has its latest commits only. Every text
// from git or GitHub is plain text; only an https PR URL is a link.
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useSearchParams } from "react-router";
import { api, unwrap } from "../../api/client";
import { keys } from "../../api/queries";
import type { TreeWorktree, WorktreeDetail } from "../../api/types";
import { isHttpsUrl } from "../PrLink";
import { ErrorNotice } from "../Notice";
import { ListSkeleton } from "../Skeleton";
import { FileDiff } from "./FileDiff";

type Tab = "changes" | "commits" | "pr";

const CHECK_WORD: Record<string, string> = {
  pass: "Passed",
  fail: "Failed",
  cancel: "Cancelled",
  pending: "Running",
  skipping: "Skipped",
};
const SOURCE_NOTE: Record<NonNullable<WorktreeDetail["pr"]>["source"], string> = {
  watch: "The checks as the PR watch last read them.",
  github: "The checks as GitHub reports them (read at most once a minute).",
  none: "The checks can't be read: GitHub isn't set up here.",
};

function useDetail(worktree: TreeWorktree) {
  const main = worktree.kind === "main";
  const alias = worktree.key.replace(/^main:/, "");
  const task = worktree.task_id ?? "";
  return useQuery({
    queryKey: main ? keys.mainDetail(alias) : keys.worktreeDetail(task),
    queryFn: () =>
      unwrap(api.GET("/api/worktrees/detail", { params: { query: main ? { repo: alias } : { task_id: task } } })),
    enabled: main || task !== "",
  });
}

function Changes({ detail, taskId }: { detail: WorktreeDetail; taskId: string }) {
  const [params, setParams] = useSearchParams();
  const open = params.get("diff");
  const pick = (path: string | null) =>
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (path === null) next.delete("diff");
        else next.set("diff", path);
        return next;
      },
      { replace: false },
    );
  if (open !== null)
    return (
      <div className="ws-panel-diff">
        <button type="button" className="ws-panel-back" onClick={() => pick(null)}>
          All changes
        </button>
        <FileDiff taskId={taskId} path={open} />
      </div>
    );
  if (detail.files.length === 0) return <p className="muted">No changes yet.</p>;
  return (
    <>
      <ul className="ws-files" aria-label="Changed files">
        {detail.files.map((f) => (
          <li key={f.path}>
            <button type="button" className="ws-file" onClick={() => pick(f.path)}>
              <span className="ws-file-path">{f.path}</span>
              <span className="ws-file-counts muted small">
                {f.untracked ? "new" : f.added === null ? "binary" : (
                  <>
                    <span className="ws-plus">+{f.added}</span> <span className="ws-minus">−{f.deleted}</span>
                  </>
                )}
              </span>
            </button>
          </li>
        ))}
      </ul>
      {detail.total > detail.files.length && (
        <p className="muted small">
          {detail.total - detail.files.length} more files changed; the first {detail.files.length} are listed.
        </p>
      )}
    </>
  );
}

function Commits({ detail }: { detail: WorktreeDetail }) {
  if (detail.commits.length === 0) return <p className="muted">No commits yet.</p>;
  return (
    <ul className="ws-commits" aria-label="Commits">
      {detail.commits.map((c) => (
        <li key={c.sha}>
          <span className="ws-commit-subject">{c.subject}</span>
          <span className="muted small">
            <code>{c.sha.slice(0, 7)}</code> · {c.author} · {new Date(c.at).toLocaleString()}
          </span>
        </li>
      ))}
    </ul>
  );
}

function Pr({ detail }: { detail: WorktreeDetail }) {
  const pr = detail.pr;
  if (!pr) return <p className="muted">No PR yet.</p>;
  const failing = pr.checks.filter((c) => c.state === "fail" || c.state === "cancel").length;
  const title = `PR #${pr.number}${pr.state ? ` · ${pr.state.toLowerCase()}` : ""}`;
  return (
    <div className="ws-pr">
      <p>
        {isHttpsUrl(pr.url) ? (
          <a href={pr.url} target="_blank" rel="noreferrer noopener">
            {title}
          </a>
        ) : (
          title
        )}
      </p>
      {failing > 0 && <p className="ws-failing small">{failing} failing</p>}
      {pr.checks.length > 0 ? (
        <ul className="ws-checks" aria-label="Checks">
          {pr.checks.map((c, i) => (
            <li key={`${c.name}-${i}`} data-state={c.state}>
              <span className="ws-check-state">{CHECK_WORD[c.state] ?? c.state}</span>
              <span className="ws-check-name">{c.name}</span>
            </li>
          ))}
        </ul>
      ) : (
        <p className="muted small">No checks reported.</p>
      )}
      <p className="muted small">{SOURCE_NOTE[pr.source]}</p>
    </div>
  );
}

export function WorktreePanel({ worktree }: { worktree: TreeWorktree }) {
  const detail = useDetail(worktree);
  const main = worktree.kind === "main";
  const [tab, setTab] = useState<Tab>(main ? "commits" : "changes");
  const d = detail.data;
  if (detail.isError)
    return <ErrorNotice error={detail.error} title="Could not read the worktree" onRetry={() => void detail.refetch()} />;
  if (!d) return <ListSkeleton rows={3} label="Reading the worktree" />;
  const tabs: { id: Tab; label: string; count?: number }[] = [
    ...(main ? [] : [{ id: "changes" as const, label: "Changes", count: d.total }]),
    { id: "commits", label: "Commits", count: d.commits.length },
    ...(main ? [] : [{ id: "pr" as const, label: "PR" }]),
  ];
  return (
    <div className="ws-panel">
      <p className="ws-panel-branch muted small">
        {[d.branch, d.ahead !== null && d.behind !== null ? `↑${d.ahead} ↓${d.behind}` : null, d.base ? `from ${d.base}` : null]
          .filter(Boolean)
          .join(" · ")}
      </p>
      {d.error && <ErrorNotice error={new Error(d.error)} tone="info" />}
      <div className="ws-tabs" role="tablist" aria-label="Worktree">
        {tabs.map((t) => (
          <button
            key={t.id}
            type="button"
            role="tab"
            id={`ws-tab-${t.id}`}
            aria-selected={tab === t.id}
            aria-controls={`ws-tabpanel-${t.id}`}
            onClick={() => setTab(t.id)}
          >
            {t.label}
            {t.count !== undefined && <span className="ws-tab-count"> {t.count}</span>}
          </button>
        ))}
      </div>
      <div role="tabpanel" id={`ws-tabpanel-${tab}`} aria-labelledby={`ws-tab-${tab}`} className="ws-tabpanel">
        {tab === "changes" && worktree.task_id && <Changes detail={d} taskId={worktree.task_id} />}
        {tab === "commits" && <Commits detail={d} />}
        {tab === "pr" && <Pr detail={d} />}
      </div>
    </div>
  );
}
