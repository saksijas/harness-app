// 083 T3: the button. Variants primary, secondary, ghost, danger. `loading`
// keeps the label (a spinner joins it), ignores clicks and says aria-busy.
import type { ButtonHTMLAttributes } from "react";
import { NamedIcon } from "../icons";

export type ButtonVariant = "primary" | "secondary" | "ghost" | "danger";

export function Button({
  variant = "secondary",
  loading = false,
  children,
  onClick,
  type = "button",
  className,
  ...rest
}: {
  variant?: ButtonVariant;
  loading?: boolean;
} & ButtonHTMLAttributes<HTMLButtonElement>) {
  return (
    <button
      {...rest}
      type={type}
      className={["ui-b", "ui-btn", className].filter(Boolean).join(" ")}
      data-variant={variant}
      aria-busy={loading || undefined}
      aria-disabled={loading || undefined}
      onClick={loading ? undefined : onClick}
    >
      {loading && (
        <span className="ui-btn-spin" aria-hidden="true">
          <NamedIcon name="spinner" size={14} />
        </span>
      )}
      <span>{children}</span>
    </button>
  );
}
