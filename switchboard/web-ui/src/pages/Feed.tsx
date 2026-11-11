// Pair Task 21 (Look L3): the Feed at /feed. One stream threaded by task:
// a turn finished, waiting on you (after a minute), a worktree created, a PR
// opened or merged. Running threads are pinned in "Running" above the stream
// whatever their age; the stream is newest first, with "Older" pages.
import { useFeed } from "../api/queries";
import { EmptyState } from "../components/EmptyState";
import { FeedThread } from "../components/FeedThread";
import { ErrorNotice } from "../components/Notice";
import { VirtualList } from "../components/VirtualList"; // 083 F1/T3
import { ListSkeleton } from "../components/Skeleton";

export function Feed() {
  const feed = useFeed();
  const pages = feed.data?.pages ?? [];
  const pinned = pages[0]?.pinned ?? [];
  const threads = pages.flatMap((p) => p.threads);
  const unread = pages[0]?.unread ?? 0;
  return (
    <section className="feed-page">
      <header className="page-header">
        <div className="page-title-row">
          <h1>Feed</h1>
        </div>
        {unread > 0 && <p className="muted">{unread} unread</p>}
      </header>
      {feed.isError && <ErrorNotice error={feed.error} title="Could not load the feed" onRetry={() => void feed.refetch()} />}
      {feed.isPending && <ListSkeleton />}
      {feed.data && pinned.length === 0 && threads.length === 0 && (
        <EmptyState size="page" title="Nothing yet" body="Finished turns, waits, worktrees and PRs show up here, by task." />
      )}
      {pinned.length > 0 && (
        <section aria-labelledby="feed-running" className="feed-group">
          <h2 id="feed-running">Running</h2>
          <ul className="feed-threads">
            {pinned.map((t) => (
              <FeedThread key={t.task_id} thread={t} />
            ))}
          </ul>
        </section>
      )}
      {threads.length > 0 && (
        <section aria-labelledby="feed-stream" className="feed-group">
          <h2 id="feed-stream">Latest</h2>
          <VirtualList className="feed-threads" items={threads} estimate={96} render={(t) => <FeedThread key={t.task_id} thread={t} />} />{/* 083 F1/T3 */}
          {feed.hasNextPage && (
            <button type="button" disabled={feed.isFetchingNextPage} onClick={() => void feed.fetchNextPage()}>
              Older
            </button>
          )}
        </section>
      )}
    </section>
  );
}
