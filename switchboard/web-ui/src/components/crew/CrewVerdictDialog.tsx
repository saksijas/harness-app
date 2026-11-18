// 088 T10 (spec §6): the confirm before a verdict approval. It shows what the
// refresh job last read of the PR (class, title, head sha, diff stat; a read
// never runs gh); the server re-checks the head before it posts.
import type { CrewAsk } from "../../api/crewDesk";
import { ConfirmDialog } from "../ConfirmDialog";

export function CrewVerdictDialog({
  ask,
  onClose,
  onConfirm,
}: {
  ask: CrewAsk | null;
  onClose: () => void;
  onConfirm: (ask: CrewAsk) => void;
}) {
  const v = ask?.verdict ?? null;
  const read = !!v && v.head_sha !== null && v.head_sha !== undefined;
  const moved = read && !v.head_sha!.toLowerCase().startsWith(v.sha.toLowerCase());
  const stat =
    read && v.additions !== null && v.deletions !== null
      ? `+${v.additions} −${v.deletions} · ${v.changed_files ?? 0} ${v.changed_files === 1 ? "file" : "files"}`
      : null;
  return (
    <ConfirmDialog
      open={ask !== null}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
      title="Approve the verdict?"
      confirmLabel="Approve verdict"
      onConfirm={() => ask && onConfirm(ask)}
      consequence={
        v ? (
          <>
            <span className="crew-verdict-line">
              #{v.pr}
              {v.title ? ` ${v.title}` : ""}
            </span>
            <span className="crew-verdict-line">Class: {v.cls}</span>
            <span className="crew-verdict-line crew-num">
              Asked at {v.sha}
              {read && ` · head ${v.head_sha!.slice(0, 7)}`}
            </span>
            {stat && <span className="crew-verdict-line crew-num">{stat}</span>}
            {!read && <span className="crew-verdict-line">The PR's details are not read yet.</span>}
            {moved && <span className="crew-verdict-line">The PR changed since this ask, so the approval will be refused.</span>}
            <span className="crew-verdict-line">This approves the PR on GitHub under your own login.</span>
          </>
        ) : null
      }
    />
  );
}
