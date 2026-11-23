// 056 Task 6: Spend (`/agents/spend`) is the second tab.
// nav reorganize: Agents is one place with tabs. 048 Task 5 (plan P1): All
// agents is the first tab (`/agents`, and an agent's view `/agents/:id`). Every task, run, stack
// review, session, worktree and issue page renders inside this layout, so
// old links keep working and the tabs stay in reach.
import { Outlet, useLocation } from "react-router";
import { Suspense } from "react"; // 083 F1/T1
import { RouteFallback } from "../components/RouteFallback"; // 083 F1/T1
import { SectionTabs } from "../components/SectionTabs";

export function AgentsLayout() {
  const { pathname } = useLocation();
  const workspace = /^\/workspace(\/|$)/.test(pathname);
  const worktrees = /^\/worktrees(\/|$)/.test(pathname);
  const issues = /^\/issues(\/|$)/.test(pathname);
  const spend = /^\/agents\/spend(\/|$)/.test(pathname); // 056 Task 6
  const prReviews = /^\/pr-reviews(\/|$)/.test(pathname); // 077 Task 11
  const myPrs = /^\/my-prs(\/|$)/.test(pathname); // 090 Task 7
  const all = !spend && /^\/agents(\/|$)/.test(pathname); // 048 Task 5
  return (
    <>
      <SectionTabs
        label="Runs sections" // 086 T4: the tab and the page agree (R29)
        tabs={[
          { to: "/agents", label: "All agents", active: all }, // 048 Task 5
          { to: "/agents/spend", label: "Spend", active: spend }, // 056 Task 6
          { to: "/tasks", label: "Tasks", active: !all && !spend && !workspace && !worktrees && !issues && !prReviews && !myPrs }, // 090 Task 7: myPrs
          { to: "/workspace", label: "Sessions", active: workspace },
          { to: "/worktrees", label: "Worktrees", active: worktrees },
          { to: "/issues", label: "Issues", active: issues },
          { to: "/pr-reviews", label: "PR reviews", active: prReviews }, // 077 Task 11
          { to: "/my-prs", label: "My PRs", active: myPrs }, // 090 Task 7
        ]}
      />
      <Suspense fallback={<RouteFallback />}>
        <Outlet />
      </Suspense>
    </>
  );
}
