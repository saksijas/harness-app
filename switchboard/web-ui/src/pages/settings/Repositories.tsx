// repolish Task 21
import { useRepos } from "../../api/queries";
import { AddRepo } from "../../components/AddRepo";
import { RepoDelivery } from "../Settings"; // M4 Task 19
import { ErrorNotice } from "../../components/Notice";
import { Permissions } from "./Permissions"; // P2e Task 9: presets live with their repositories

export function Repositories() {
  const repos = useRepos();
  // P2e Task 9: when every repo has the same checks, say so once per repo instead of repeating them
  const checks = (repos.data ?? []).map((r) => JSON.stringify(r.validation ?? null));
  const sameChecks = checks.length > 1 && checks.every((c) => c === checks[0]);
  return (
    <>
    <section className="card">
      <h2 id="repos-heading">Configured repositories</h2>
      {repos.isError && <ErrorNotice error={repos.error} onRetry={() => void repos.refetch()} />}
      {repos.data &&
        (repos.data.length === 0 ? (
          <p className="muted">No repositories configured.</p>
        ) : (
          <table aria-labelledby="repos-heading">
            <thead>
              <tr>
                <th>Repository</th>
                <th>Default branch</th>
              </tr>
            </thead>
            <tbody>
              {repos.data.map((r) => (
                <tr key={r.alias}>
                  <td>{r.alias}</td>
                  <td>{r.default_branch}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ))}
      {repos.data?.map((r) => <RepoDelivery key={r.alias} repo={r} sameChecks={sameChecks && r.alias !== repos.data?.[0]?.alias} />)}
      <AddRepo />
    </section>
    <Permissions />
    </>
  );
}
// end repolish Task 21
