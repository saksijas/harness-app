// workspace Task 5 (spec §4, §5): repos → worktrees → sessions, as a WAI-ARIA
// tree: one tab stop (roving tabindex), ↑ ↓ Home End walk the rows on
// screen, → opens or goes in, ← closes or goes out, Enter opens a session or
// a worktree. A worktree's ended runs fold behind "n earlier". On a desktop a
// click on a worktree opens it; on a phone a tap folds its sessions in place
// (spec §5), and a worktree without sessions opens.
import { useMemo, useRef, useState, type KeyboardEvent, type MouseEvent } from "react";
import { Link, useNavigate } from "react-router";
import type { TreeSession, TreeWorktree, WorkspaceTree as Tree } from "../../api/types";
import {
  defaultOpen,
  earlierId,
  moveFocus,
  repoId,
  sessionId,
  stateText,
  visibleRows,
  worktreeId,
  worktreeState,
} from "../../lib/workspace";
import { NamedIcon } from "../icons";
import { StateDot } from "./StateDot";
import { TreeSessionRow } from "./TreeSessionRow";

export const sessionPath = (runId: string) => `/workspace/s/${encodeURIComponent(runId)}`;
export const worktreePath = (key: string) => `/workspace/w/${encodeURIComponent(key)}`;

/** "Build the login page"; a main checkout or a leftover reads its branch. */
export function worktreeLabel(w: TreeWorktree): string {
  return w.task_title ?? w.branch ?? w.path;
}

/** "↑3 ↓0", or "" when not known (a main checkout). */
export function aheadText(w: Pick<TreeWorktree, "ahead" | "behind">): string {
  return w.ahead === null || w.behind === null ? "" : `↑${w.ahead} ↓${w.behind}`;
}

interface Props {
  tree: Tree;
  desktop: boolean;
  selectedRun?: string;
  selectedKey?: string;
}

export function WorkspaceTree({ tree, desktop, selectedRun, selectedKey }: Props) {
  const navigate = useNavigate();
  const root = useRef<HTMLUListElement>(null);
  // the rows the operator folded or opened, against the defaults (so a new
  // worktree arrives with its own default)
  const [flipped, setFlipped] = useState<Set<string>>(() => new Set());
  const open = useMemo(() => {
    const out = defaultOpen(tree);
    for (const id of flipped) if (out.has(id)) out.delete(id);
    else out.add(id);
    return out;
  }, [tree, flipped]);
  const rows = useMemo(() => visibleRows(tree, open), [tree, open]);
  const [focus, setFocus] = useState<string | null>(null);
  const tabStop = focus !== null && rows.some((r) => r.id === focus) ? focus : (rows[0]?.id ?? null);

  const toggle = (id: string) =>
    setFlipped((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const go = (id: string) => {
    if (id.startsWith("s:")) void navigate(sessionPath(id.slice(2)));
    else if (id.startsWith("wt:")) void navigate(worktreePath(id.slice(3)));
  };

  const focusRow = (id: string) => {
    setFocus(id);
    root.current?.querySelector<HTMLElement>(`[data-id="${CSS.escape(id)}"]`)?.focus();
  };

  const onKeyDown = (e: KeyboardEvent<HTMLUListElement>) => {
    const current = (e.target as HTMLElement).closest<HTMLElement>("[data-id]")?.dataset.id;
    if (!current || e.altKey || e.ctrlKey || e.metaKey) return;
    const move = moveFocus(rows, open, current, e.key);
    if (!move) return;
    e.preventDefault();
    e.stopPropagation();
    if (move.toggle) toggle(move.toggle);
    if (move.activate) go(move.activate);
    focusRow(move.focus);
  };

  const item = (id: string) => ({
    "data-id": id,
    tabIndex: id === tabStop ? 0 : -1,
    onFocus: (e: { target: EventTarget; currentTarget: EventTarget }) => {
      if (e.target === e.currentTarget) setFocus(id);
    },
  });

  const session = (s: TreeSession, level: number) => {
    const id = sessionId(s.run_id);
    return (
      <li role="none" key={id}>
        <Link
          role="treeitem"
          aria-level={level}
          aria-selected={s.run_id === selectedRun}
          className="ws-row ws-session-row"
          data-run={s.run_id}
          to={sessionPath(s.run_id)}
          {...item(id)}
        >
          <TreeSessionRow session={s} />
        </Link>
      </li>
    );
  };

  const worktree = (w: TreeWorktree) => {
    const id = worktreeId(w.key);
    const expandable = w.sessions.length > 0 || w.earlier.length > 0;
    const isOpen = expandable && open.has(id);
    const state = worktreeState(w);
    const label = worktreeLabel(w);
    const live = w.sessions.length;
    const onClick = (e: MouseEvent) => {
      e.stopPropagation();
      setFocus(id);
      if (!desktop && expandable) return toggle(id);
      if (expandable && !isOpen) toggle(id);
      go(id);
    };
    const onChevron = (e: MouseEvent) => {
      e.stopPropagation();
      setFocus(id);
      toggle(id);
    };
    const eid = earlierId(w.key);
    const earlierOpen = open.has(eid);
    return (
      <li
        role="treeitem"
        key={id}
        aria-level={2}
        aria-expanded={expandable ? isOpen : undefined}
        aria-selected={w.key === selectedKey}
        aria-label={state ? `${label}, ${stateText({ state, quiet_minutes: null })}` : label}
        className="ws-worktree"
        data-kind={w.kind}
        {...item(id)}
      >
        <div className="ws-row ws-worktree-row" onClick={onClick}>
          <span className="ws-chevron" aria-hidden="true" onClick={expandable ? onChevron : undefined} data-open={isOpen}>
            {expandable && <NamedIcon name="chevron" size={14} />}
          </span>
          {state ? <StateDot session={{ state, quiet_minutes: null }} /> : <span className="ws-dot-gap" aria-hidden="true" />}
          <span className="ws-worktree-text">
            <span className="ws-worktree-title">{label}</span>
            <span className="ws-worktree-meta muted small">
              {[
                w.task_title ? w.branch : null,
                aheadText(w),
                live > 0 ? `${live} ${live === 1 ? "session" : "sessions"}` : null,
                w.dirty ? "changed" : null,
                w.kind === "leftover" ? "leftover" : w.kind === "workspace" ? "delivery workspace" : null,
              ]
                .filter(Boolean)
                .join(" · ")}
            </span>
          </span>
        </div>
        {isOpen && (
          <ul role="group">
            {w.sessions.map((s) => session(s, 3))}
            {w.earlier.length > 0 && (
              <li
                role="treeitem"
                aria-level={3}
                aria-expanded={earlierOpen}
                aria-selected={false}
                aria-label={`${w.earlier.length} earlier`}
                className="ws-earlier"
                {...item(eid)}
              >
                <div
                  className="ws-row ws-earlier-row muted small"
                  onClick={(e) => {
                    e.stopPropagation();
                    setFocus(eid);
                    toggle(eid);
                  }}
                >
                  <span className="ws-chevron" aria-hidden="true" data-open={earlierOpen}>
                    <NamedIcon name="chevron" size={12} />
                  </span>
                  {w.earlier.length} earlier
                </div>
                {earlierOpen && <ul role="group">{w.earlier.map((s) => session(s, 4))}</ul>}
              </li>
            )}
          </ul>
        )}
      </li>
    );
  };

  return (
    <ul ref={root} role="tree" aria-label="Worktrees and sessions" className="ws-tree" onKeyDown={onKeyDown}>
      {tree.repos.map((repo) => {
        const id = repoId(repo.alias);
        const isOpen = open.has(id);
        return (
          <li role="treeitem" key={id} aria-level={1} aria-expanded={isOpen} aria-selected={false} aria-label={repo.alias} className="ws-repo" {...item(id)}>
            <div
              className="ws-row ws-repo-row"
              onClick={() => {
                setFocus(id);
                toggle(id);
              }}
            >
              <span className="ws-chevron" aria-hidden="true" data-open={isOpen}>
                <NamedIcon name="chevron" size={14} />
              </span>
              <span className="ws-repo-name">{repo.alias}</span>
            </div>
            {isOpen && <ul role="group">{repo.worktrees.map(worktree)}</ul>}
          </li>
        );
      })}
    </ul>
  );
}
