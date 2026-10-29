// workspace Task 6 (spec §4): a tool call's file edits as diffs: Edit and
// MultiEdit old → new, Write as all added, Codex's unified diffs. Text only;
// a long line scrolls inside the diff, never the page.
import type { FileEdit } from "../../lib/diff";

export function EditDiff({ edits }: { edits: FileEdit[] }) {
  return (
    <div className="ws-edits">
      {edits.map((edit, i) => (
        <figure key={i} className="ws-edit">
          <figcaption className="ws-edit-head">
            <span className="ws-edit-path">{edit.path || "a file"}</span>
            <span className="muted small">
              {" "}
              <span aria-label={`${edit.diff.added} added`}>+{edit.diff.added}</span>{" "}
              <span aria-label={`${edit.diff.removed} removed`}>−{edit.diff.removed}</span>
            </span>
          </figcaption>
          <pre className="ws-diff" tabIndex={0} aria-label={`Diff of ${edit.path || "a file"}`}>
            {edit.diff.lines.map((line, n) => (
              <span key={n} className="ws-diff-line" data-op={line.op}>
                <span className="ws-diff-no" aria-hidden="true">
                  {line.op === "@" ? "" : (line.op === "+" ? line.new : line.old) ?? ""}
                </span>
                <span className="ws-diff-op" aria-hidden="true">
                  {line.op === "@" ? "" : line.op}
                </span>
                {line.text}
                {"\n"}
              </span>
            ))}
          </pre>
          {edit.diff.capped && <p className="muted small">This diff was too long to show whole; its start is shown.</p>}
        </figure>
      ))}
    </div>
  );
}
