// 083 T3: the one box. A link when it has `to`, a button when it has `onClick`,
// otherwise a plain div. Flat: a border and a surface, no shadow.
import type { ReactNode } from "react";
import { Link } from "react-router";
import type { Tone } from "./tone";

export function Tile({
  to,
  onClick,
  children,
  tone = "neutral",
  className,
  ariaLabel,
}: {
  to?: string;
  onClick?: () => void;
  children: ReactNode;
  tone?: Tone;
  className?: string;
  ariaLabel?: string;
}) {
  const cls = ["ui-tile", className].filter(Boolean).join(" ");
  if (to !== undefined)
    return (
      <Link to={to} className={cls} data-tone={tone} data-interactive aria-label={ariaLabel}>
        {children}
      </Link>
    );
  if (onClick)
    return (
      <button type="button" onClick={onClick} className={`ui-b ${cls}`} data-tone={tone} data-interactive aria-label={ariaLabel}>
        {children}
      </button>
    );
  return (
    <div className={cls} data-tone={tone}>
      {children}
    </div>
  );
}
