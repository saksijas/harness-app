import { Navigate, Route, Routes, useLocation } from "react-router";
import { AppShell } from "./components/AppShell"; // repolish Task 4
import { ChatPage } from "./pages/ChatPage"; // chat-agents
import { PlanPage } from "./pages/PlanPage"; // M4 Task 19
import { QuestionPage } from "./pages/Questions";
import { HomeTabs } from "./pages/HomeTabs"; // nav reorganize
import { AgentsLayout } from "./pages/AgentsLayout"; // nav reorganize
import { Tasks } from "./pages/Tasks"; // P2e Task 5
import { Agents } from "./pages/Agents"; // 048 Task 5
import { PrReviews } from "./pages/PrReviews"; // 077 Task 11
import { Spend } from "./pages/Spend"; // 056 Task 6
import { AgentView } from "./pages/AgentView"; // 048 Task 6
import { Issues } from "./pages/Issues"; // Pair Task 22
import { RunDetail } from "./pages/RunDetail";
// repolish Task 21
import { Advanced } from "./pages/settings/Advanced";
import { AgentsSettings } from "./pages/settings/AgentsSettings";
import { Integrations } from "./pages/settings/Integrations"; // Pair Task 24: replaces Connections
import { General } from "./pages/settings/General";
import { Improve } from "./pages/Improve"; // P5a Task 8
import { AccountsSettings } from "./pages/settings/AccountsSettings"; // P2e Task 9
import { SettingsHome } from "./pages/settings/SettingsHome"; // P2e Task 9
import { Repositories } from "./pages/settings/Repositories";
import { SettingsLayout } from "./pages/settings/SettingsLayout";
// end repolish Task 21
import { StackReviewPage } from "./pages/StackReviewPage"; // M4b Task 16
import { ReportPage } from "./pages/ReportPage"; // P1 Task 10
import { TaskDetail } from "./pages/TaskDetail";
import { Worktrees } from "./pages/Worktrees"; // Pair Task 23
import { Workspace } from "./pages/Workspace"; // workspace Task 5
import { Jam } from "./pages/Jam"; // 047 Task 8

// repolish Task 4
function Redirect({ to }: { to: string }) {
  const { search, hash } = useLocation();
  return <Navigate replace to={`${to}${search}${hash}`} />;
}

export function App() {
  return (
    <AppShell>
      <Routes>
        {/* P2e Task 5: Home · Tasks · Chat · Settings; the old places redirect */}
        <Route path="/" element={<HomeTabs />} /> {/* nav reorganize: Needs you · Activity */}
        <Route path="/chat" element={<ChatPage />} />
        <Route path="/chat/:sessionId" element={<ChatPage />} /> {/* 051 Task 4 */}
        <Route path="/feed" element={<Redirect to="/?view=activity" />} />
        {/* nav reorganize: Agents tabs wrap every task, session, worktree and issue page */}
        <Route element={<AgentsLayout />}>
          <Route path="/agents" element={<Agents />} /> {/* 048 Task 5 */}
          <Route path="/agents/spend" element={<Spend />} /> {/* 056 Task 6 */}
          <Route path="/agents/:agentId" element={<AgentView />} /> {/* 048 Task 6 */}
          <Route path="/tasks" element={<Tasks />} />
          <Route path="/issues" element={<Issues />} />
          <Route path="/pr-reviews" element={<PrReviews />} /> {/* 077 Task 11 */}
          <Route path="/worktrees" element={<Worktrees />} />
          <Route path="/workspace" element={<Workspace />} />
          <Route path="/workspace/s/:runId" element={<Workspace />} />
          <Route path="/workspace/w/:key" element={<Workspace />} />
          <Route path="/runs/:runId" element={<RunDetail />} />
          <Route path="/tasks/:taskId" element={<TaskDetail />} />
          <Route path="/tasks/:taskId/plan" element={<PlanPage />} /> {/* M4 Task 19 */}
          <Route path="/tasks/:taskId/report" element={<ReportPage />} /> {/* P1 Task 10 */}
          <Route path="/stack-reviews/:reviewId" element={<StackReviewPage />} /> {/* M4b Task 16 */}
        </Route>
        {/* 047 Task 8: Jam, two panes (a new jam, or a stored one) */}
        <Route path="/jam" element={<Jam />} />
        <Route path="/jam/:jamId" element={<Jam />} />
        <Route path="/inbox" element={<Redirect to="/" />} />
        <Route path="/questions" element={<Redirect to="/" />} />
        {/* end P2e Task 5 */}
        <Route path="/questions/:questionId" element={<QuestionPage />} />
        <Route path="/tasks/new" element={<HomeTabs />} /> {/* repolish Task 6; P2e Task 5: the sheet opens over Home */}
        <Route path="/improve" element={<Redirect to="/settings/improve" />} /> {/* P5a Task 8 */}
        <Route path="/personas" element={<Redirect to="/settings/agents" />} />
        {/* P2e Task 9 */}
        <Route path="/settings" element={<SettingsLayout />}>
          <Route index element={<SettingsHome />} />
          <Route path="general" element={<General />} />
          <Route path="access" element={<Redirect to="/settings/general" />} />
          {/* Pair Task 24 */}
          <Route path="integrations" element={<Integrations />} />
          <Route path="connections" element={<Redirect to="/settings/integrations" />} />
          {/* end Pair Task 24 */}
          <Route path="repositories" element={<Repositories />} />
          <Route path="permissions" element={<Redirect to="/settings/repositories" />} />
          <Route path="agents" element={<AgentsSettings />} />
          <Route path="accounts" element={<AccountsSettings />} />
          <Route path="improve" element={<Improve />} /> {/* P5a Task 8 */}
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
