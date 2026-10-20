// P2e Task 4: a bottom sheet for phones (UI review U10), the same drawer and
// look as the New task sheet. Swipe down, Escape or the scrim closes it.
// CLI Chat Task 2: `direction` (the Crew drawer opens from the right on a
// desktop) and `className` (added to the content's classes).
import type { ReactNode } from "react";
import { Drawer } from "vaul";

export function Sheet({
  open,
  onOpenChange,
  title,
  children,
  direction = "bottom", // CLI Chat Task 2
  className, // CLI Chat Task 2
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: string;
  children: ReactNode;
  direction?: "bottom" | "right";
  className?: string;
}) {
  const side = direction === "right" ? "sheet-right" : "sheet-bottom"; // CLI Chat Task 2
  return (
    <Drawer.Root open={open} onOpenChange={onOpenChange} direction={direction}>
      <Drawer.Portal>
        <Drawer.Overlay className="sheet-overlay" />
        <Drawer.Content className={["new-sheet", side, className].filter(Boolean).join(" ")} aria-describedby={undefined}>
          <Drawer.Title className="sheet-title">{title}</Drawer.Title>
          <div className="sheet-body">{children}</div>
        </Drawer.Content>
      </Drawer.Portal>
    </Drawer.Root>
  );
}
