// P2e Task 9
import { useState } from "react";
import { useMe } from "../../api/queries";
import { ErrorNotice } from "../../components/Notice";
import { readThemeChoice, setThemeChoice, type ThemeChoice } from "../../lib/theme";

const CHOICES: { value: ThemeChoice; label: string }[] = [
  { value: "system", label: "System" },
  { value: "light", label: "Light" },
  { value: "dark", label: "Dark" },
];

/** System follows the device; Light and Dark force it. Saved on this device. */
function Appearance() {
  const [choice, setChoice] = useState<ThemeChoice>(readThemeChoice);
  return (
    <section aria-labelledby="appearance-heading">
      <h2 id="appearance-heading">Appearance</h2>
      <div role="radiogroup" aria-labelledby="appearance-heading" className="theme-choice">
        {CHOICES.map((c) => (
          <label key={c.value} className="theme-option">
            <input
              type="radio"
              name="theme"
              checked={choice === c.value}
              onChange={() => {
                setThemeChoice(c.value);
                setChoice(c.value);
              }}
            />{" "}
            {c.label}
          </label>
        ))}
      </div>
      <p className="muted small">System follows your device. The choice is kept on this device.</p>
    </section>
  );
}

/** Who is looking, the look of the app, and where alerts go. Access is Tailscale only. */
export function General() {
  const me = useMe();
  return (
    <>
      <section aria-labelledby="account-heading">
        <h2 id="account-heading">Account</h2>
        {me.isError && <ErrorNotice error={me.error} onRetry={() => void me.refetch()} />}
        {me.data && <p>You're signed in as {me.data.email} via Tailscale.</p>}
        <p className="muted small">Switchboard {__APP_VERSION__}</p>
      </section>
      <Appearance />
      <section aria-labelledby="notifications-heading">
        <h2 id="notifications-heading">Notifications</h2>
        <p className="muted">
          Questions and approvals can also reach you in Telegram. It is set up in the config file, not here.
        </p>
      </section>
    </>
  );
}
