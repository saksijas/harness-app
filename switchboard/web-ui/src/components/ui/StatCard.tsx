// 083 T3: one number with its label. A toned card always shows an icon and its
// label word. `to` / `onClick` (additive) make the whole card a link or button.
import type { ReactNode } from "react";
import { NamedIcon, type IconName } from "../icons";
import { Tile } from "./Tile";
import { TONE_ICON, type Tone } from "./tone";

export function StatCard({
  label,
  value,
  hint,
  tone = "neutral",
  icon,
  to,
  onClick,
}: {
  label: string;
  value: ReactNode;
  hint?: ReactNode;
  tone?: Tone;
  icon?: IconName;
  to?: string;
  onClick?: () => void;
}) {
  const name = icon ?? (tone === "neutral" ? undefined : TONE_ICON[tone]);
  return (
    <Tile tone={tone} to={to} onClick={onClick} className="ui-stat">
      <span className="ui-stat-label">
        {name && (
          <span className="ui-stat-icon" aria-hidden="true">
            <NamedIcon name={name} size={14} />
          </span>
        )}
        <span>{label}</span>
      </span>
      <span className="ui-stat-value num">{value}</span>
      {hint !== undefined && hint !== null && <span className="ui-stat-hint">{hint}</span>}
    </Tile>
  );
}
