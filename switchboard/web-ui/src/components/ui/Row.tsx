// 083 T3: a list row: status chip, title, one meta line, then an action or a
// chevron. With `to` / `onClick` the whole row is the hit area (the title is the
// link; a stretched ::after covers the row). An `action` sits above that cover.
import type { ReactNode } from "react";
import { Link } from "react-router";
import { NamedIcon } from "../icons";

export function Row({
  status,
  title,
  meta,
  action,
  to,
  onClick,
}: {
  status?: ReactNode;
  title: ReactNode;
  meta?: ReactNode;
  action?: ReactNode;
  to?: string;
  onClick?: () => void;
}) {
  const interactive = to !== undefined || onClick !== undefined;
  const main =
    to !== undefined ? (
      <Link to={to} className="ui-row-main">
        {title}
      </Link>
    ) : onClick ? (
      <button type="button" onClick={onClick} className="ui-b ui-row-main">
        {title}
      </button>
    ) : (
      <span className="ui-row-main">{title}</span>
    );
  return (
    <div className="ui-row" data-interactive={interactive || undefined}>
      {status && <span className="ui-row-status">{status}</span>}
      <span className="ui-row-body">
        {main}
        {meta !== undefined && meta !== null && <span className="ui-row-meta">{meta}</span>}
      </span>
      {action ? (
        <span className="ui-row-action">{action}</span>
      ) : (
        interactive && (
          <span className="ui-row-chevron" aria-hidden="true">
            <NamedIcon name="chevron" size={16} />
          </span>
        )
      )}
    </div>
  );
}
