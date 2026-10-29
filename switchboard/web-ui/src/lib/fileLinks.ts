/** workspace Task 4: `path:line[:col]` and `path#Lline` references in agent
 * text (spec 2026-10-28-workspace-ui §4), and the workspace link that opens
 * one in its worktree's file view.
 *
 * Only paths that look relative to the worktree count: never an absolute,
 * home or drive path, never one with a `.` or `..` segment, never the path
 * part of a URL or of `user@host` (the match may not start right after
 * `/`, `:`, `@`, `~`, `\` or a word character). A bare name with no
 * directory counts only with a common source extension, so `example.com:443`
 * stays text. The server resolves the path again under the worktree and
 * refuses an escape: this only decides what looks like a link. */

export interface FileRef {
  start: number;
  end: number;
  path: string;
  line: number;
  col: number | null;
}

const REF =
  /(?<![\w./:@~\\-])((?:[\w.-]+\/)*[\w-][\w.-]*\.([A-Za-z][A-Za-z0-9]*))(?::(\d{1,7})(?::(\d{1,5}))?|#L(\d{1,7}))(?![\w])/g;

// A name with no directory needs one of these to be taken for a file.
const SOURCE_EXT = new Set([
  "c", "cc", "cfg", "conf", "cpp", "cs", "css", "go", "h", "hpp", "html",
  "ini", "java", "js", "json", "jsx", "kt", "lock", "md", "mjs", "php", "py",
  "rb", "rs", "scss", "sh", "sql", "svelte", "swift", "toml", "ts", "tsx",
  "txt", "vue", "xml", "yaml", "yml",
]);

export function findFileRefs(text: string): FileRef[] {
  const out: FileRef[] = [];
  for (const m of text.matchAll(REF)) {
    const path = m[1] ?? "";
    const ext = (m[2] ?? "").toLowerCase();
    const line = Number(m[3] ?? m[5]);
    const segments = path.split("/");
    if (segments.some((s) => s === "." || s === "..")) continue;
    if (segments.length === 1 && !SOURCE_EXT.has(ext)) continue;
    if (!Number.isInteger(line) || line < 1) continue;
    const at = m.index ?? 0;
    out.push({
      start: at,
      end: at + m[0].length,
      path,
      line,
      col: m[4] !== undefined ? Number(m[4]) : null,
    });
  }
  return out;
}

/** The workspace file view of `ref` in the worktree `task` (a task id, or
 * `main:<repo>`). */
export function fileHref(task: string, ref: Pick<FileRef, "path" | "line" | "col">): string {
  return `/workspace/w/${encodeURIComponent(task)}?file=${encodeURIComponent(ref.path)}&line=${ref.line}`;
}
