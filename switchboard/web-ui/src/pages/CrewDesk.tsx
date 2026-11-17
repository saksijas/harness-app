// 088 T10 (spec §3, §8): the Crew desk (`/crew/*`), the platform crew's asks
// and, in later tasks, your loops, the fleet and the tick log, as tabs.
// "Crew" alone (Home's Fleet section) and "Inbox" are taken.
import { Route, Routes, useLocation } from "react-router";
import { CrewAsks } from "../components/crew/CrewAsks";
import { PageHeader } from "../components/PageHeader";
import { SectionTabs } from "../components/SectionTabs";

export function CrewDesk() {
  const { pathname } = useLocation();
  const tabs = [{ to: "/crew", label: "Asks", active: /^\/crew\/?$/.test(pathname) }];
  return (
    <section className="crew-desk">
      <PageHeader title="Crew desk" />
      <SectionTabs label="Crew desk sections" tabs={tabs} />
      <Routes>
        <Route index element={<CrewAsks />} />
      </Routes>
    </section>
  );
}
