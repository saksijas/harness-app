// 083 T3: shown when the live event stream drops; what is on screen may be old.
import type { ReactNode } from "react";
import { NamedIcon } from "../icons";

export function StaleBanner({ children = "stale · reconnecting" }: { children?: ReactNode }) {
  return (
    <div className="ui-stale" role="status" aria-live="polite">
      <span aria-hidden="true">
        <NamedIcon name="clock" size={14} />
      </span>
      <span>{children}</span>
    </div>
  );
}
