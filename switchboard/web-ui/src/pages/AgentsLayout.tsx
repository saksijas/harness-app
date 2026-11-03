// nav reorganize: Agents is one place with four tabs. Every task, run, stack
// review, session, worktree and issue page renders inside this layout, so
// old links keep working and the tabs stay in reach.
import { Outlet, useLocation } from "react-router";
import { SectionTabs } from "../components/SectionTabs";

export function AgentsLayout() {
  const { pathname } = useLocation();
  const workspace = /^\/workspace(\/|$)/.test(pathname);
  const worktrees = /^\/worktrees(\/|$)/.test(pathname);
  const issues = /^\/issues(\/|$)/.test(pathname);
  return (
    <>
      <SectionTabs
        label="Agents sections"
        tabs={[
          { to: "/tasks", label: "Tasks", active: !workspace && !worktrees && !issues },
          { to: "/workspace", label: "Sessions", active: workspace },
          { to: "/worktrees", label: "Worktrees", active: worktrees },
          { to: "/issues", label: "Issues", active: issues },
        ]}
      />
      <Outlet />
    </>
  );
}
