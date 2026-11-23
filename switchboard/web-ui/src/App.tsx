import { Suspense, lazy, type ComponentType } from "react";
import { Navigate, Route, Routes, useLocation } from "react-router";
import { ChunkErrorBoundary } from "./components/ChunkErrorBoundary"; // 083 F1 fix
import { RouteFallback } from "./components/RouteFallback"; // 083 F1/T1
import { AppShell } from "./components/AppShell"; // repolish Task 4
import { HomeTabs } from "./pages/HomeTabs"; // nav reorganize
import { AgentsLayout } from "./pages/AgentsLayout"; // nav reorganize
// repolish Task 21
import { SettingsLayout } from "./pages/settings/SettingsLayout";
// end repolish Task 21

// 083 F1/T1: every page but the shell, Home and the two layouts is its own chunk
const page = <K extends string>(load: () => Promise<Record<K, ComponentType>>, name: K) =>
  lazy(() => load().then((m) => ({ default: m[name] })));
const ChatPage = page(() => import("./pages/ChatPage"), "ChatPage"); // chat-agents
const PlanPage = page(() => import("./pages/PlanPage"), "PlanPage"); // M4 Task 19
const QuestionPage = page(() => import("./pages/Questions"), "QuestionPage");
const Tasks = page(() => import("./pages/Tasks"), "Tasks"); // P2e Task 5
const Agents = page(() => import("./pages/Agents"), "Agents"); // 048 Task 5
const PrReviews = page(() => import("./pages/PrReviews"), "PrReviews"); // 077 Task 11
const Spend = page(() => import("./pages/Spend"), "Spend"); // 056 Task 6
const AgentView = page(() => import("./pages/AgentView"), "AgentView"); // 048 Task 6
const Issues = page(() => import("./pages/Issues"), "Issues"); // Pair Task 22
const RunDetail = page(() => import("./pages/RunDetail"), "RunDetail");
const Advanced = page(() => import("./pages/settings/Advanced"), "Advanced");
const AgentsSettings = page(() => import("./pages/settings/AgentsSettings"), "AgentsSettings");
const Integrations = page(() => import("./pages/settings/Integrations"), "Integrations"); // Pair Task 24: replaces Connections
const General = page(() => import("./pages/settings/General"), "General");
const Improve = page(() => import("./pages/Improve"), "Improve"); // P5a Task 8
const AccountsSettings = page(() => import("./pages/settings/AccountsSettings"), "AccountsSettings"); // P2e Task 9
const SettingsHome = page(() => import("./pages/settings/SettingsHome"), "SettingsHome"); // P2e Task 9
const Repositories = page(() => import("./pages/settings/Repositories"), "Repositories");
const StackReviewPage = page(() => import("./pages/StackReviewPage"), "StackReviewPage"); // M4b Task 16
const ReportPage = page(() => import("./pages/ReportPage"), "ReportPage"); // P1 Task 10
const TaskDetail = page(() => import("./pages/TaskDetail"), "TaskDetail");
const Worktrees = page(() => import("./pages/Worktrees"), "Worktrees"); // Pair Task 23
const Workspace = page(() => import("./pages/Workspace"), "Workspace"); // workspace Task 5
const Jam = page(() => import("./pages/Jam"), "Jam"); // 047 Task 8
const DevGallery = page(() => import("./pages/DevGallery"), "DevGallery"); // 083 T3
const Changes = page(() => import("./pages/Changes"), "Changes"); /* 086 T3 */
const DocPages = page(() => import("./pages/DocPages"), "DocPages"); /* 087 T9 */
const CrewDesk = page(() => import("./pages/CrewDesk"), "CrewDesk"); /* 088 T10 */
const MyPrs = page(() => import("./pages/MyPrs"), "MyPrs"); /* 090 Task 7 */
// end 083

// repolish Task 4
function Redirect({ to }: { to: string }) {
  const { search, hash } = useLocation();
  return <Navigate replace to={`${to}${search}${hash}`} />;
}

export function App() {
  const { pathname } = useLocation(); // 083 F1 fix
  return (
    <AppShell>
      <ChunkErrorBoundary resetKey={pathname}> {/* 083 F1 fix */}
      <Suspense fallback={<RouteFallback />}> {/* 083 F1/T1 */}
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
          <Route path="/my-prs" element={<MyPrs />} /> {/* 090 Task 7 */}
          <Route path="/worktrees" element={<Worktrees />} />
          <Route path="/workspace" element={<Workspace />} />
          <Route path="/workspace/s/:runId" element={<Workspace />} />
          <Route path="/workspace/w/:key" element={<Workspace />} />
          <Route path="/runs/:runId" element={<RunDetail />} />
          <Route path="/tasks/:taskId" element={<TaskDetail />} />
          <Route path="/tasks/:taskId/plan" element={<PlanPage />} /> {/* M4 Task 19 */}
          <Route path="/tasks/:taskId/report" element={<ReportPage />} /> {/* P1 Task 10 */}
          <Route path="/tasks/:taskId/changes" element={<Changes />} /> {/* 086 T3 */}
          <Route path="/stack-reviews/:reviewId" element={<StackReviewPage />} /> {/* M4b Task 16 */}
        </Route>
        <Route path="/_dev/gallery" element={<DevGallery />} /> {/* 083 T3: dev-only, unlinked; in the build so `vite preview` serves it */}
        {/* 047 Task 8: Jam, two panes (a new jam, or a stored one) */}
        <Route path="/jam" element={<Jam />} />
        <Route path="/crew/*" element={<CrewDesk />} /> {/* 088 T10 */}
        <Route path="/jam/:jamId" element={<Jam />} />
        <Route path="/docs/:docId" element={<DocPages />} /> {/* 087 T9 */}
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
      </Suspense>
      </ChunkErrorBoundary>
    </AppShell>
  );
}
// end repolish Task 4
