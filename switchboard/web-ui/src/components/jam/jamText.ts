// 047 Task 8 (spec 2026-11-03-jam-design §8): the jam UI's pure pieces.

export interface ChipLike {
  kind: string;
  version: number;
  status: string;
  unformatted: boolean;
}

/** "spec v3", "spec v3 · PR", "note v1 · sent", "note v1 · could not format". */
export function chipText(o: ChipLike): string {
  const head = `${o.kind} v${o.version}`;
  if (o.unformatted) return `${head} · could not format`;
  if (o.status === "published") return `${head} · PR`;
  if (o.status === "sent") return `${head} · sent`;
  return head;
}

export type DiffLine = { kind: "same" | "add" | "del"; text: string };

/** A line diff of `a` to `b` (longest common subsequence). */
export function diffLines(a: string, b: string): DiffLine[] {
  const x = a.split("\n");
  const y = b.split("\n");
  const n = x.length;
  const m = y.length;
  const w = m + 1;
  const lcs = new Int32Array((n + 1) * w); // lcs[i * w + j]: of x[i..], y[j..]
  const at = (i: number, j: number) => lcs[i * w + j] ?? 0;
  for (let i = n - 1; i >= 0; i--)
    for (let j = m - 1; j >= 0; j--)
      lcs[i * w + j] = x[i] === y[j] ? at(i + 1, j + 1) + 1 : Math.max(at(i + 1, j), at(i, j + 1));
  const out: DiffLine[] = [];
  let i = 0;
  let j = 0;
  while (i < n || j < m) {
    const xi = x[i];
    const yj = y[j];
    if (i < n && j < m && xi === yj) {
      out.push({ kind: "same", text: xi ?? "" });
      i++;
      j++;
    } else if (j >= m || (i < n && at(i + 1, j) >= at(i, j + 1))) {
      out.push({ kind: "del", text: xi ?? "" });
      i++;
    } else {
      out.push({ kind: "add", text: yj ?? "" });
      j++;
    }
  }
  return out;
}

export interface JamRowLike {
  jam_id: string;
  repo: string;
  title: string;
  last_line: string;
  archived_at: string | null;
}

/** The sidebar: active jams grouped by repo (repos in the order of their
 * newest jam; `rows` come newest first), archived ones apart, both filtered
 * by `query` over title and last line, any case. */
export function groupJams<T extends JamRowLike>(
  rows: T[],
  query: string,
): { active: { repo: string; jams: T[] }[]; archived: T[] } {
  const q = query.trim().toLowerCase();
  const hit = (r: T) => !q || r.title.toLowerCase().includes(q) || r.last_line.toLowerCase().includes(q);
  const groups = new Map<string, T[]>();
  const archived: T[] = [];
  for (const r of rows) {
    if (!hit(r)) continue;
    if (r.archived_at) {
      archived.push(r);
      continue;
    }
    const list = groups.get(r.repo) ?? [];
    list.push(r);
    groups.set(r.repo, list);
  }
  return { active: [...groups].map(([repo, jams]) => ({ repo, jams })), archived };
}
