// P2e Task 4: a page's engineer data (UI review U10). At ≥1024 px it is a right
// column (`--panel-w`); below that a bottom sheet opened from the header's
// Details button, so the first screen on a phone is progress and the next step.
import type { ReactNode } from "react";
import { NamedIcon } from "./icons";
import { Sheet } from "./Sheet";

export function DetailsPanel({
  desktop,
  open,
  onOpenChange,
  children,
}: {
  desktop: boolean;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  children: ReactNode;
}) {
  if (desktop) {
    return (
      <section className="details-panel" aria-labelledby="details-heading">
        <h2 id="details-heading">Details</h2>
        {children}
      </section>
    );
  }
  return (
    <Sheet open={open} onOpenChange={onOpenChange} title="Details">
      <div className="details-panel in-sheet">{children}</div>
    </Sheet>
  );
}

/** The header button that opens Details on a phone. */
export function DetailsButton({ onClick }: { onClick: () => void }) {
  return (
    <button type="button" className="icon-button" aria-label="Details" aria-haspopup="dialog" onClick={onClick}>
      <NamedIcon name="info" size={20} />
    </button>
  );
}
