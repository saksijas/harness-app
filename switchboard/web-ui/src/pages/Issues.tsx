// Pair Task 22: Issues, the GitHub issues and PRs of the repos and the Linear
// issues labelled for Switchboard, in one list. A table on a desktop, a list on
// a phone. "Start work" asks the orchestrator in the operator's own words
// ("Start work on <ref>."); the orchestrator then delivers the issue. A row
// that already has a task links it instead. Titles and logins come from other
// people: they are only ever rendered as text.
import { useRef, useState, type KeyboardEvent } from "react";
import { Link, useSearchParams } from "react-router";
import { toast } from "sonner";
import { useConversation, useIssues, useRefreshIssues, useStartWork, type IssueTab } from "../api/queries";
import type { components } from "../api/schema";
import { useIsDesktop } from "../components/AppShell";
import { Badge, Button, EmptyState, type Tone } from "../components/ui"; // 083 T7
import { ErrorNotice, Notice } from "../components/Notice";
import { isHttpsUrl } from "../components/PrLink";
import { ListSkeleton } from "../components/Skeleton";
import { SnapshotStatus } from "../components/SnapshotStatus"; // 083 S2
import { ago } from "../lib/format";
import { plainError } from "../lib/plainError";

type Row = components["schemas"]["IssueRowOut"];

const TABS: { id: IssueTab; label: string }[] = [
  { id: "all", label: "All" },
  { id: "me", label: "Me" },
  { id: "prs", label: "PRs" },
  { id: "issues", label: "Issues" },
];
const TONES: Record<string, Tone> = {
  "Open PR": "working",
  "Needs you": "attention",
  Working: "working",
  Done: "success",
};

function tabOf(value: string | null): IssueTab {
  return TABS.find((t) => t.id === value)?.id ?? "all";
}

function SourceIcon({ row }: { row: Row }) {
  const label =
    row.source === "linear" ? "Linear issue" : row.kind === "pr" ? "GitHub pull request" : "GitHub issue";
  return (
    <svg className="issue-icon" role="img" aria-label={label} width="16" height="16" viewBox="0 0 16 16" fill="none"
      stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
      {row.source === "linear" ? (
        <>
          <circle cx="8" cy="8" r="6" />
          <path d="M3.5 11.5 11.5 3.5M5.5 13l7.5-7.5" />
        </>
      ) : row.kind === "pr" ? (
        <>
          <circle cx="4" cy="3.5" r="1.5" />
          <circle cx="4" cy="12.5" r="1.5" />
          <circle cx="12" cy="12.5" r="1.5" />
          <path d="M4 5v6M12 11V6.5a2 2 0 0 0-2-2H8" />
        </>
      ) : (
        <>
          <circle cx="8" cy="8" r="6" />
          <circle cx="8" cy="8" r="1.5" fill="currentColor" />
        </>
      )}
    </svg>
  );
}

function Title({ row }: { row: Row }) {
  return isHttpsUrl(row.url) ? (
    <a className="issue-title" href={row.url} target="_blank" rel="noreferrer noopener">
      {row.title}
    </a>
  ) : (
    <span className="issue-title">{row.title}</span>
  );
}

function Pills({ row }: { row: Row }) {
  if (row.assignees.length === 0) return <span className="muted">Unassigned</span>;
  return (
    <span className="issue-pills">
      {row.assignees.map((a) => (
        <Badge key={a} tone="neutral">
          {a}
        </Badge>
      ))}
    </span>
  );
}

function Status({ row }: { row: Row }) {
  return (
    <Badge tone={TONES[row.status] ?? "neutral"}>{row.status}</Badge>
  );
}

function Action({
  row,
  asked,
  orchestratorOn,
  onStart,
}: {
  row: Row;
  asked: boolean;
  orchestratorOn: boolean;
  onStart: (ref: string) => void;
}) {
  if (row.kind === "pr") return null; // a pull request is not started from here
  const hint = row.task_id ? "Already has a task" : !orchestratorOn ? "The orchestrator is off" : null;
  const hintId = `hint-${row.ref}`;
  return (
    <span className="issue-action">
      <Button
        variant="secondary"
        disabled={row.task_id !== null || !orchestratorOn || asked}
        aria-describedby={hint ? hintId : undefined}
        onClick={() => onStart(row.ref)}
      >
        {asked && !row.task_id ? "Asked" : "Start work"}
        <span className="sr-only"> on {row.ref}</span>
      </Button>
      {hint && (
        <span id={hintId} className="muted issue-hint">
          {hint}
        </span>
      )}
      {row.task_id && <Link to={`/tasks/${row.task_id}`}>Open task</Link>}
    </span>
  );
}

export function Issues() {
  const [params, setParams] = useSearchParams();
  const tab = tabOf(params.get("tab"));
  const list = useIssues(tab);
  const conversation = useConversation();
  const start = useStartWork();
  const refresh = useRefreshIssues(); // 083 S2
  const desktop = useIsDesktop();
  const [asked, setAsked] = useState<ReadonlySet<string>>(new Set());
  const tabRefs = useRef<(HTMLButtonElement | null)[]>([]);
  // on until the conversation says it is off (no flash of "off" while it loads)
  const orchestratorOn = conversation.data?.orchestrator_on ?? true;

  const choose = (id: IssueTab) => {
    const next = new URLSearchParams(params);
    if (id === "all") next.delete("tab");
    else next.set("tab", id);
    setParams(next, { replace: true });
  };
  const onTabKey = (event: KeyboardEvent, index: number) => {
    const to =
      event.key === "ArrowRight" ? index + 1 : event.key === "ArrowLeft" ? index - 1 : event.key === "Home" ? 0 : event.key === "End" ? TABS.length - 1 : null;
    if (to === null) return;
    event.preventDefault();
    const at = (to + TABS.length) % TABS.length;
    tabRefs.current[at]?.focus();
    choose(TABS[at]!.id);
  };

  const onStart = (ref: string) => {
    setAsked((cur) => new Set(cur).add(ref));
    start.mutate(ref, {
      onSuccess: () => void toast.success(`Asked the orchestrator to start ${ref}`),
      onError: (error) => {
        setAsked((cur) => {
          const next = new Set(cur);
          next.delete(ref);
          return next;
        });
        void toast.error(plainError(error));
      },
    });
  };

  const rows = list.data?.rows ?? [];
  const cell = (row: Row) => (
    <Action row={row} asked={asked.has(row.ref)} orchestratorOn={orchestratorOn} onStart={onStart} />
  );

  return (
    <div className="issues-page">
      <header className="page-head">
        <h1>Issues</h1>
        {/* 083 S2 */}
        {list.data && (
          <SnapshotStatus
            asOf={list.data.as_of}
            refreshing={list.data.refreshing}
            refreshError={list.data.refresh_error}
            busy={refresh.isPending}
            onRefresh={() => refresh.mutate(undefined, { onError: (e) => void toast.error(plainError(e)) })}
          />
        )}
        {/* end 083 */}
      </header>
      <div role="tablist" aria-label="Show" className="issues-tabs">
        {TABS.map((t, i) => (
          <button
            key={t.id}
            ref={(el) => {
              tabRefs.current[i] = el;
            }}
            type="button"
            role="tab"
            id={`issues-tab-${t.id}`}
            aria-selected={tab === t.id}
            aria-controls="issues-panel"
            tabIndex={tab === t.id ? 0 : -1}
            onClick={() => choose(t.id)}
            onKeyDown={(e) => onTabKey(e, i)}
          >
            {t.label}
          </button>
        ))}
      </div>
      {list.data?.problems.map((p) => (
        <Notice key={p} tone="warning">
          {p}
        </Notice>
      ))}
      {/* 083 T7: a failed read keeps the tab; the list it had stays while it retries */}
      {list.isError && list.data && <ErrorNotice error={list.error} onRetry={() => void list.refetch()} />}
      {list.isError && !list.data && (
        <EmptyState
          title="Couldn't load issues."
          body={plainError(list.error)}
          action={<Button onClick={() => void list.refetch()}>Retry</Button>}
        />
      )}
      {/* end 083 */}
      <div role="tabpanel" id="issues-panel" aria-labelledby={`issues-tab-${tab}`}>
        {list.isPending && <ListSkeleton rows={4} />}
        {list.isSuccess && rows.length === 0 && !(!list.data.as_of && (list.data.refreshing || list.data.refresh_error)) && <EmptyState title="Nothing here." body="Nothing open matches this tab." />}
        {rows.length > 0 && desktop && (
          <table className="issues-table">
            <thead>
              <tr>
                <th scope="col">Issue</th>
                <th scope="col">Title</th>
                <th scope="col">Assignee</th>
                <th scope="col">Status</th>
                <th scope="col">Updated</th>
                <th scope="col">
                  <span className="sr-only">Action</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr key={row.ref}>
                  <td className="issue-ref">
                    <SourceIcon row={row} /> <code>{row.ref.replace(/^(github|linear):/, "")}</code>
                  </td>
                  <td>
                    <Title row={row} />
                  </td>
                  <td>
                    <Pills row={row} />
                  </td>
                  <td>
                    <Status row={row} />
                  </td>
                  <td className="muted">{ago(row.updated_at)}</td>
                  <td>{cell(row)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {rows.length > 0 && !desktop && (
          <ul className="issues-list">
            {rows.map((row) => (
              <li key={row.ref} className="issue-row">
                <div className="issue-head">
                  <SourceIcon row={row} />
                  <code>{row.ref.replace(/^(github|linear):/, "")}</code>
                  <Status row={row} />
                  <span className="muted issue-age">{ago(row.updated_at)}</span>
                </div>
                <Title row={row} />
                <Pills row={row} />
                {cell(row)}
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}
