// repolish Task 11: what the run changed, folder by folder.
import type { Files } from "../api/types";

type File = Files["files"][number];
const TOP = "top level";

function folderOf(path: string): string {
  const i = path.indexOf("/");
  return i < 0 ? TOP : path.slice(0, i);
}

function basename(path: string): string {
  return path.slice(path.lastIndexOf("/") + 1);
}

function stat(file: File): string {
  if (file.untracked) return "new";
  if (file.added === null || file.deleted === null) return "binary";
  return `+${file.added} −${file.deleted}`;
}

/** "208 files changed — mostly docs (196)"; "mostly" only when one folder
 * holds more than half of the total. */
export function filesHeadline(total: number, groups: [string, File[]][]): string {
  const line = `${total} file${total === 1 ? "" : "s"} changed`;
  const top = groups.reduce<[string, File[]] | null>(
    (best, g) => (!best || g[1].length > best[1].length ? g : best),
    null,
  );
  return top && top[1].length > total / 2 ? `${line} — mostly ${top[0]} (${top[1].length})` : line;
}

export function FilesSummary({ files }: { files: Files }) {
  if (files.error) return <p className="muted">Files unavailable: {files.error}</p>;
  if (files.files.length === 0) return <p className="muted">No changes yet.</p>;
  const byFolder = new Map<string, File[]>();
  for (const f of files.files) {
    const k = folderOf(f.path);
    const list = byFolder.get(k);
    if (list) list.push(f);
    else byFolder.set(k, [f]);
  }
  const groups = [...byFolder].sort((a, b) => b[1].length - a[1].length || a[0].localeCompare(b[0]));
  const hidden = files.total - files.files.length;
  return (
    <div className="files-summary">
      <p>{filesHeadline(files.total, groups)}</p>
      <ul className="files" aria-label="Files changed">
        {groups.map(([folder, list]) => {
          const added = list.reduce((n, f) => n + (f.added ?? 0), 0);
          const deleted = list.reduce((n, f) => n + (f.deleted ?? 0), 0);
          return (
            <li key={folder}>
              {/* One folder: nothing to choose between, so it starts open. */}
              <details open={groups.length === 1}>
                <summary>
                  <span className="files-folder">{folder}</span>
                  <span className="files-count">{list.length}</span>
                  <span className="muted">{`+${added} −${deleted}`}</span>
                </summary>
                <ul>
                  {list.map((f) => (
                    <li key={f.path}>
                      <code title={f.path}>{basename(f.path)}</code>{" "}
                      <span className="muted">{stat(f)}</span>
                    </li>
                  ))}
                </ul>
              </details>
            </li>
          );
        })}
      </ul>
      {hidden > 0 && <p className="muted">and {hidden} more</p>}
    </div>
  );
}
// end repolish Task 11
