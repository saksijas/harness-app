// P2e Task 9
import type { CheckPoll } from "../../api/queries";
import { AccountsCard } from "../Settings";

export function AccountsSettings({ checkPoll }: { checkPoll?: CheckPoll } = {}) {
  return <AccountsCard checkPoll={checkPoll} />;
}
