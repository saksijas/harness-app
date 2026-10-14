// repolish Task 21
import { useRepos } from "../../api/queries";
import { AddRepo } from "../../components/AddRepo";
import { RepoDelivery } from "../Settings"; // M4 Task 19
import { ErrorNotice } from "../../components/Notice";

export function Repositories() {
  const repos = useRepos();
  return (
    <section>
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
      {repos.data?.map((r) => <RepoDelivery key={r.alias} repo={r} />)}
      <AddRepo />
    </section>
  );
}
// end repolish Task 21
