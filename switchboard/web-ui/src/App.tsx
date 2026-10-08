import { Navigate, Route, Routes, useLocation } from "react-router";
import { AppShell } from "./components/AppShell"; // repolish Task 4
import { ChatPage } from "./pages/ChatPage"; // chat-agents
<<<<<<< HEAD
import { Overview } from "./pages/Overview";
=======
import { Agents } from "./pages/Agents"; // repolish Task 5
import { NewTask } from "./pages/NewTask";
>>>>>>> worktree-agent-ac01c405164e0f4e2
import { Personas } from "./pages/Personas";
import { PlanPage } from "./pages/PlanPage"; // M4 Task 19
import { QuestionPage, Questions } from "./pages/Questions";
import { RunDetail } from "./pages/RunDetail";
import { Settings } from "./pages/Settings";
import { StackReviewPage } from "./pages/StackReviewPage"; // M4b Task 16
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
        <Route path="/inbox" element={<Questions />} />
        <Route path="/agents" element={<Agents />} />
        <Route path="/questions" element={<Redirect to="/inbox" />} />
        <Route path="/questions/:questionId" element={<QuestionPage />} />
        <Route path="/runs/:runId" element={<RunDetail />} />
        <Route path="/tasks/new" element={<ChatPage />} /> {/* repolish Task 6: the sheet opens over the chat */}
        <Route path="/tasks/:taskId" element={<TaskDetail />} />
        <Route path="/tasks/:taskId/plan" element={<PlanPage />} /> {/* M4 Task 19 */}
        <Route path="/stack-reviews/:reviewId" element={<StackReviewPage />} /> {/* M4b Task 16 */}
        <Route path="/chat" element={<Redirect to="/" />} />
        <Route path="/personas" element={<Redirect to="/settings/agents" />} />
        <Route path="/settings" element={<Settings />} />
        <Route path="/settings/agents" element={<Personas />} />
        <Route path="*" element={<p className="muted">Not found.</p>} />
      </Routes>
    </AppShell>
  );
}
// end repolish Task 4
