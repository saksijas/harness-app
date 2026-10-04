import { useGithub } from "../api/queries";

/** The daemon's GitHub login (M3c github login): signed in as whom, or the
 * exact CLI command to run. The login is CLI-only (`switchboard github
 * login`): the token never passes through the web app, so there is no form
 * or button here. Only the named fields are shown. */
export function GithubLogin() {
  const gh = useGithub();
  const data = gh.data;
  return (
    <section aria-labelledby="github-heading" className="github-login">
      <h2 id="github-heading">GitHub</h2>
      {gh.isError && (
        <p className="muted small">GitHub status could not be read: {gh.error.message}</p>
      )}
      {data &&
        (data.signed_in ? (
          <p>GitHub: signed in as {data.login ?? "(unknown login)"}</p>
        ) : (
          <>
            <p>GitHub: {data.configured ? "not signed in" : "not set up"}</p>
            {data.fix && (
              <>
                <p className="muted small">
                  Run this in a terminal on the host (the login never goes through the
                  dashboard):
                </p>
                <pre className="command">
                  <code>{data.fix}</code>
                </pre>
              </>
            )}
          </>
        ))}
    </section>
  );
}
