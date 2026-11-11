// 083 T3: a small status chip. Every tone carries an icon (neutral a dot) and
// its words, so no state rests on colour alone.
import type { ReactNode } from "react";
import { NamedIcon } from "../icons";
import { TONE_ICON, type Tone } from "./tone";

export function Badge({ tone, children }: { tone: Tone; children: ReactNode }) {
  return (
    <span className="ui-badge" data-tone={tone}>
      <span className="ui-badge-icon" aria-hidden="true">
        <NamedIcon name={TONE_ICON[tone]} size={12} />
      </span>
      <span>{children}</span>
    </span>
  );
}
