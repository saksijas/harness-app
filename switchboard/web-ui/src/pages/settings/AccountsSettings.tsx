// P2e Task 9
import { AccountsCard } from "../Settings";

export function AccountsSettings({ checkPollMs }: { checkPollMs?: number } = {}) {
  return <AccountsCard checkPollMs={checkPollMs} />;
}
