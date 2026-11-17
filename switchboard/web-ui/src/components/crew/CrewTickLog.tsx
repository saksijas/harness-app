// 088 T18 (spec §7): the Crew desk's Tick log tab. The latest 50 lines crew's
// tick wrote on this host (`agent --tick --apply`), newest first, in crew's
// own words.
import { Link } from "react-router";
import { useCrewTicks } from "../../api/crewDesk";
import { fullStamp, relativeTime } from "../../lib/chatTime";
import { ErrorNotice } from "../Notice";
import { ListSkeleton } from "../Skeleton";
import { EmptyState } from "../ui";

export function CrewTickLog() {
  const ticks = useCrewTicks();
  if (ticks.isPending) return <ListSkeleton label="Loading the tick log" />;
  if (ticks.isError && !ticks.data)
    return <ErrorNotice error={ticks.error} title="Could not load the tick log." onRetry={() => void ticks.refetch()} />;
  const lines = ticks.data ?? [];
  if (lines.length === 0)
    return (
      <EmptyState
        size="page"
        title="No ticks yet"
        body="Lines show here after your crew's tick runs."
        action={<Link to="/crew/loops">Your loops</Link>}
      />
    );
  return (
    <div className="crew-ticks">
      {ticks.isError && <ErrorNotice error={ticks.error} title="Could not load the tick log." onRetry={() => void ticks.refetch()} />}
      <ul className="crew-lines" aria-label="Tick lines">
        {lines.map((t, i) => (
          <li key={`${t.at}-${i}`} className="crew-line">
            <time className="muted crew-num crew-tick-at" dateTime={t.at} title={fullStamp(t.at)}>
              {relativeTime(t.at)}
            </time>
            <code className="crew-line-text">{t.line}</code>
          </li>
        ))}
      </ul>
    </div>
  );
}
