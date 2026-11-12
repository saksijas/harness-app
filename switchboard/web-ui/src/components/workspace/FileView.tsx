// workspace Task 9 (spec §4, §5): the target of a file:line link. A window
// of the file (GET /worktrees/file: ±200 lines, redacted), numbered from
// where it starts, the asked line marked and brought to the middle of the
// view. Text only; long lines scroll sideways inside the view. A file the
// server will not show (a symlink, a hard link, binary) says why.
import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { api, unwrap } from "../../api/client";
import { keys } from "../../api/queries";
import { ErrorNotice } from "../Notice";
import { ListSkeleton } from "../Skeleton";

export function FileView({ taskId, path, line }: { taskId: string; path: string; line: number | null }) {
  const got = useQuery({
    queryKey: keys.fileView(taskId, path, line),
    queryFn: () =>
      unwrap(
        api.GET("/api/worktrees/file", {
          params: { query: line === null ? { task_id: taskId, path } : { task_id: taskId, path, line } },
        }),
      ),
    retry: false,
  });
  const current = useRef<HTMLSpanElement>(null);
  useEffect(() => {
    if (got.data && typeof current.current?.scrollIntoView === "function")
      current.current.scrollIntoView({ block: "center" });
  }, [got.data]);
  if (got.isError) return <ErrorNotice error={got.error} title={`Could not show ${path}`} onRetry={() => void got.refetch() /* 083 T6 */} />;
  if (!got.data) return <ListSkeleton rows={6} label="Loading the file" />;
  const f = got.data;
  const lines = f.text === "" ? [] : f.text.split("\n");
  const last = f.start_line + lines.length - 1;
  return (
    <figure className="ws-file-view">
      <figcaption className="ws-file-diff-head">
        <span className="ws-edit-path">{path}</span>
        <span className="muted small">
          {lines.length === 0 ? "An empty file" : `Lines ${f.start_line}–${last} of ${f.total_lines}`}
        </span>
      </figcaption>
      <pre className="ws-diff ws-diff-file ws-file-text" tabIndex={0} aria-label={path}>
        {lines.map((text, i) => {
          const n = f.start_line + i;
          const here = n === f.line;
          return (
            <span
              key={n}
              ref={here ? current : undefined}
              className="ws-diff-line"
              data-line={n}
              aria-current={here ? "true" : undefined}
            >
              <span className="ws-diff-no" aria-hidden="true">
                {n}
              </span>
              {text}
              {"\n"}
            </span>
          );
        })}
      </pre>
    </figure>
  );
}
