import { NavLink, Route, Routes } from "react-router";
import { useOverview } from "./api/queries";
import { useLiveStatus } from "./live/LiveEvents";
import { ChatPage } from "./pages/ChatPage"; // chat-agents
import { Overview } from "./pages/Overview";
import { NewTask } from "./pages/NewTask";
import { Personas } from "./pages/Personas";
import { PlanPage } from "./pages/PlanPage"; // M4 Task 19
import { QuestionPage, Questions } from "./pages/Questions";
import { RunDetail } from "./pages/RunDetail";
import { Settings } from "./pages/Settings";
import { StackReviewPage } from "./pages/StackReviewPage"; // M4b Task 16
import { TaskDetail } from "./pages/TaskDetail";

const LIVE_LABEL = { live: "live", connecting: "reconnecting…", offline: "offline" };

function Nav() {
  const overview = useOverview();
  const status = useLiveStatus();
  const pending = overview.data?.pending_questions ?? 0;
  return (
    <header className="top">
      <nav aria-label="Main">
        <NavLink to="/" end>
          Inbox
        </NavLink>
        <NavLink to="/questions">
          Questions{pending > 0 && <span className="count">{pending}</span>}
        </NavLink>
        <NavLink to="/chat">Chat</NavLink>
        <NavLink to="/tasks/new">New task</NavLink>
        <NavLink to="/personas">Personas</NavLink>
        <NavLink to="/settings">Settings</NavLink>
      </nav>
      <span className={`live live-${status}`} role="status" aria-label="Live updates">
        {LIVE_LABEL[status]}
      </span>
    </header>
  );
}

export function App() {
  return (
    <>
      <Nav />
      <main>
        <Routes>
          <Route path="/" element={<Overview />} />
          <Route path="/questions" element={<Questions />} />
          <Route path="/questions/:questionId" element={<QuestionPage />} />
          <Route path="/runs/:runId" element={<RunDetail />} />
          <Route path="/tasks/new" element={<NewTask />} />
          <Route path="/tasks/:taskId" element={<TaskDetail />} />
          <Route path="/tasks/:taskId/plan" element={<PlanPage />} /> {/* M4 Task 19 */}
          <Route path="/stack-reviews/:reviewId" element={<StackReviewPage />} /> {/* M4b Task 16 */}
          <Route path="/chat" element={<ChatPage />} /> {/* chat-agents */}
          <Route path="/personas" element={<Personas />} />
          <Route path="/settings" element={<Settings />} />
          <Route path="*" element={<p className="muted">Not found.</p>} />
        </Routes>
      </main>
    </>
  );
}
