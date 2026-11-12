// P2e Task 9
import { useState } from "react";
import { useMe } from "../../api/queries";
import { ErrorNotice } from "../../components/Notice";
import { PushToggle } from "../../components/PushToggle"; // 086 T8
import { type LookChoice, readLookChoice, setLookChoice } from "../../lib/look"; // 048 Task 7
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
    <section className="card" aria-labelledby="appearance-heading">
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

// 048 Task 7 (spec §4): how the chats read, on this device
const LOOKS: { value: LookChoice; label: string }[] = [
  { value: "auto", label: "Auto (terminal on desktop, hybrid on phones)" },
  { value: "terminal", label: "Terminal" },
  { value: "hybrid", label: "Hybrid" },
];

function ChatLook() {
  const [choice, setChoice] = useState<LookChoice>(readLookChoice);
  return (
    <section className="card" aria-labelledby="look-heading">
      <h2 id="look-heading">Chat look</h2>
      <div role="radiogroup" aria-labelledby="look-heading" className="theme-choice">
        {LOOKS.map((c) => (
          <label key={c.value} className="theme-option">
            <input
              type="radio"
              name="look"
              checked={choice === c.value}
              onChange={() => {
                setLookChoice(c.value);
                setChoice(c.value);
              }}
            />{" "}
            {c.label}
          </label>
        ))}
      </div>
      <p className="muted small">
        Terminal sets the chat, the session transcripts and Agents in a monospace font, like a terminal. Hybrid is the
        lighter look. The choice is kept on this device.
      </p>
    </section>
  );
}
// end 048 Task 7

/** Who is looking, the look of the app, and where alerts go. Access is Tailscale only. */
export function General() {
  const me = useMe();
  return (
    <>
      <section className="card" aria-labelledby="account-heading">
        <h2 id="account-heading">Account</h2>
        {me.isError && <ErrorNotice error={me.error} onRetry={() => void me.refetch()} />}
        {me.data && <p>You're signed in as {me.data.email} via Tailscale.</p>}
        <p className="muted small">Switchboard {__APP_VERSION__}</p>
      </section>
      <Appearance />
      <ChatLook /> {/* 048 Task 7 */}
      <section className="card" aria-labelledby="notifications-heading">
        <h2 id="notifications-heading">Notifications</h2>
        <p className="muted">
          If Telegram is set up in the config file, questions and approvals can also reach you there.
        </p>
        {/* 086 T8 */}
        <PushToggle />
        {/* end 086 T8 */}
      </section>
    </>
  );
}
