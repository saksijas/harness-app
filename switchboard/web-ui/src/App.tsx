import { Navigate, Route, Routes, useLocation } from "react-router";
import { AppShell } from "./components/AppShell"; // repolish Task 4
import { ChatPage } from "./pages/ChatPage"; // chat-agents
import { Agents } from "./pages/Agents"; // repolish Task 5
import { PlanPage } from "./pages/PlanPage"; // M4 Task 19
import { QuestionPage } from "./pages/Questions";
import { Inbox } from "./pages/Inbox"; // repolish Task 15
import { RunDetail } from "./pages/RunDetail";
// repolish Task 21
import { Advanced } from "./pages/settings/Advanced";
import { AgentsSettings } from "./pages/settings/AgentsSettings";
import { Connections } from "./pages/settings/Connections";
import { General } from "./pages/settings/General";
import { AccountsSettings } from "./pages/settings/AccountsSettings"; // P2e Task 9
import { SettingsHome } from "./pages/settings/SettingsHome"; // P2e Task 9
import { Repositories } from "./pages/settings/Repositories";
import { SettingsLayout } from "./pages/settings/SettingsLayout";
// end repolish Task 21
import { StackReviewPage } from "./pages/StackReviewPage"; // M4b Task 16
import { ReportPage } from "./pages/ReportPage"; // P1 Task 10
import { TaskDetail } from "./pages/TaskDetail";

// repolish Task 4
function Redirect({ to }: { to: string }) {
  const { search, hash } = useLocation();
  return <Navigate replace to={`${to}${search}${hash}`} />;
}

export function App() {
  return (
    <AppShell>
      <Routes>
        <Route path="/" element={<ChatPage />} />
        <Route path="/inbox" element={<Inbox />} /> {/* repolish Task 15 */}
        <Route path="/agents" element={<Agents />} />
        <Route path="/questions" element={<Redirect to="/inbox" />} />
        <Route path="/questions/:questionId" element={<QuestionPage />} />
        <Route path="/runs/:runId" element={<RunDetail />} />
        <Route path="/tasks/new" element={<ChatPage />} /> {/* repolish Task 6: the sheet opens over the chat */}
        <Route path="/tasks/:taskId" element={<TaskDetail />} />
        <Route path="/tasks/:taskId/plan" element={<PlanPage />} /> {/* M4 Task 19 */}
<Route path="/tasks/:taskId/report" element={<ReportPage />} /> {/* P1 Task 10 */}
        <Route path="/stack-reviews/:reviewId" element={<StackReviewPage />} /> {/* M4b Task 16 */}
        <Route path="/chat" element={<Redirect to="/" />} />
        <Route path="/personas" element={<Redirect to="/settings/agents" />} />
        {/* P2e Task 9 */}
        <Route path="/settings" element={<SettingsLayout />}>
          <Route index element={<SettingsHome />} />
          <Route path="general" element={<General />} />
          <Route path="access" element={<Redirect to="/settings/general" />} />
          <Route path="connections" element={<Connections />} />
          <Route path="repositories" element={<Repositories />} />
          <Route path="permissions" element={<Redirect to="/settings/repositories" />} />
          <Route path="agents" element={<AgentsSettings />} />
          <Route path="accounts" element={<AccountsSettings />} />
          <Route path="advanced" element={<Advanced />} />
          <Route path="*" element={<p className="muted">Not found.</p>} />
        </Route>
        {/* end P2e Task 9 */}
        <Route path="*" element={<p className="muted">Not found.</p>} />
      </Routes>
    </AppShell>
  );
}
// end repolish Task 4
