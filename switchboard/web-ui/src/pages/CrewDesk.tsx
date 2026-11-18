// 088 T10 (spec §3, §8): the Crew desk (`/crew/*`). 089: Supervisor (`/crew`,
// the default: you, what needs you, your agents and the latest ticks), each
// agent's page (`/crew/agent/:name`), Asks (`/crew/asks`) and Fleet. The 088
// Loops and Tick log tabs are folded into Supervisor and the agent pages;
// their links redirect there. "Crew" alone (Home's Fleet section) and
// "Inbox" are taken.
import { Navigate, Route, Routes, useLocation, useParams } from "react-router";
import { agentPath } from "../api/crewDesk";
import { CrewAgent } from "../components/crew/CrewAgent"; // 089 (088 T18's loop detail)
import { CrewAsks } from "../components/crew/CrewAsks";
import { CrewFleet } from "../components/crew/CrewFleet"; // 088 T18
import { CrewSupervisor } from "../components/crew/CrewSupervisor"; // 089
import { PageHeader } from "../components/PageHeader";
import { SectionTabs } from "../components/SectionTabs";

/** 089: an 088 loop link (`/crew/loops/:name`) opens the agent's page. */
function LoopRedirect() {
  const { name = "" } = useParams();
  return <Navigate to={agentPath(name)} replace />;
}

export function CrewDesk() {
  const { pathname } = useLocation();
  const tabs = [
    // 089: Supervisor first and the default; an agent page sits under it
    { to: "/crew", label: "Supervisor", active: /^\/crew(\/agent\/.*)?\/?$/.test(pathname) },
    { to: "/crew/asks", label: "Asks", active: /^\/crew\/asks\/?$/.test(pathname) },
    { to: "/crew/fleet", label: "Fleet", active: /^\/crew\/fleet\/?$/.test(pathname) },
  ];
  return (
    <section className="crew-desk">
      <PageHeader title="Crew desk" />
      <SectionTabs label="Crew desk sections" tabs={tabs} />
      <Routes>
        <Route index element={<CrewSupervisor />} />
        <Route path="agent/:name" element={<CrewAgent />} />
        <Route path="asks" element={<CrewAsks />} />
        <Route path="fleet" element={<CrewFleet />} />
        {/* 089: the 088 tabs' links */}
        <Route path="loops" element={<Navigate to="/crew" replace />} />
        <Route path="loops/:name" element={<LoopRedirect />} />
        <Route path="ticks" element={<Navigate to="/crew#crew-ticks" replace />} />
      </Routes>
    </section>
  );
}
