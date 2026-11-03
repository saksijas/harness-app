// 048 Task 6: one agent's view (filled in by Task 6).
import { useParams } from "react-router";

export function AgentView() {
  const { agentId = "" } = useParams();
  return <h1>{agentId}</h1>;
}
