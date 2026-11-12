// 083 T3: a grid of tiles. `min` is the column count on a phone (default 1);
// it is 2 at 640px and up unless `min` is higher, and 4 at 1024px and up.
// (Home's column board is ../Board.tsx; this is the layout primitive.)
import type { ReactNode } from "react";

export function Board({ children, min = 1 }: { children: ReactNode; min?: 1 | 2 | 4 }) {
  return (
    <div className="ui-board" data-min={min}>
      {children}
    </div>
  );
}
