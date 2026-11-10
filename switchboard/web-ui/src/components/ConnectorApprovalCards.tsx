// Connectors Task 8: the orchestrator's connector writes waiting for the
// operator (core/connector_approvals.py). Each is one decision card with
// Allow and Deny: no "Always allow", every write is asked. The connector,
// the tool and the input lines come from the server and are shown as text.
import { useConnectorAnswer, useConnectorApprovals } from "../api/queries";
import type { ConnectorApproval } from "../api/types";
import { DecisionCard } from "./DecisionCard";
import { ErrorNotice } from "./Notice";

function ConnectorCard({ approval }: { approval: ConnectorApproval }) {
  const answer = useConnectorAnswer();
  // 075 Task 3: one answer at a time; after a success nothing more is sent
  // until the refetch drops the card (as ApprovalCard)
  const busy = answer.isPending || answer.isSuccess;
  const send = (allow: boolean) => {
    if (!busy) answer.mutate({ id: approval.id, allow });
  };
  return (
    <div className="approval-wrap" data-connector-approval-id={approval.id}>
      <DecisionCard
        kind="grant"
        busy={busy} // 075 Task 3
        avatar={{ role: null, status: "needs_you" }}
        title={`The orchestrator wants to write to ${approval.connector}`}
        body={
          <>
            <p className="small approval-heading">
              <code>{approval.tool}</code>
            </p>
            {approval.lines.length > 0 && <pre className="input">{approval.lines.join("\n")}</pre>}
            <p className="muted small">Allow runs this one call; Deny refuses it.</p>
          </>
        }
        choices={[
          { label: "Deny", tone: "danger", onChoose: () => send(false) },
          { label: "Allow", tone: "primary", onChoose: () => send(true) },
        ]}
      />
      {answer.error && <ErrorNotice error={answer.error} />}
    </div>
  );
}

export function ConnectorApprovalCards() {
  const q = useConnectorApprovals();
  const pending = q.data?.pending ?? [];
  if (pending.length === 0) return null;
  return (
    <section aria-label="Connector writes waiting for you" className="connector-approvals">
      {pending.map((a) => (
        <ConnectorCard key={a.id} approval={a} />
      ))}
    </section>
  );
}
