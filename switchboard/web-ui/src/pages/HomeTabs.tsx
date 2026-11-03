// nav reorganize: Home has two tabs, Needs you (the board) and Activity (the
// Feed, moved in as it was). The tab is in the URL: /?view=activity.
import { useSearchParams } from "react-router";
import { SectionTabs } from "../components/SectionTabs";
import { Feed } from "./Feed";
import { Home } from "./Home";

export function HomeTabs() {
  const [params] = useSearchParams();
  const activity = params.get("view") === "activity";
  return (
    <>
      <SectionTabs
        label="Home sections"
        tabs={[
          { to: "/", label: "Needs you", active: !activity },
          { to: "/?view=activity", label: "Activity", active: activity },
        ]}
      />
      {activity ? <Feed /> : <Home />}
    </>
  );
}
