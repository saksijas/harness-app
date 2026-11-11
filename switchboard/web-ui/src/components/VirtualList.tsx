// 083 F1/T3: a `ul` whose rows are virtual past 100 (src/lib/useRowWindow.ts).
import type { ReactNode } from "react";
import { useRowWindow } from "../lib/useRowWindow";

export function VirtualList<T>({
  items,
  estimate,
  render,
  className,
  label,
}: {
  items: T[];
  estimate: number;
  render: (item: T) => ReactNode;
  className?: string;
  label?: string;
}) {
  const w = useRowWindow(items.length, estimate);
  return (
    <ul
      ref={w.ref as React.RefObject<HTMLUListElement>}
      className={className}
      aria-label={label}
      style={w.virtual ? { paddingTop: w.before, paddingBottom: w.after } : undefined}
    >
      {w.indexes.map((i) => render(items[i]!))}
    </ul>
  );
}
