// 086 T7 (spec §7, R48): the shell's banner when notifications are not going
// out. It shows on Core's `fail` only (never `warn` or info), names the first
// failing check, and links to Settings › Integrations. It is the channel that
// does not depend on Telegram. A failed read of the health shows nothing:
// the stale banner already says the dashboard lost the daemon.
import { Link } from "react-router";
import { firstFailing, useNotifyHealth } from "../api/notify";
import { Notice } from "./Notice";

export function NotifyBanner() {
  const { data } = useNotifyHealth();
  if (data?.status !== "fail") return null;
  const first = firstFailing(data);
  return (
    <div className="notify-banner">
      <Notice
        tone="warning"
        action={
          <Link className="tap-link" to="/settings/integrations">
            Check them
          </Link>
        }
      >
        Notifications are not going out{first ? `: ${first.words}` : ""}.
      </Notice>
    </div>
  );
}
