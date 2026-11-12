// 086 T3 (spec §3, R18): a unified diff (parseUnified's lines) as side-by-side
// rows. A run of removed lines and the run of added lines right after it pair
// line by line, the shorter side padded with an empty cell; an added run with
// no removed run before it has an empty left side. Context lines sit on both
// sides, a hunk header spans both. Bounded: at most DIFF_MAX_LINES rows.
import { DIFF_MAX_LINES, type Diff, type DiffLine } from "./diff";

export type SplitRow =
  | { kind: "hunk"; text: string }
  | { kind: "pair"; left: DiffLine | null; right: DiffLine | null };

export interface SplitDiff {
  rows: SplitRow[];
  capped: boolean;
}

export function splitDiff(diff: Diff): SplitDiff {
  const rows: SplitRow[] = [];
  const src = diff.lines;
  let capped = diff.capped;
  let i = 0;
  while (i < src.length) {
    if (rows.length >= DIFF_MAX_LINES) {
      capped = true;
      break;
    }
    const line = src[i]!;
    if (line.op === "@") {
      rows.push({ kind: "hunk", text: line.text });
      i += 1;
    } else if (line.op === " ") {
      rows.push({ kind: "pair", left: line, right: line });
      i += 1;
    } else {
      const removed: DiffLine[] = [];
      while (i < src.length && src[i]!.op === "-") removed.push(src[i++]!);
      const added: DiffLine[] = [];
      while (i < src.length && src[i]!.op === "+") added.push(src[i++]!);
      const n = Math.max(removed.length, added.length);
      for (let k = 0; k < n; k++) {
        if (rows.length >= DIFF_MAX_LINES) {
          capped = true;
          break;
        }
        rows.push({ kind: "pair", left: removed[k] ?? null, right: added[k] ?? null });
      }
    }
  }
  return { rows, capped };
}
