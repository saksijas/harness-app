// 050 Task 3 (spec 2026-11-03-048-050 §5, D7): "what is going on", at the
// top of every task page and every agent view of a run. Every sentence is
// Core's; only Explain's answer is a model's, and it says so.
import { useState } from "react";
import { Link } from "react-router";
import { useExplain, useExplainAnswer, useRecoveryAction, useSituation, useStartOver } from "../../api/situation";
import { CONFIRMS, cardButtons, kindChip } from "../../lib/situation";
import { ConfirmDialog, useConfirm } from "../ConfirmDialog";

export function SituationCard({ taskId, runId }: { taskId: string; runId?: string | null }) {
  const situation = useSituation(taskId);
  const explain = useExplain();
  const [askId, setAskId] = useState<string | null>(null);
  const answer = useExplainAnswer(askId);
  const recover = useRecoveryAction(taskId); // 050 Task 7
  const { confirm, dialog } = useConfirm();
  // 050 Task 10: Start over, with the plan choice for a composed task (D9)
  const startOver = useStartOver(taskId);
  const [starting, setStarting] = useState(false);
  const [keepPlan, setKeepPlan] = useState(true);
  const s = situation.data;
  if (!s) return null;
  const why = s.why_stopped;
  const subject = runId ?? s.subject_run_id;
  return (
    <section className="situation-card" aria-label="What is going on" data-kind={why?.kind ?? "live"}>
      <p className="situation-now">{s.doing_now}</p>
      {why && (
        <div className="situation-why">
          <span className="situation-chip" data-tone={kindChip(why.kind).tone}>
            {kindChip(why.kind).text}
          </span>
          <span>{why.text}</span>
          {why.command && (
            <p className="situation-command small">
              <code>$ {why.command}</code>
              {why.exit_code !== null && <span className="muted"> exit {why.exit_code}</span>}
            </p>
          )}
        </div>
      )}
      {s.done_so_far.length > 0 && (
        <ul className="situation-done small" aria-label="Done so far">
          {s.done_so_far.map((line) => (
            <li key={line}>{line}</li>
          ))}
        </ul>
      )}
      {s.restarted_as && (
        <p className="small">
          Started over as{" "}
          <Link to={`/tasks/${encodeURIComponent(s.restarted_as.task_id)}`}>{s.restarted_as.title}</Link>
        </p>
      )}
      {s.restarted_from && (
        <p className="small">
          A new attempt of{" "}
          <Link to={`/tasks/${encodeURIComponent(s.restarted_from.task_id)}`}>{s.restarted_from.title}</Link>
        </p>
      )}
      <div className="situation-actions">
        {/* 050 Task 7: Retry, Resume; Task 10: Start over */}
        {cardButtons(s.actions).map((b) => (
            <button
              key={b.name}
              type="button"
              className={b.disabled ? "ghost" : "primary"}
              disabled={b.disabled || recover.isPending}
              title={b.title}
              aria-describedby={b.disabled ? `why-${b.name}` : undefined}
              onClick={() => {
                if (b.name === "start_over") {
                  setKeepPlan(true);
                  setStarting(true);
                  return;
                }
                const name = b.name;
                void confirm(CONFIRMS[name]).then((ok) => ok && recover.mutate(name));
              }}
            >
              {b.label}
            </button>
          ))}
        {subject && (
          <button
            type="button"
            className="ghost"
            disabled={explain.isPending || answer.data?.state === "running"}
            onClick={() => explain.mutate(subject, { onSuccess: (got) => setAskId(got.ask_id) })}
          >
            Explain
          </button>
        )}
      </div>
      {cardButtons(s.actions)
        .filter((b) => b.disabled && b.title)
        .map((b) => (
          <p key={b.name} id={`why-${b.name}`} className="small muted situation-why-not">
            {b.label}: {b.title}
          </p>
        ))}
      {recover.isError && <p className="small situation-error">{(recover.error as Error).message}</p>}
      {startOver.isError && <p className="small situation-error">{(startOver.error as Error).message}</p>}
      {startOver.data?.warnings.map((w) => (
        <p key={w} className="small situation-error">
          {w}
        </p>
      ))}
      <ConfirmDialog
        open={starting}
        onOpenChange={setStarting}
        title={CONFIRMS.start_over.title}
        confirmLabel={CONFIRMS.start_over.confirmLabel}
        onConfirm={() => startOver.mutate(s.kind === "composed" ? keepPlan : null)}
        consequence={
          <>
            {CONFIRMS.start_over.consequence}
            {s.kind === "composed" && (
              <label className="situation-keep-plan">
                <input type="checkbox" checked={keepPlan} onChange={(e) => setKeepPlan(e.target.checked)} /> Keep the
                approved plan (clear it to plan again)
              </label>
            )}
          </>
        }
      />
      {explain.isError && <p className="small situation-error">{(explain.error as Error).message}</p>}
      {dialog}
      {askId && (
        <div className="situation-explain">
          <p className="small muted">model summary</p>
          {answer.data?.text ? (
            <p className="situation-explain-text">{answer.data.text}</p>
          ) : (
            <p className="small muted">{answer.data?.state === "failed" ? "No answer." : "Writing a summary…"}</p>
          )}
        </div>
      )}
    </section>
  );
}
