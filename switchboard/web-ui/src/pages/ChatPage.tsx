// repolish Task 17: the crew replaces the agents drawer (spec §13.1).
import { useState } from "react";
import { useIsDesktop } from "../components/AppShell";
import { CrewPanel, CrewRow } from "../components/CrewRow";
import { Chat } from "./Chat";

function readCollapsed(): boolean {
  try {
    return localStorage.getItem("sb.crewCollapsed") === "1";
  } catch {
    return false;
  }
}

/** /: phones get the crew row above the chat; desktop gets the chat with the
 * crew panel on the right. */
export function ChatPage() {
  const desktop = useIsDesktop();
  const [collapsed, setCollapsed] = useState(readCollapsed);
  if (!desktop) {
    return (
      <div className="chat-page" data-wide="false">
        <CrewRow />
        <Chat />
      </div>
    );
  }
  return (
    <div className="chat-page" data-wide="true" data-crew-collapsed={collapsed ? "true" : "false"}>
      <Chat />
      <CrewPanel onCollapsedChange={setCollapsed} />
    </div>
  );
}
