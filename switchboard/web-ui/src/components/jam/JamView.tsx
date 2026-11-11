// 047 Task 8 (spec §8, operator 2026-11-03): a stored jam. Its whole stored
// conversation (every run, oldest first; earlier sessions folded), the `❯`
// composer whose next message resumes the stored session, and the Outputs
// panel; on a phone, Chat | Outputs tabs.
import { useEffect, useState } from "react";
import { useJam, useJamAction, useJamSay, type JamOutput } from "../../api/jams";
import type { TreeSession } from "../../api/types";
import { EmptyState } from "../EmptyState";
import { ErrorNotice } from "../Notice";
import { ListSkeleton } from "../Skeleton";
import { StateDot } from "../workspace/StateDot";
import { Transcript } from "../workspace/Transcript";
import { JamComposer } from "./JamComposer";
import { OutputsPanel } from "./OutputsPanel";
import { ActionButton } from "../../lib/useAction"; // 075d

// from 1280px the Outputs panel sits beside the chat (as Workspace's panel)
const BESIDE = "(min-width: 1280px)";
function useBeside(): boolean {
  const read = () => typeof window.matchMedia === "function" && window.matchMedia(BESIDE).matches;
  const [on, setOn] = useState(read);
  useEffect(() => {
    if (typeof window.matchMedia !== "function") return;
    const mql = window.matchMedia(BESIDE);
    const change = () => setOn(mql.matches);
    change();
    mql.addEventListener("change", change);
    return () => mql.removeEventListener("change", change);
  }, []);
  return on;
}

function Earlier({ runId, n }: { runId: string; n: number }) {
  const [open, setOpen] = useState(false);
  return (
    <details className="jam-earlier" onToggle={(e) => setOpen((e.target as HTMLDetailsElement).open)}>
      <summary className="muted small">Earlier session {n}</summary>
      {open && <Transcript runId={runId} task={null} />}
    </details>
  );
}

export function JamView({ jamId, desktop }: { jamId: string; desktop: boolean }) {
  const q = useJam(jamId);
  const say = useJamSay(jamId);
  const archive = useJamAction(jamId, "archive");
  const unarchive = useJamAction(jamId, "unarchive");
  const refresh = useJamAction(jamId, "refresh");
  const [revising, setRevising] = useState<JamOutput | null>(null);
  const [tab, setTab] = useState<"chat" | "outputs">("chat");
  const beside = useBeside();
  if (q.isPending) return <ListSkeleton label="Loading the jam" />;
  if (q.isError)
    return <ErrorNotice error={q.error} title="Could not load the jam" onRetry={() => void q.refetch()} />;
  const d = q.data;
  const j = d.jam;
  const archived = Boolean(j.archived_at);
  const earlier = d.run_ids.slice(0, -1);
  const why = archived
    ? "Archived: unarchive to continue"
    : d.distilling
      ? "Writing a draft…"
      : null;
  const chat = (
    <div className="jam-chat" hidden={!desktop && tab !== "chat"}>
      {earlier.map((r, i) => (
        <Earlier key={r} runId={r} n={i + 1} />
      ))}
      {d.run_id ? (
        <Transcript key={d.run_id} runId={d.run_id} task={null} />
      ) : (
        <EmptyState title="Nothing said yet" body="Your first message starts the jam agent." />
      )}
      {say.isError && <ErrorNotice error={say.error} title="Could not send" />}
      <JamComposer
        placeholder={revising ? `Revise ${revising.title}` : "Message the jam agent"}
        disabled={why}
        busy={say.isPending}
        above={
          revising && (
            <p className="jam-revising">
              revising: {revising.title} v{revising.version}{" "}
              <button type="button" aria-label="Back to chat" onClick={() => setRevising(null)}>
                ✕
              </button>
            </p>
          )
        }
        onSend={async (text) => {
          await say.mutateAsync({ text, revising: revising?.output_id ?? null });
          setRevising(null);
        }}
      />
    </div>
  );
  const outputs = (
    <div className="jam-outputs-wrap" hidden={!desktop && tab !== "outputs"}>
      <OutputsPanel
        jam={d}
        onRevise={(o) => {
          setRevising(o);
          setTab("chat");
        }}
      />
    </div>
  );
  return (
    <section className="jam-main term-surface" aria-label={j.title} /* 048 Task 8 */>
      <header className="jam-head">
        {d.state && <StateDot session={{ state: d.state as TreeSession["state"], quiet_minutes: null }} />}
        <div className="jam-head-text">
          <h1>{j.title}</h1>
          <p className="muted small">
            {j.repo} at <code>{j.base_sha.slice(0, 7)}</code>
            {d.state ? ` · ${d.state}` : ""}
            {archived ? " · archived" : ""}
          </p>
        </div>
        <div className="jam-head-actions">
          {!archived && (
            <button type="button" onClick={() => refresh.mutate()} disabled={refresh.isPending}>
              Refresh to latest main
            </button>
          )}
          {archived ? (
            <ActionButton run={() => unarchive.mutateAsync()}>Unarchive</ActionButton>
          ) : (
            <ActionButton run={() => archive.mutateAsync()}>Archive</ActionButton>
          )}
        </div>
      </header>
      {refresh.isError && <ErrorNotice error={refresh.error} title="Could not refresh" />}
      {!desktop && (
        <div className="ws-segmented" role="tablist" aria-label="Jam view">
          <button type="button" role="tab" aria-selected={tab === "chat"} onClick={() => setTab("chat")}>
            Chat
          </button>
          <button type="button" role="tab" aria-selected={tab === "outputs"} onClick={() => setTab("outputs")}>
            Outputs
          </button>
        </div>
      )}
      <div className="jam-body" data-beside={desktop && beside ? "true" : "false"}>
        {chat}
        {outputs}
      </div>
    </section>
  );
}
