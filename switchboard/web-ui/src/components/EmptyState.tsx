import type { ReactNode } from "react";

/** P2e Task 2 (U7): a blank screen says why it is blank and what to do next.
 * `compact` fits inside a card; `page` is a whole route. */
export function EmptyState({
  size = "compact",
  title,
  body,
  action,
}: {
  size?: "compact" | "page";
  title: string;
  body?: ReactNode;
  action?: ReactNode;
}) {
  const Heading = size === "page" ? "h2" : "h3";
  return (
    <div className="empty-state" data-size={size}>
      <Heading>{title}</Heading>
      {body && <p className="muted">{body}</p>}
      {action && <div className="empty-action">{action}</div>}
    </div>
  );
}
