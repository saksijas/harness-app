// CLI Chat Task 2: the crew in a drawer (CLI-style Chat spec §3.4): from the
// right on a desktop (--drawer-w), from the bottom on a phone. Chat's footer
// and the `c` key open it; a needs-you pick closes it and reveals the question.
import { useIsDesktop } from "./AppShell";
import { CrewList } from "./Crew";
import { Sheet } from "./Sheet";

export function CrewDrawer({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const desktop = useIsDesktop();
  return (
    <Sheet
      open={open}
      onOpenChange={onOpenChange}
      title="Crew"
      direction={desktop ? "right" : "bottom"}
      className="crew-drawer"
    >
      <CrewList onPicked={() => onOpenChange(false)} />
    </Sheet>
  );
}
// end CLI Chat Task 2
