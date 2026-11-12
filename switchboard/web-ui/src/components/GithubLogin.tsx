import { useGithub } from "../api/queries";
import { ErrorNotice } from "./Notice";

/** The daemon's GitHub login (M3c github login): signed in as whom, or the
 * exact CLI command to run. The login is CLI-only (`switchboard github
 * login`): the token never passes through the web app, so there is no form
 * or button here. Only the named fields are shown. */
export function GithubLogin() {
  const gh = useGithub();
  const data = gh.data;
  return (
    <section aria-labelledby="github-heading" className="card github-login">
      <h2 id="github-heading">GitHub</h2>
      {/* repolish Task 22 */}
      {gh.isError && (
        <ErrorNotice tone="info" error={gh.error} prefix="GitHub status could not be read: " />
      )}
      {!gh.isError &&
        data &&
        (data.signed_in ? (
          <p>Connected as @{data.login ?? "(unknown login)"}</p>
        ) : (
          <>
            <p>
              {data.configured ? "GitHub isn't connected." : "GitHub isn't set up yet."} Connect it
              to add repositories and open pull requests.
            </p>
            {data.fix && (
              <details className="manual">
                <summary>Set up manually</summary>
                <p className="muted small">
                  Run this in a terminal on the host (the login never goes through the
                  dashboard):
                </p>
                <pre className="command">
                  <code>{data.fix}</code>
                </pre>
              </details>
            )}
          </>
        ))}
      {/* end repolish Task 22 */}
    </section>
  );
}
