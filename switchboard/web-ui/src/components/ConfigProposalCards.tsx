// config proposals: switchboard.yaml changes the orchestrator proposed,
// waiting for the operator (core/config_proposals.py; the grant proposal's
// pattern). Each is one decision card: the orchestrator's reason, Core's
// "This changes a security setting" line, the whole unified diff, then Apply
// and Dismiss. Every text is Core's, rendered as React text.
//
// Nothing is approved unseen (Pair Task 26's rule): the diff is shown in full,
// never in a capped scroll box, and a diff longer than REVIEW_LINES starts
// folded with Review in Apply's place; Apply appears only once it is open.
import { useState } from "react";
import { useConfigAnswer, useConfigProposals } from "../api/queries";
import type { ConfigProposal } from "../api/types";
import { DecisionCard, type DecisionChoice } from "./DecisionCard";
import { ErrorNotice } from "./Notice";

export const REVIEW_LINES = 30;

function lineClass(line: string): string {
  if (line.startsWith("+++") || line.startsWith("---")) return "diff-file";
  if (line.startsWith("@@")) return "diff-hunk";
  if (line.startsWith("+")) return "diff-add";
  if (line.startsWith("-")) return "diff-del";
  return "";
}

function Diff({ text }: { text: string }) {
  return (
    <pre className="config-diff" data-testid="config-diff">
      {text.split("\n").map((line, i) => (
        <span key={i} className={lineClass(line)}>
          {line}
          {"\n"}
        </span>
      ))}
    </pre>
  );
}

function ProposalCard({ proposal, onAnswered }: { proposal: ConfigProposal; onAnswered: (note: string) => void }) {
  const answer = useConfigAnswer();
  const long = proposal.diff_lines > REVIEW_LINES;
  const [open, setOpen] = useState(!long);
  const busy = answer.isPending || answer.isSuccess;
  const send = (apply: boolean) => {
    if (busy) return;
    answer.mutate({ id: proposal.id, apply }, { onSuccess: (note) => onAnswered(note) });
  };
  const choices: DecisionChoice[] = [{ label: "Dismiss", tone: "danger", onChoose: () => send(false) }];
  choices.push(
    open
      ? { label: "Apply", tone: "primary", onChoose: () => send(true) }
      : { label: `Review the whole diff (${proposal.diff_lines} lines)`, tone: "primary", onChoose: () => setOpen(true) },
  );
  return (
    <div className="approval-wrap" data-config-proposal-id={proposal.id}>
      <DecisionCard
        kind="config"
        avatar={{ role: null, status: "needs_you" }}
        title="The orchestrator proposes a change to switchboard.yaml"
        body={
          <>
            <p className="muted small orchestrator-note">Orchestrator&apos;s reason: {proposal.reason || "(none given)"}</p>
            {proposal.security_line && (
              <p className="config-security" role="note">
                {proposal.security_line}: {proposal.sensitive.join(", ")}.
              </p>
            )}
            {open ? (
              <Diff text={proposal.diff} />
            ) : (
              <p className="muted small">
                Changes {proposal.keys.join(", ")}. Read the whole diff before you apply it.
              </p>
            )}
            <p className="muted small">
              Apply writes it (the old file is kept as a backup); it takes effect on the next daemon restart.
              Dismiss changes nothing.
            </p>
          </>
        }
        choices={choices}
      />
      {answer.error && <ErrorNotice error={answer.error} />}
    </div>
  );
}

export function ConfigProposalCards() {
  const q = useConfigProposals();
  const [note, setNote] = useState("");
  const pending = q.data?.pending ?? [];
  if (pending.length === 0 && !note) return null;
  return (
    <section aria-label="Settings changes waiting for you" className="config-proposals">
      {pending.map((p) => (
        <ProposalCard key={p.id} proposal={p} onAnswered={setNote} />
      ))}
      {note && (
        <p role="status" className="muted small">
          {note}
        </p>
      )}
    </section>
  );
}
// end config proposals
