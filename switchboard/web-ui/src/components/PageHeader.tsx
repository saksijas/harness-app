// P2e Task 4: a page's header (UI review U4, §3.6–3.7): a back link, the one
// <h1>, the status pill, one plain status sentence and the one primary action.
import type { ReactNode } from "react";
import { Link } from "react-router";
import type { NextAction } from "../api/types";
import type { Pill } from "../lib/status";
import { NamedIcon } from "./icons";
import { isHttpsUrl } from "./PrLink";
import { StatusPill } from "./StatusPill";

export function PageHeader({
  back,
  title,
  pill,
  meta,
  sentence,
  action,
  tools,
}: {
  back?: { to: string; label: string };
  title: string;
  pill?: Pill;
  /** Words after the pill: the repo. */
  meta?: ReactNode;
  sentence?: string;
  /** The one primary action. */
  action?: ReactNode;
  /** Small header buttons (the phone's Details button). */
  tools?: ReactNode;
}) {
  return (
    <header className="page-header">
      {back && (
        <Link className="back-link" to={back.to}>
          <NamedIcon name="back" size={16} />
          {back.label}
        </Link>
      )}
      <div className="page-title-row">
        <h1>{title}</h1>
        {tools && <div className="page-tools">{tools}</div>}
      </div>
      {pill && (
        <p className="page-status" data-testid="task-status">
          <StatusPill status={pill} size="md" />
          {meta && <span className="muted">{meta}</span>}
        </p>
      )}
      {sentence && <p className="status-sentence">{sentence}</p>}
      {action && <div className="page-action">{action}</div>}
    </header>
  );
}

/** The task's next action as its one button: a dashboard path through the
 * router, a PR's GitHub URL only when it is https (the receipt URL is raw),
 * and nothing for `none`. */
export function NextActionButton({ action }: { action: NextAction | null | undefined }) {
  if (!action || action.kind === "none" || !action.label) return null;
  if (action.kind === "open_pr") {
    if (!isHttpsUrl(action.href)) return null;
    return (
      <a className="button primary" href={action.href} target="_blank" rel="noreferrer noopener">
        {action.label}
      </a>
    );
  }
  if (!action.href.startsWith("/") || action.href.startsWith("//")) return null; // only the dashboard's own paths
  return (
    <Link className="button primary" to={action.href}>
      {action.label}
    </Link>
  );
}
