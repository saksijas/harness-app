// 086 T3 (spec §3, R18): one file's diff, unified or split. Line numbers in
// tabular numbers, added and removed lines on the success and danger tints,
// and long lines scroll inside the diff block, never the page. The split is
// built in the client (lib/splitDiff), bounded like the unified lines.
import { useMemo } from "react";
import type { Diff, DiffLine } from "../lib/diff";
import { splitDiff } from "../lib/splitDiff";

export type DiffMode = "unified" | "split";

const no = (n: number | null) => (n === null ? "" : String(n));
const op = (l: DiffLine) => (l.op === " " ? " " : l.op);

export function DiffView({ diff, mode, label }: { diff: Diff; mode: DiffMode; label: string }) {
  const split = useMemo(() => (mode === "split" ? splitDiff(diff) : null), [diff, mode]);
  const capped = split ? split.capped : diff.capped;
  return (
    <>
      <div className="diff-view" role="region" aria-label={label} tabIndex={0} data-mode={mode}>
        <table className="diff-table">
          <tbody>
            {split
              ? split.rows.map((r, n) =>
                  r.kind === "hunk" ? (
                    <tr key={n} data-op="@">
                      <td colSpan={4} className="diff-code">
                        {r.text}
                      </td>
                    </tr>
                  ) : (
                    <tr key={n}>
                      <td className="diff-no" data-op={r.left?.op}>
                        {no(r.left?.old ?? null)}
                      </td>
                      <td className="diff-code" data-op={r.left?.op} data-empty={!r.left || undefined}>
                        {r.left && `${op(r.left)} ${r.left.text}`}
                      </td>
                      <td className="diff-no" data-op={r.right?.op}>
                        {no(r.right?.new ?? null)}
                      </td>
                      <td className="diff-code" data-op={r.right?.op} data-empty={!r.right || undefined}>
                        {r.right && `${op(r.right)} ${r.right.text}`}
                      </td>
                    </tr>
                  ),
                )
              : diff.lines.map((l, n) =>
                  l.op === "@" ? (
                    <tr key={n} data-op="@">
                      <td colSpan={3} className="diff-code">
                        {l.text}
                      </td>
                    </tr>
                  ) : (
                    <tr key={n} data-op={l.op}>
                      <td className="diff-no">{no(l.old)}</td>
                      <td className="diff-no">{no(l.new)}</td>
                      <td className="diff-code">{`${op(l)} ${l.text}`}</td>
                    </tr>
                  ),
                )}
          </tbody>
        </table>
      </div>
      {capped && <p className="muted small">The diff is long; only its first lines are shown.</p>}
    </>
  );
}
