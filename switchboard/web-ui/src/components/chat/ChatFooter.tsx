// CLI Chat Task 3: the CLI footer under the prompt (CLI-style Chat spec §3.2).
// One dim monospace line; fields with no data are left out, except the three
// crew counts. On a phone only the counts and "crew ▸" show (.wide-only).
import { useAccounts, usePrWatches } from "../../api/queries";
import { relativeTime } from "../../lib/chatTime";
import { isStale, tightest } from "../CapacityBar";
import { crewCounts, useCrew } from "../Crew";

/** The old pill's words: "1 question needs you", "2 questions need you". */
export const needYou = (n: number) => `${n} ${n === 1 ? "question needs" : "questions need"} you`;

export function ChatFooter({
  off,
  waiting,
  lastReplyAt,
  onNeedYou,
  onCrew,
}: {
  off: boolean;
  waiting: number;
  lastReplyAt: string | null;
  onNeedYou: () => void;
  onCrew: () => void;
}) {
  const counts = crewCounts(useCrew().items);
  // the tightest fresh reading of GET /api/accounts (Home's CapacityStrip rule)
  const capacity = useAccounts().data?.capacity ?? [];
  const left = capacity
    .filter((a) => !a.windows.some(isStale))
    .map(tightest)
    .filter((n): n is number => n !== null);
  const least = left.length > 0 ? Math.min(...left) : null;
  // live watches only; the list is oldest first, so the newest is the last
  const watching = (usePrWatches().data ?? []).filter((w) => w.state === "watching");
  const newest = watching.at(-1);
  const prs = `${watching.length} ${watching.length === 1 ? "PR" : "PRs"} watched`;
  return (
    <div className="chat-footer" role="group" aria-label="Status">
      <span className="wide-only">{off ? "orchestrator off" : "orchestrator on"}</span>
      {least !== null && <span className="wide-only">{least}% left</span>}
      <button type="button" className="foot-link working" onClick={onCrew} aria-label={`${counts.working} working`}>
        ● {counts.working}
        <span className="wide-only"> working</span>
      </button>
      <button
        type="button"
        className="foot-link need"
        onClick={onNeedYou}
        disabled={waiting === 0}
        aria-label={needYou(waiting)}
      >
        ◐ {waiting}
        <span className="wide-only"> need you</span>
      </button>
      <button type="button" className="foot-link" onClick={onCrew} aria-label={`${counts.queued} queued`}>
        ○ {counts.queued}
        <span className="wide-only"> queued</span>
      </button>
      {newest &&
        (/^https:\/\//.test(newest.url) ? (
          <a className="wide-only foot-link" href={newest.url} target="_blank" rel="noreferrer noopener">
            {prs}
          </a>
        ) : (
          <span className="wide-only">{prs}</span>
        ))}
      <span className="foot-spacer" />
      {lastReplyAt && <span className="wide-only">last reply {relativeTime(lastReplyAt)}</span>}
      <button type="button" className="foot-link" onClick={onCrew}>
        crew ▸
      </button>
    </div>
  );
}
// end CLI Chat Task 3
