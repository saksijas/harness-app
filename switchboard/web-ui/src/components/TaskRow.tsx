// P2e Task 5 (UI review §4.4 TaskRow): a task in a list. Title, repo, the
// status pill, the compact stage stepper, one plain sentence, and its one
// next action. On the Tasks list it also has a "⋯" menu and swipe actions
// (right: the next action; left: snooze), each also reachable by a button.
import { useRef, useState, type CSSProperties } from "react";
import { Link, useNavigate } from "react-router";
import type { Task } from "../api/types";
import { relativeTime, fullStamp } from "../lib/chatTime";
import { sentenceOfTask, statusOfTask } from "../lib/status";
import { useSwipe } from "../lib/useSwipe";
import { isHttpsUrl } from "./PrLink";
import { RowMenu, type MenuItem } from "./RowMenu";
import { StageStepper } from "./StageStepper";
import { StatusPill } from "./StatusPill";

/** Where the accounts and their capacity are shown (Ruling R6). */
export const ACCOUNTS_HREF = "/settings/accounts"; // P2e Task 9 moved the accounts here

export type Primary = { label: string; href: string; external: boolean };

/** The row's one action: the server's next action; "See accounts" while the
 * task waits for a free account (R6: the resolver's kind stays `none`); none
 * for a cancelled task. A PR link is followed only when it is https. */
export function primaryOf(task: Task): Primary | null {
  const action = task.next_action;
  if (!action || action.kind === "none") {
    return task.stage?.reason === "capacity" ? { label: "See accounts", href: ACCOUNTS_HREF, external: false } : null;
  }
  if (action.kind === "open_pr") {
    return isHttpsUrl(action.href) ? { label: action.label, href: action.href, external: true } : null;
  }
  return action.href.startsWith("/") && !action.href.startsWith("//") ? { label: action.label, href: action.href, external: false } : null;
}

export function PrimaryAction({ primary, className = "button" }: { primary: Primary; className?: string }) {
  if (primary.external) {
    return (
      <a className={className} href={primary.href} target="_blank" rel="noreferrer noopener">
        {primary.label}
      </a>
    );
  }
  return (
    <Link className={className} to={primary.href}>
      {primary.label}
    </Link>
  );
}

const name = (task: Task) => task.short_title || task.title;

export function TaskRow({
  task,
  note,
  pinned = false,
  menu,
  onSnooze,
  tag,
  helpers,
}: {
  task: Task;
  /** A small tag after the title ("Helper": a helper's task listed on its own). */
  tag?: string;
  /** P2c Task 7 fix round 1 (R11): this task's helper tasks, collapsed under it. */
  helpers?: Task[];
  /** Added to the sentence ("Snoozed until 8:00 PM"). */
  note?: string;
  pinned?: boolean;
  /** The row menu's items; no menu and no swipe without them. */
  menu?: MenuItem[];
  /** Swipe left. */
  onSnooze?: () => void;
}) {
  const ref = useRef<HTMLLIElement>(null);
  const none = useRef<HTMLLIElement>(null);
  const navigate = useNavigate();
  const primary = primaryOf(task);
  const swipeable = menu !== undefined;
  const { dx } = useSwipe(swipeable ? ref : none, {
    onRight: () => {
      if (primary && !primary.external) void navigate(primary.href);
      else void navigate(`/tasks/${task.id}`);
    },
    onLeft: () => onSnooze?.(),
  });
  const [helpersOpen, setHelpersOpen] = useState(false);
  const pill = statusOfTask(task);
  const style = dx ? ({ "--dx": `${dx}px` } as CSSProperties) : undefined;
  return (
    <li
      ref={ref}
      className={`task-row${dx ? " swiping" : ""}`}
      data-task={task.id}
      data-status={pill.key}
      data-swipe={swipeable || undefined}
      style={style}
    >
      <div className="task-row-main">
        <div className="task-row-head">
          <StatusPill status={pill} />
          <Link to={`/tasks/${task.id}`} className="task-row-title" title={task.title}>
            {name(task)}
          </Link>
          {pinned && <span className="task-row-tag">Pinned</span>}
          {tag && <span className="task-row-tag">{tag}</span>}
        </div>
        <div className="task-row-meta">
          <span className="repo-chip">{task.repo}</span>
          {task.stage && <StageStepper stage={task.stage} compact />}
          <span className="muted small" title={fullStamp(task.created_at)}>
            {relativeTime(task.created_at)}
          </span>
        </div>
        <p className="task-row-line small">
          {sentenceOfTask(task)}
          {note && ` ${note}`}
        </p>
        {helpers && helpers.length > 0 && (
          <>
            <button
              type="button"
              className="task-row-helpers"
              aria-expanded={helpersOpen}
              onClick={() => setHelpersOpen((o) => !o)}
            >
              {helpers.length === 1 ? "1 helper task" : `${helpers.length} helper tasks`}
            </button>
            {helpersOpen && (
              <ul className="task-list task-row-nested" aria-label={`Helper tasks of ${name(task)}`}>
                {helpers.map((h) => (
                  <TaskRow key={h.id} task={h} tag="Helper" />
                ))}
              </ul>
            )}
          </>
        )}
      </div>
      <div className="task-row-actions">
        {primary && <PrimaryAction primary={primary} />}
        {menu && <RowMenu label={`Actions for ${name(task)}`} items={menu} />}
      </div>
    </li>
  );
}
