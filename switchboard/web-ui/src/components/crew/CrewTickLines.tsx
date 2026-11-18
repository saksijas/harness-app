// 089 (from 088 T18's Tick log tab): tick lines, newest first, in crew's own
// words: the age, then the line. On the Supervisor tab each line links the
// loop it names; on an agent page the lines are that loop's.
import { Link } from "react-router";
import { agentPath, shortName, type CrewTick } from "../../api/crewDesk";
import { fullStamp, relativeTime } from "../../lib/chatTime";

export function CrewTickLines({
  ticks,
  label,
  person,
  linkLoops = false,
}: {
  ticks: CrewTick[];
  label: string;
  person?: string | null;
  linkLoops?: boolean;
}) {
  return (
    <ul className="crew-lines" aria-label={label}>
      {ticks.map((t, i) => (
        <li key={`${t.at}-${i}`} className="crew-line">
          <time className="muted crew-num crew-tick-at" dateTime={t.at} title={fullStamp(t.at)}>
            {relativeTime(t.at)}
          </time>
          <code className="crew-line-text">{t.line}</code>
          {linkLoops && t.loop && (
            <Link to={agentPath(t.loop)} className="small">
              {shortName(person, t.loop)}
            </Link>
          )}
        </li>
      ))}
    </ul>
  );
}
