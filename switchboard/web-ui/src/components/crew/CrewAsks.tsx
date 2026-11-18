// 088 T10 (spec §3, §6): the Crew desk's Asks tab. The stored `crew needs`
// snapshot in five groups (Needs you, Past due, Open, Alarms, Decided without
// you), its age and Refresh, the next sitting, the person picker, and a bulk
// Apply defaults bar for picked T1 asks (a T2 ask has no checkbox). Rulings
// and approvals run as jobs; a ruling confirms with a toast ("Slack not
// posted" carries Retry Slack), a refusal stays on its card in crew's words.
import { useState } from "react";
import { useSearchParams } from "react-router";
import { toast } from "sonner";
import {
  GROUPS,
  askTitle,
  sittingText,
  useApproveVerdict,
  useBulkDefaults,
  useCrewInbox,
  useCrewRefresh,
  useRule,
  useSkip,
  type CrewAsk,
  type RuleIn,
} from "../../api/crewDesk";
import { fullStamp } from "../../lib/chatTime";
import { useHashScroll } from "../../lib/useHashScroll"; // 089
import { ErrorNotice, Notice } from "../Notice";
import { ListSkeleton } from "../Skeleton";
import { SnapshotStatus } from "../SnapshotStatus";
import { StickyActionBar } from "../StickyActionBar";
import { Badge, Button, EmptyState } from "../ui";
import { CrewAskCard } from "./CrewAskCard";
import { CrewPersonPicker } from "./CrewPersonPicker";
import { CrewVerdictDialog } from "./CrewVerdictDialog";

const SLACK_POSTED = "Ruled on Linear and posted to #slop.";
const SLACK_NOT_POSTED = "Ruled on Linear. Slack not posted.";

export function CrewAsks() {
  const [search, setSearch] = useSearchParams();
  const asked = search.get("person") ?? undefined;
  const inbox = useCrewInbox(asked);
  useHashScroll(!!inbox.data); // 089: a "Needs attention" row opens its group
  const rule = useRule();
  const bulk = useBulkDefaults();
  const skip = useSkip();
  const refresh = useCrewRefresh();
  const approve = useApproveVerdict();
  const [busy, setBusy] = useState<Set<string>>(new Set());
  const [errors, setErrors] = useState<Record<string, unknown>>({});
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [verdictOf, setVerdictOf] = useState<CrewAsk | null>(null);
  const [pageError, setPageError] = useState<unknown>(null);

  const mark = (id: string, on: boolean) =>
    setBusy((b) => {
      const next = new Set(b);
      if (on) next.add(id);
      else next.delete(id);
      return next;
    });
  const fail = (id: string, error: unknown) => setErrors((e) => ({ ...e, [id]: error }));

  /** True once ruled (a refusal or a failed call stays on the card). */
  async function ruleOn(id: string, body: RuleIn, retryAnswer: string): Promise<boolean> {
    mark(id, true);
    fail(id, null);
    try {
      const r = await rule.mutateAsync(body);
      if (r.reason) {
        fail(id, r.reason);
        return false;
      }
      if (r.slack) toast.success(SLACK_POSTED);
      else
        toast(SLACK_NOT_POSTED, {
          duration: Infinity, // the retry stays until it is used or closed
          closeButton: true,
          // The same ruling again: crew's rerun finds it on Linear and posts
          // only the line. Apply default goes as the default's words written
          // out (what the server's "default" becomes anyway): the ask has left
          // the snapshot, so "default" would find nothing to apply.
          action: { label: "Retry Slack", onClick: () => void retrySlack(body, retryAnswer) },
        });
      return true;
    } catch (error) {
      fail(id, error);
      return false;
    } finally {
      mark(id, false);
    }
  }

  async function retrySlack(body: RuleIn, answer: string) {
    setPageError(null);
    try {
      const r = await rule.mutateAsync({ ...body, how: "in-writing", answer });
      if (r.reason) setPageError(r.reason);
      else if (r.slack) toast.success(SLACK_POSTED);
      else setPageError("Slack still not posted.");
    } catch (error) {
      setPageError(error);
    }
  }

  async function applyPicked() {
    const ids = [...picked];
    setPageError(null);
    try {
      const results = await bulk.mutateAsync(ids);
      setPicked(new Set());
      const done = results.filter((r) => r.status === "done" && !r.result?.reason).length;
      if (done) toast.success(done === 1 ? "Applied 1 default." : `Applied ${done} defaults.`);
      // each refusal stays on its own card, as a single ruling's does
      for (const r of results)
        if (r.status !== "done" || r.result?.reason) fail(r.ask_id, r.result?.reason ?? r.error ?? "Not ruled.");
    } catch (error) {
      setPageError(error);
    }
  }

  async function approveVerdict(a: CrewAsk) {
    const v = a.verdict;
    if (!v) return;
    const id = a.ask_id ?? a.issue ?? a.subject ?? `pr:${v.pr}`;
    mark(id, true);
    fail(id, null);
    try {
      const r = await approve.mutateAsync({ pr: v.pr, cls: v.cls, seen_sha: v.sha });
      if (r.ok) toast.success("Verdict approved on GitHub.");
      else fail(id, r.reason ?? "Not approved.");
    } catch (error) {
      fail(id, error);
    } finally {
      mark(id, false);
    }
  }

  async function skipAsk(id: string) {
    mark(id, true);
    fail(id, null);
    try {
      await skip.mutateAsync(id);
      toast.success("Skipped until it changes.");
    } catch (error) {
      fail(id, error);
    } finally {
      mark(id, false);
    }
  }

  if (inbox.isPending) return <ListSkeleton label="Loading crew asks" />;
  if (inbox.isError && !inbox.data)
    return <ErrorNotice error={inbox.error} title="Could not load crew asks." onRetry={() => void inbox.refetch()} />;
  const data = inbox.data!;
  const mine = data.mine;
  const listOf = (k: (typeof GROUPS)[number]["key"]) => data.groups[k] ?? [];
  const total = GROUPS.reduce((n, g) => n + listOf(g.key).length, 0);
  const pickable = (a: CrewAsk) => mine && !!(a.ask_id ?? a.issue ?? a.subject) && (a.actions as string[]).includes("default");
  return (
    <div className="crew-asks">
      <div className="crew-asks-head">
        <SnapshotStatus asOf={data.as_of} refreshing={data.refreshing} busy={refresh.isPending} onRefresh={() => refresh.mutate()} />
        {data.next_sitting && (
          <p className="muted small crew-num" title={fullStamp(data.next_sitting)}>
            Next sitting {sittingText(data.next_sitting)}
          </p>
        )}
        <CrewPersonPicker people={data.people} person={data.person} onChange={(p) => {
            setPicked(new Set());
            setErrors({});
            setSearch(p ? { person: p } : {});
          }}
        />
      </div>
      {data.stale_since && (
        <Notice tone="warning" title="Stale">
          Stale since {fullStamp(data.stale_since)}
          {data.stale_reason ? ` · ${data.stale_reason}` : ""}. Showing the read before it.
        </Notice>
      )}
      {data.unread.length > 0 && <Notice tone="warning">Not read: {data.unread.join("; ")}</Notice>}
      {inbox.isError && <ErrorNotice error={inbox.error} title="Could not load crew asks." onRetry={() => void inbox.refetch()} />}
      {refresh.isError && <ErrorNotice error={refresh.error} title="Could not refresh" />}
      {pageError !== null &&
        (typeof pageError === "string" ? (
          <Notice tone="error" title="Crew refused">
            {pageError}
          </Notice>
        ) : (
          <ErrorNotice error={pageError} title="Could not rule" />
        ))}
      {total === 0 ? (
        <EmptyState
          size="page"
          title={mine ? "Nothing to rule on" : `Nothing for ${data.person}`}
          body="New asks show here after the next read."
          action={
            <Button onClick={() => refresh.mutate()} loading={refresh.isPending}>
              Refresh
            </Button>
          }
        />
      ) : (
        GROUPS.filter((g) => listOf(g.key).length > 0).map((g) => (
          <section key={g.key} className="crew-group" aria-labelledby={`crew-group-${g.key}`}>
            <h2 id={`crew-group-${g.key}`}>
              {g.label} <span className="muted crew-num">{listOf(g.key).length}</span>
            </h2>
            {g.key === "alarms" || g.key === "decided" ? (
              <ul className="crew-lines">
                {listOf(g.key).map((a, i) => (
                  <li key={`${a.issue ?? ""}-${i}`} className="crew-line">
                    {g.key === "alarms" ? <Badge tone="danger">Alarm</Badge> : <Badge tone="success">Decided</Badge>}
                    <span className="crew-line-text">
                      {a.title && <strong>{askTitle(a)} </strong>}
                      <span>{a.question}</span>
                      {!a.title && a.issue && <span className="muted"> ({a.issue})</span>}
                    </span>
                    {a.url && (
                      <a href={a.url} target="_blank" rel="noreferrer noopener" className="small">
                        Open in Linear<span className="sr-only"> (opens in a new tab)</span>
                      </a>
                    )}
                  </li>
                ))}
              </ul>
            ) : (
              <div className="crew-cards">
                {listOf(g.key).map((a, i) => {
                  // crew's ask key (`ask_key`: ask id, else issue, else subject)
                  const id = a.ask_id ?? a.issue ?? a.subject ?? `${g.key}-${i}`;
                  return (
                    <CrewAskCard
                      key={id}
                      ask={a}
                      group={g.key}
                      mine={mine}
                      busy={busy.has(id) || bulk.isPending}
                      error={errors[id]}
                      picked={picked.has(id)}
                      onPick={
                        pickable(a)
                          ? (on) =>
                              setPicked((p) => {
                                const next = new Set(p);
                                if (on) next.add(id);
                                else next.delete(id);
                                return next;
                              })
                          : undefined
                      }
                      onDefault={() => void ruleOn(id, { ask_id: id, answer: a.default ?? "", how: "default" }, a.default ?? "")}
                      onAnswer={(text) => ruleOn(id, { ask_id: id, answer: text, how: "in-writing" }, text)}
                      onSkip={() => void skipAsk(id)}
                      onVerdict={() => setVerdictOf(a)}
                    />
                  );
                })}
              </div>
            )}
          </section>
        ))
      )}
      {mine && picked.size > 0 && (
        <StickyActionBar label="Apply defaults">
          <Button variant="primary" loading={bulk.isPending} onClick={() => void applyPicked()}>
            Apply defaults ({picked.size})
          </Button>
          <Button onClick={() => setPicked(new Set())}>Clear</Button>
        </StickyActionBar>
      )}
      <CrewVerdictDialog ask={verdictOf} onClose={() => setVerdictOf(null)} onConfirm={(a) => void approveVerdict(a)} />
    </div>
  );
}
