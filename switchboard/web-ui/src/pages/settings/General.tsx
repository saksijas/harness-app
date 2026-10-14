// repolish Task 21
import { useMe } from "../../api/queries";
import { ErrorNotice } from "../../components/Notice";

/** Who is looking and which build this is. Access is Tailscale only. */
export function General() {
  const me = useMe();
  return (
    <section aria-label="Access">
      {me.isError && <ErrorNotice error={me.error} onRetry={() => void me.refetch()} />}
      {me.data && <p>You're signed in as {me.data.email} via Tailscale.</p>}
      <h2>App</h2>
      <p className="muted small">Switchboard {__APP_VERSION__}</p>
    </section>
  );
}
// end repolish Task 21
