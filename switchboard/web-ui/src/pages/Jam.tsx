// 047 Task 8 (spec 2026-11-03-jam-design §8, operator 2026-11-03): Jam is a
// two-pane place. The stored jams are on the side; the right pane is a clean
// new jam at /jam, or a stored jam at /jam/:jamId. On a phone the sidebar is
// a drawer.
import { useState } from "react";
import { useParams } from "react-router";
import { useJams } from "../api/jams";
import { useIsDesktop } from "../components/AppShell";
import { JamSidebar } from "../components/jam/JamSidebar";
import { JamView } from "../components/jam/JamView";
import { NewJam } from "../components/jam/NewJam";
import { ErrorNotice } from "../components/Notice";
import { Sheet } from "../components/Sheet";
import { ListSkeleton } from "../components/Skeleton";

export function Jam() {
  const desktop = useIsDesktop();
  const { jamId } = useParams();
  const jams = useJams();
  const [drawer, setDrawer] = useState(false);
  const side = jams.isError ? (
    <ErrorNotice error={jams.error} title="Could not load the jams" onRetry={() => void jams.refetch()} />
  ) : jams.isPending ? (
    <ListSkeleton label="Loading the jams" />
  ) : (
    <JamSidebar jams={jams.data} selected={jamId ?? null} onPicked={() => setDrawer(false)} />
  );
  const main = jamId ? <JamView key={jamId} jamId={jamId} desktop={desktop} /> : <NewJam />;
  if (!desktop)
    return (
      <div className="jam-page" data-wide="false">
        <button type="button" className="jam-drawer-open" onClick={() => setDrawer(true)}>
          Jams
        </button>
        <Sheet open={drawer} onOpenChange={setDrawer} title="Jams">
          {side}
        </Sheet>
        {main}
      </div>
    );
  return (
    <div className="jam-page" data-wide="true">
      {side}
      {main}
    </div>
  );
}
