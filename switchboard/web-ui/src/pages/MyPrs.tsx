// 090 Task 7: My PRs (`/my-prs`). The operator's open PRs on the configured
// repo in review buckets (Changes requested, Review needed, Approved, No review
// yet, Draft), read from a snapshot: "As of 3 min ago · Refresh". A PR in
// Changes requested has Run; one in Review needed has Ping. While the first
// read runs the page says so (never "No open PRs" before the read is done); a
// 404 means `my_prs.repo` is not set.
import { ApiError } from "../api/client";
import {
  BUCKETS,
  type PrCard as Card,
  pingOffReason,
  READING_PEOPLE,
  useMyPrs,
  useMyPrsPeople,
  useMyPrsRefresh,
} from "../api/myPrs";
import { PrCard } from "../components/my-prs/PrCard";
import { EmptyState } from "../components/EmptyState";
import { Button } from "../components/ui";
import { ErrorNotice, Notice } from "../components/Notice";
import { PageHeader } from "../components/PageHeader";
import { ListSkeleton } from "../components/Skeleton";
import { SnapshotStatus } from "../components/SnapshotStatus";

export function MyPrs() {
  const view = useMyPrs();
  const refresh = useMyPrsRefresh();
  const data = view.data;
  const needPing = Boolean(data?.rows.some((r) => r.bucket === "review_needed"));
  const people = useMyPrsPeople(needPing);
  const off = view.error instanceof ApiError && view.error.status === 404;
  const pingOff =
    pingOffReason(people.data) ??
    (people.isError ? "Ping is off. Slack people could not be read." : people.isPending ? READING_PEOPLE : null);
  const warn = pingOff !== null && pingOff !== READING_PEOPLE; // 090 final fix: reading is info

  const rows = data?.rows ?? [];
  const reading = view.isPending || Boolean(data?.refreshing && rows.length === 0);
  const tally = BUCKETS.filter((b) => b.key !== "no_review" || (data?.tally.no_review ?? 0) > 0)
    .map((b) => `${b.label.toLowerCase()} ${data?.tally[b.key] ?? 0}`)
    .join(" · ");

  return (
    <div className="my-prs-page">
      <PageHeader title="My PRs" />
      {data && <p className="my-prs-repo muted small">{data.repo}</p>}
      {off ? (
        <EmptyState
          size="page"
          title="My PRs is off"
          body="Set my_prs.repo in the config to list your open PRs here."
        />
      ) : (
        <>
          {view.isError && <ErrorNotice error={view.error} onRetry={() => void view.refetch()} />}
          {data && (
            <>
              <SnapshotStatus
                asOf={data.as_of}
                refreshing={data.refreshing}
                refreshError={data.refresh_error}
                busy={refresh.isPending}
                onRefresh={() => refresh.mutate()}
              />
              {!reading && (
                <p className="my-prs-tally small">
                  <span className="my-prs-num">{rows.length} open</span>
                  {rows.length > 0 && ` · ${tally}`}
                </p>
              )}
            </>
          )}
          {refresh.isError && <ErrorNotice error={refresh.error} prefix="Could not refresh. " />}
          {reading && !view.isError && <ListSkeleton rows={4} label="Reading your PRs" />}
          {data && !reading && rows.length === 0 && (
            <EmptyState
              title="No open PRs"
              body={`You have no open PRs on ${data.repo}.`}
              action={
                <Button onClick={() => refresh.mutate()}>Refresh</Button>
              }
            />
          )}
          {BUCKETS.map(({ key, label }) => {
            const inBucket: Card[] = rows.filter((r) => r.bucket === key);
            if (inBucket.length === 0) return null;
            return (
              <section key={key} className="my-prs-bucket" aria-labelledby={`my-prs-${key}`}>
                <h2 id={`my-prs-${key}`}>
                  {label} <span className="muted my-prs-num">{inBucket.length}</span>
                </h2>
                {key === "review_needed" && pingOff && <Notice tone={warn ? "warning" : "info"}>{pingOff}</Notice>}
                <ul className="my-prs-list">
                  {inBucket.map((c) => (
                    <li key={c.number}>
                      <PrCard card={c} pingOff={pingOff} />
                    </li>
                  ))}
                </ul>
              </section>
            );
          })}
        </>
      )}
    </div>
  );
}
