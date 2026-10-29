// workspace Task 5 (spec 2026-10-28-workspace-ui §4, §5): the Workspace place.
// The selection is in the URL (/workspace, /workspace/s/:runId,
// /workspace/w/:key), so a link to a session works on a phone. A desktop
// shows the tree beside the open session or worktree; a phone shows one
// screen at a time with a way back. The session header and the worktree
// screen read the same tree rows as the tree, so a state is drawn once.
import { useEffect, useState } from "react"; // workspace Task 8: useEffect
import { Link, useParams, useSearchParams } from "react-router"; // workspace Task 9: useSearchParams
import { FileView } from "../components/workspace/FileView"; // workspace Task 9
import { useScrollMemory } from "../lib/scrollMemory"; // workspace Task 10
import { WorktreePanel } from "../components/workspace/WorktreePanel"; // workspace Task 8
import type { TreeRepo, TreeSession, TreeWorktree, WorkspaceTree as Tree } from "../api/types";
import { useIsDesktop } from "../components/AppShell";
import { EmptyState } from "../components/EmptyState";
import { NamedIcon } from "../components/icons";
import { ErrorNotice } from "../components/Notice";
import { ListSkeleton } from "../components/Skeleton";
import { StateDot } from "../components/workspace/StateDot";
import { Transcript } from "../components/workspace/Transcript"; // workspace Task 6
import { PermissionChip } from "../components/workspace/PermissionChip"; // workspace Task 7
import { SessionComposer } from "../components/workspace/SessionComposer"; // workspace Task 7
import { TreeSessionRow, roleText } from "../components/workspace/TreeSessionRow";
import { useWorkspaceTree } from "../components/workspace/useWorkspaceTree";
import {
  WorkspaceTree,
  aheadText,
  sessionPath,
  worktreeLabel,
  worktreePath,
} from "../components/workspace/WorkspaceTree";
import { ageText } from "../lib/cards";
import { FILTERS, filterTree, stateText, type Filter } from "../lib/workspace";

// workspace Task 8: from 1280px the worktree panel stays beside the session
const WIDE = "(min-width: 1280px)";
function useWide(): boolean {
  const read = () => typeof window.matchMedia === "function" && window.matchMedia(WIDE).matches;
  const [wide, setWide] = useState(read);
  useEffect(() => {
    if (typeof window.matchMedia !== "function") return;
    const mql = window.matchMedia(WIDE);
    const on = () => setWide(mql.matches);
    on();
    mql.addEventListener("change", on);
    return () => mql.removeEventListener("change", on);
  }, []);
  return wide;
}
// end workspace Task 8

interface Found {
  repo: TreeRepo;
  worktree: TreeWorktree;
  session?: TreeSession;
}

function findSession(tree: Tree, runId: string): Found | null {
  for (const repo of tree.repos)
    for (const worktree of repo.worktrees) {
      const session = [...worktree.sessions, ...worktree.earlier].find((s) => s.run_id === runId);
      if (session) return { repo, worktree, session };
    }
  return null;
}

function findWorktree(tree: Tree, key: string): Found | null {
  for (const repo of tree.repos) {
    const worktree = repo.worktrees.find((w) => w.key === key);
    if (worktree) return { repo, worktree };
  }
  return null;
}

function Back() {
  return (
    <Link to="/workspace" className="ws-back" aria-label="Back to Workspace">
      <NamedIcon name="back" size={20} />
    </Link>
  );
}

function SessionScreen({ found, runId, phone }: { found: Found | null; runId: string; phone: boolean }) {
  // workspace Task 10: on a phone, Transcript | Worktree (`?view=worktree`,
  // in the URL so Back returns to the transcript)
  const [params, setParams] = useSearchParams();
  const showWorktree = phone && params.get("view") === "worktree";
  const [worktreeSeen, setWorktreeSeen] = useState(showWorktree);
  if (showWorktree && !worktreeSeen) setWorktreeSeen(true);
  const pickView = (worktreeView: boolean) =>
    setParams((prev) => {
      const next = new URLSearchParams(prev);
      if (worktreeView) next.set("view", "worktree");
      else next.delete("view");
      return next;
    });
  // end workspace Task 10
  if (!found?.session)
    return (
      <section className="ws-screen">
        {phone && <Back />}
        <EmptyState
          size="page"
          title="This session is not in the workspace"
          body="Its worktree may have been cleaned up."
          action={<Link to={`/runs/${encodeURIComponent(runId)}`}>Open the run</Link>}
        />
      </section>
    );
  const { repo, worktree, session } = found;
  return (
    <section className="ws-screen ws-session-screen" aria-label="Session">
      <header className="ws-session-head">
        {phone && <Back />}
        <StateDot session={session} />
        <div className="ws-head-text">
          <h1>{worktreeLabel(worktree)}</h1>
          <p className="muted small">
            {[roleText(session), stateText(session), session.runtime, ageText(session.age_seconds)].join(" · ")}
          </p>
        </div>
      </header>
      {/* workspace Task 10 */}
      {phone && (
        <div className="ws-segmented" role="tablist" aria-label="Session view">
          <button type="button" role="tab" aria-selected={!showWorktree} onClick={() => pickView(false)}>
            Transcript
          </button>
          <button type="button" role="tab" aria-selected={showWorktree} onClick={() => pickView(true)}>
            Worktree
          </button>
        </div>
      )}
      {/* review fix: both views stay mounted, the other one hidden, so the
          trip to Worktree and back keeps the draft, the scroll, open tool
          cards and find, and never refetches the transcript; the panel
          mounts on its first opening */}
      {(showWorktree || worktreeSeen) && (
        <div className="ws-phone-worktree" hidden={!showWorktree}>
          <WorktreePanel key={worktree.key} worktree={worktree} />
        </div>
      )}
      <div className="ws-session-body" hidden={showWorktree}>
      {/* end workspace Task 10 */}
      <p className="ws-chip-row">
        <PermissionChip mode={session.permission_mode} /> {/* workspace Task 7 */}
        <span className="muted small">
          {repo.alias}
          {worktree.branch ? ` · ${worktree.branch}` : ""}
        </span>
      </p>
      <p className="ws-links">
        <Link className="button" to={`/runs/${encodeURIComponent(session.run_id)}`}>
          Open the run
        </Link>
        <Link className="button" to={worktreePath(worktree.key)}>
          Worktree
        </Link>
        {worktree.task_id && (
          <Link className="button" to={`/tasks/${encodeURIComponent(worktree.task_id)}`}>
            Open task
          </Link>
        )}
      </p>
      {/* workspace Task 6 */}
      <Transcript
        runId={session.run_id}
        task={worktree.task_id ? worktree.key : null}
        active={!showWorktree} // workspace Task 10 review fix: it keeps its place
      />
      {/* workspace Task 7 */}
      <SessionComposer session={session} taskId={worktree.task_id} label={`the ${session.role} agent`} />
      {/* workspace Task 10 */}
      </div>
      {/* end workspace Task 10 */}
    </section>
  );
}

function WorktreeScreen({ found, phone }: { found: Found | null; phone: boolean }) {
  // workspace Task 9: ?file=<path>&line=<n> (lib/fileLinks.fileHref)
  const [params, setParams] = useSearchParams();
  const file = params.get("file");
  const asked = Number(params.get("line"));
  const line = Number.isInteger(asked) && asked >= 1 ? asked : null;
  const closeFile = () =>
    setParams((prev) => {
      const next = new URLSearchParams(prev);
      next.delete("file");
      next.delete("line");
      return next;
    });
  // end workspace Task 9
  if (!found)
    return (
      <section className="ws-screen">
        {phone && <Back />}
        <EmptyState size="page" title="This worktree is not in the workspace" body="It may have been cleaned up." />
      </section>
    );
  const { repo, worktree } = found;
  const sessions = [...worktree.sessions, ...worktree.earlier];
  return (
    <section className="ws-screen" aria-label="Worktree">
      <header className="ws-session-head">
        {phone && <Back />}
        <div className="ws-head-text">
          <h1>{worktreeLabel(worktree)}</h1>
          <p className="muted small">
            {[repo.alias, worktree.branch, aheadText(worktree), worktree.dirty ? "changed" : null].filter(Boolean).join(" · ")}
          </p>
        </div>
      </header>
      <p className="ws-path muted small">{worktree.path}</p>
      {/* workspace Task 9: a file:line link opens the file here; else the panel */}
      {file !== null && worktree.task_id ? (
        <div className="ws-panel-diff">
          <button type="button" className="ws-panel-back" onClick={closeFile}>
            Back to the worktree
          </button>
          <FileView taskId={worktree.task_id} path={file} line={line} />
        </div>
      ) : (
        <WorktreePanel worktree={worktree} />
      )}
      {/* end workspace Task 9 */}
      <h2 className="ws-sub">Sessions</h2>
      {sessions.length > 0 ? (
        <ul className="ws-sessions" aria-label="Sessions">
          {sessions.map((s) => (
            <li key={s.run_id}>
              <Link className="ws-row ws-session-row" to={sessionPath(s.run_id)}>
                <TreeSessionRow session={s} />
              </Link>
            </li>
          ))}
        </ul>
      ) : (
        <p className="muted">No agent has worked here.</p>
      )}
      <p className="ws-links">
        {worktree.task_id && (
          <Link className="button" to={`/tasks/${encodeURIComponent(worktree.task_id)}`}>
            Open task
          </Link>
        )}
        <Link className="button" to="/worktrees">
          All worktrees
        </Link>
      </p>
    </section>
  );
}

export function Workspace() {
  const desktop = useIsDesktop();
  const { runId, key } = useParams();
  const query = useWorkspaceTree();
  const [filter, setFilter] = useState<Filter>("all");
  const tree = query.data;
  const shown = tree ? filterTree(tree, filter) : null;
  const opened = runId !== undefined || key !== undefined;
  useScrollMemory(tree !== undefined); // workspace Task 10: Back keeps each screen's place
  // workspace Task 8: the session's worktree panel, fixed or a toggle
  const roomy = useWide();
  const [sideOpen, setSideOpen] = useState(false);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (!(e.metaKey || e.ctrlKey) || e.key !== "\\") return;
      e.preventDefault();
      setSideOpen((o) => !o);
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, []);
  // end workspace Task 8

  const screen =
    tree && runId !== undefined ? (
      // keyed by run: switching sessions starts the transcript and composer afresh
      <SessionScreen key={runId} found={findSession(tree, runId)} runId={runId} phone={!desktop} />
    ) : tree && key !== undefined ? (
      // keyed by worktree: another one starts its panel afresh (review fix)
      <WorktreeScreen key={key} found={findWorktree(tree, key)} phone={!desktop} />
    ) : null;

  const list = (
    <div className="ws-list">
      <header className="ws-list-head">
        {desktop && opened ? <h2>Workspace</h2> : <h1>Workspace</h1>}
        <div className="ws-filters" role="group" aria-label="Show">
          {FILTERS.map((f) => (
            <button key={f.id} type="button" aria-pressed={filter === f.id} onClick={() => setFilter(f.id)}>
              {f.label}
            </button>
          ))}
        </div>
      </header>
      {query.isError && <ErrorNotice error={query.error} title="Could not load the workspace" onRetry={() => void query.refetch()} />}
      {query.isPending && <ListSkeleton label="Loading the workspace" />}
      {shown && shown.repos.length === 0 && (
        <EmptyState
          title={filter === "all" ? "No repos yet" : filter === "needs" ? "Nothing needs you" : "Nothing is running"}
          body={filter === "all" ? "Add a repo in Settings and its worktrees show up here." : undefined}
        />
      )}
      {shown && shown.repos.length > 0 && (
        <WorkspaceTree tree={shown} desktop={desktop} selectedRun={runId} selectedKey={key} />
      )}
    </div>
  );

  if (!desktop)
    return <div className="workspace-page" data-wide="false">{opened ? (screen ?? (query.isError ? <ErrorNotice error={query.error} title="Could not load the workspace" onRetry={() => void query.refetch()} /> : <ListSkeleton />)) : list}</div>;
  // workspace Task 8: beside an open session, its worktree's panel (360px
  // from 1280px; narrower, a toggle that overlays from the right, ⌘\)
  const side = tree && runId !== undefined ? findSession(tree, runId) : null;
  return (
    <div className="workspace-page" data-wide="true" data-side={side ? (roomy ? "fixed" : sideOpen ? "overlay" : "closed") : "none"}>
      {list}
      <div className="ws-main">
        {side && !roomy && (
          <button type="button" className="ws-side-toggle" aria-expanded={sideOpen} onClick={() => setSideOpen((o) => !o)}>
            Worktree
          </button>
        )}
        {screen ??
          (!opened && (
            <EmptyState size="page" title="Pick a session" body="Choose an agent session or a worktree on the left." />
          ))}
      </div>
      {side && (roomy || sideOpen) && (
        <div className="ws-side" role="region" aria-label="Worktree panel">
          <h2 className="ws-side-title">{worktreeLabel(side.worktree)}</h2>
          <WorktreePanel key={side.worktree.key} worktree={side.worktree} />
        </div>
      )}
    </div>
  );
  // end workspace Task 8
}
