// repolish Task 21
import { GithubLogin } from "../../components/GithubLogin"; // M3c github login
import { GitHubIssuesCard } from "../../components/GitHubIssuesCard"; // P2b Task 10
import { LinearCard } from "../../components/LinearCard"; // M4L Task 12

export function Connections() {
  return (
    <section>
      <GithubLogin />
      <LinearCard />
      <GitHubIssuesCard /> {/* P2b Task 10 */}
    </section>
  );
}
// end repolish Task 21
