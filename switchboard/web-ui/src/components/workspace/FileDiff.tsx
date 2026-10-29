// workspace Task 8 (spec §4, §5): one changed file's diff (GET
// /worktrees/diff), numbered, as written: long lines scroll sideways inside
// the diff, never the page, until "Wrap lines" is on. A binary file and a
// diff cut at 1 MB say so.
import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { Link } from "react-router"; // workspace Task 9
import { fileHref } from "../../lib/fileLinks"; // workspace Task 9
import { api, unwrap } from "../../api/client";
import { keys } from "../../api/queries";
import { parseUnified } from "../../lib/diff";
import { sizeText } from "../../lib/transcript";
import { ErrorNotice } from "../Notice";
import { ListSkeleton } from "../Skeleton";

export function FileDiff({ taskId, path }: { taskId: string; path: string }) {
  const [wrap, setWrap] = useState(false);
  const got = useQuery({
    queryKey: keys.fileDiff(taskId, path),
    queryFn: () => unwrap(api.GET("/api/worktrees/diff", { params: { query: { task_id: taskId, path } } })),
  });
  const parsed = useMemo(() => (got.data ? parseUnified(got.data.diff) : null), [got.data]);
  if (got.isError) return <ErrorNotice error={got.error} title="Could not load the diff" onRetry={() => void got.refetch()} />;
  if (!got.data || !parsed) return <ListSkeleton rows={4} label="Loading the diff" />;
  const d = got.data;
  return (
    <figure className="ws-file-diff">
      <figcaption className="ws-file-diff-head">
        <span className="ws-edit-path">{path}</span>
        {!d.binary && (
          <span className="muted small">
            <span aria-label={`${parsed.added} added`}>+{parsed.added}</span>{" "}
            <span aria-label={`${parsed.removed} removed`}>−{parsed.removed}</span>
          </span>
        )}
        {!d.binary && (
          <button type="button" aria-pressed={wrap} onClick={() => setWrap((w) => !w)}>
            Wrap lines
          </button>
        )}
      </figcaption>
      {d.binary ? (
        <p className="muted">A binary file: there is no text diff.</p>
      ) : (
        <pre className="ws-diff ws-diff-file" tabIndex={0} aria-label={`Diff of ${path}`} data-wrap={wrap}>
          {parsed.lines.map((line, n) => (
            <span key={n} className="ws-diff-line" data-op={line.op}>
              {/* workspace Task 9: a line of the new file links to its file view */}
              {(line.op === "+" || line.op === " ") && line.new !== null ? (
                <Link
                  className="ws-diff-no"
                  to={fileHref(taskId, { path, line: line.new, col: null })}
                  aria-label={`Line ${line.new} of ${path}`}
                >
                  {line.new}
                </Link>
              ) : (
                <span className="ws-diff-no" aria-hidden="true">
                  {line.op === "@" ? "" : ((line.op === "-" ? line.old : line.new) ?? "")}
                </span>
              )}
              <span className="ws-diff-op" aria-hidden="true">
                {line.op === "@" ? "" : line.op}
              </span>
              {line.text}
              {"\n"}
            </span>
          ))}
        </pre>
      )}
      {d.truncated && <p className="muted small">The diff is {sizeText(d.bytes)}; the first 1 MB is shown.</p>}
    </figure>
  );
}
