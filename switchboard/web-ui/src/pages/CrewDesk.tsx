// 088 T10 (spec §3, §8): the Crew desk (`/crew/*`), the platform crew's asks
// and, from 088 T18, your loops (and one loop's detail), the fleet and the
// tick log, as tabs. "Crew" alone (Home's Fleet section) and "Inbox" are taken.
import { Route, Routes, useLocation } from "react-router";
import { CrewAsks } from "../components/crew/CrewAsks";
import { CrewFleet } from "../components/crew/CrewFleet"; // 088 T18
import { CrewLoopDetail } from "../components/crew/CrewLoopDetail"; // 088 T18
import { CrewLoops } from "../components/crew/CrewLoops"; // 088 T18
import { CrewTickLog } from "../components/crew/CrewTickLog"; // 088 T18
import { PageHeader } from "../components/PageHeader";
import { SectionTabs } from "../components/SectionTabs";

export function CrewDesk() {
  const { pathname } = useLocation();
  const tabs = [
    { to: "/crew", label: "Asks", active: /^\/crew\/?$/.test(pathname) },
    // 088 T18
    { to: "/crew/loops", label: "Loops", active: /^\/crew\/loops(\/|$)/.test(pathname) },
    { to: "/crew/fleet", label: "Fleet", active: /^\/crew\/fleet\/?$/.test(pathname) },
    { to: "/crew/ticks", label: "Tick log", active: /^\/crew\/ticks\/?$/.test(pathname) },
  ];
  return (
    <section className="crew-desk">
      <PageHeader title="Crew desk" />
      <SectionTabs label="Crew desk sections" tabs={tabs} />
      <Routes>
        <Route index element={<CrewAsks />} />
        {/* 088 T18 */}
        <Route path="loops" element={<CrewLoops />} />
        <Route path="loops/:name" element={<CrewLoopDetail />} />
        <Route path="fleet" element={<CrewFleet />} />
        <Route path="ticks" element={<CrewTickLog />} />
      </Routes>
    </section>
  );
}
