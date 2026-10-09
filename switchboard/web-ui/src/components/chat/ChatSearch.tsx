import { useMemo } from "react";
import { type Searchable, searchEntries } from "../../lib/chatSearch";
import { clock, dayKey } from "../../lib/chatTime";

/** Search over the messages that are loaded (not the whole history). A tap on
 * a result jumps to it in context. Text only: the snippet is React text and
 * the match sits in a <mark>. */
export function ChatSearch({
  entries,
  query,
  onQuery,
  onPick,
  canLoadOlder,
}: {
  entries: Searchable[];
  query: string;
  onQuery: (query: string) => void;
  onPick: (key: string, at: string) => void;
  canLoadOlder: boolean;
}) {
  const hits = useMemo(() => searchEntries(entries, query), [entries, query]);
  const count = entries.filter((e) => e.sender !== "card").length;
  return (
    <div className="chat-search" role="search">
      <input
        type="search"
        aria-label="Search messages"
        placeholder="Search messages"
        value={query}
        autoFocus
        onChange={(event) => onQuery(event.target.value)}
      />
      <p className="muted small">
        Searches the {count} loaded messages only{canLoadOlder ? "; use Load older to reach earlier ones" : ""}.
      </p>
      {query.trim() !== "" && (
        <p className="small" aria-live="polite">
          {hits.length === 0 ? "No matches." : `${hits.length} ${hits.length === 1 ? "match" : "matches"}.`}
        </p>
      )}
      {hits.length > 0 && (
        <ul aria-label="Search results">
          {hits.map((hit) => (
            <li key={hit.key}>
              <button type="button" onClick={() => onPick(hit.key, hit.at)}>
                <span>
                  <span className="muted small">
                    {hit.sender === "mine" ? "You" : hit.sender === "notice" ? "Notice" : "Orchestrator"} · {dayKey(hit.at)} {clock(hit.at)}
                  </span>
                  <br />
                  {hit.before}
                  <mark>{hit.match}</mark>
                  {hit.after}
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
