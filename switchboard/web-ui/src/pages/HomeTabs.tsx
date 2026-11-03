// nav reorganize: Home has two tabs, Needs you (the board) and Activity (the
// Feed, moved in as it was). The tab is in the URL: /?view=activity.
// 034 Task 6: a third tab, Gate (/?view=gate), the 034 checklist (D7).
import { useSearchParams } from "react-router";
import { GatePage } from "../components/gate/GatePage";
import { SectionTabs } from "../components/SectionTabs";
import { Feed } from "./Feed";
import { Home } from "./Home";

export function HomeTabs() {
  const [params] = useSearchParams();
  const view = params.get("view");
  const activity = view === "activity";
  const gate = view === "gate";
  return (
    <>
      <SectionTabs
        label="Home sections"
        tabs={[
          { to: "/", label: "Needs you", active: !activity && !gate },
          { to: "/?view=activity", label: "Activity", active: activity },
          { to: "/?view=gate", label: "Gate", active: gate },
        ]}
      />
      {activity ? <Feed /> : gate ? <GatePage /> : <Home />}
    </>
  );
}
