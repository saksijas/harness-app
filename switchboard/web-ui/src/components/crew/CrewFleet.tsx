// 088 T18 (spec §7): the Crew desk's Fleet tab. crew's `status --fleet`
// read, as stored by the refresh job: every person's loops, grouped by
// person, read-only (the controls are for your own crew, on Loops). Its age,
// and a stale read says since when and why.
import { Link } from "react-router";
import { fleetStateWord, isHardStop, roleWord, useCrewFleet } from "../../api/crewDesk";
import { fullStamp, relativeTime } from "../../lib/chatTime";
import { ErrorNotice, Notice } from "../Notice";
import { ListSkeleton } from "../Skeleton";
import { Badge, EmptyState, Row } from "../ui";

/** crew's roster state: live is working; a stop by an error or the host is danger. */
function tone(state: string, last: string | null | undefined): "working" | "neutral" | "danger" {
  if (state === "live") return "working";
  return state === "stopped" && isHardStop(last) ? "danger" : "neutral";
}

export function CrewFleet() {
  const fleet = useCrewFleet();
  if (fleet.isPending) return <ListSkeleton label="Loading the fleet" />;
  if (fleet.isError && !fleet.data)
    return <ErrorNotice error={fleet.error} title="Could not load the fleet." onRetry={() => void fleet.refetch()} />;
  const data = fleet.data!;
  return (
    <div className="crew-fleet">
      {data.as_of && (
        <p className="muted small" title={fullStamp(data.as_of)}>
          As of {relativeTime(data.as_of)}
          {data.refreshing ? " · Refreshing…" : ""}
        </p>
      )}
      {data.stale_since && (
        <Notice tone="warning" title="Stale">
          Stale since {fullStamp(data.stale_since)}
          {data.stale_reason ? ` · ${data.stale_reason}` : ""}. Showing the read before it.
        </Notice>
      )}
      {data.people.length === 0 ? (
        <EmptyState
          size="page"
          title="No fleet read yet"
          body="The fleet shows here after the next read."
          action={<Link to="/crew/loops">Your loops</Link>}
        />
      ) : (
        data.people.map((p) => (
          <section key={p.person} className="crew-group" aria-labelledby={`crew-fleet-${p.person}`}>
            <h2 id={`crew-fleet-${p.person}`}>
              {p.person} <span className="muted crew-num">{p.loops.length}</span>
            </h2>
            <div className="crew-fleet-rows">
              {p.loops.map((l) => (
                <Row
                  key={l.name}
                  status={<Badge tone={tone(l.state, l.last)}>{fleetStateWord(l.state)}</Badge>}
                  title={l.name}
                  meta={[
                    roleWord(l.role),
                    l.host,
                    l.work,
                    l.last,
                    l.last_at ? relativeTime(l.last_at) : null,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                />
              ))}
            </div>
          </section>
        ))
      )}
    </div>
  );
}
