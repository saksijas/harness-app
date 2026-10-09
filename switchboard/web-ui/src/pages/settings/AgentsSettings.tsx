// repolish Task 21
import { Personas } from "../Personas";
import { AccountsCard } from "../Settings";

/** Personas (Phase 0) and the Accounts card. */
export function AgentsSettings({ checkPollMs }: { checkPollMs?: number } = {}) {
  return (
    <>
      <Personas />
      <AccountsCard checkPollMs={checkPollMs} />
    </>
  );
}
// end repolish Task 21
