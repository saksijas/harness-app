/** Search over the messages that are loaded. Plain, case-insensitive text:
 * neither the query nor the messages are patterns or markup. */

export interface Searchable {
  key: string;
  at: string;
  sender: "mine" | "theirs" | "card" | "notice";
  text?: string;
}

export interface Hit {
  key: string;
  at: string;
  sender: Searchable["sender"];
  /** The text before the match, the match as written, the text after. */
  before: string;
  match: string;
  after: string;
}

const CONTEXT = 40;

export function searchEntries(entries: Searchable[], query: string, limit = 50): Hit[] {
  const needle = query.trim().toLowerCase();
  if (!needle) return [];
  const hits: Hit[] = [];
  for (const e of entries) {
    const text = (e.text ?? "").replace(/\s+/g, " ");
    const at = text.toLowerCase().indexOf(needle);
    if (at < 0) continue;
    const start = Math.max(0, at - CONTEXT);
    const end = Math.min(text.length, at + needle.length + CONTEXT);
    hits.push({
      key: e.key,
      at: e.at,
      sender: e.sender,
      before: (start > 0 ? "…" : "") + text.slice(start, at),
      match: text.slice(at, at + needle.length),
      after: text.slice(at + needle.length, end) + (end < text.length ? "…" : ""),
    });
  }
  return hits.sort((a, b) => (a.at < b.at ? 1 : a.at > b.at ? -1 : 0)).slice(0, limit);
}
