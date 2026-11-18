// 088 T10 (spec §3, §6): one crew ask as a DecisionCard. Choices: Apply
// default (a T1 with a default), Answer (a text box in the body), Skip (088
// T18: on the same row); a verdict ask has Approve verdict only. Another
// person's ask has no choices ("Theirs to rule."). Take recommendation, Forward and Reverse are
// dropped (088 R2), whatever the API still lists.
import { useEffect, useRef, useState } from "react";
import { ageText, askTitle, type CrewAsk, type CrewGroup } from "../../api/crewDesk";
import type { Status } from "../../lib/status";
import { DecisionCard, type DecisionChoice } from "../DecisionCard";
import { ErrorNotice, Notice } from "../Notice";
import { Button } from "../ui";

const STATUS: Record<CrewGroup, Status> = {
  t2: "needs_you",
  past_due: "needs_you",
  open: "waiting",
  alarms: "stuck",
  decided: "done",
};

export function CrewAskCard({
  ask,
  group,
  mine,
  busy,
  error,
  picked,
  onPick,
  onDefault,
  onAnswer,
  onSkip,
  onVerdict,
}: {
  ask: CrewAsk;
  group: CrewGroup;
  mine: boolean;
  busy: boolean;
  /** A refusal in crew's words, or a failed call. */
  error: unknown;
  /** Set when the ask may join a bulk Apply defaults. */
  picked?: boolean;
  onPick?: (on: boolean) => void;
  onDefault: () => void;
  /** Resolves true once ruled; the text is kept when it was refused or failed. */
  onAnswer: (text: string) => Promise<boolean>;
  onSkip: () => void;
  onVerdict: () => void;
}) {
  const [answering, setAnswering] = useState(false);
  const [text, setText] = useState("");
  const body = useRef<HTMLDivElement>(null);
  const backToAnswer = useRef(false);
  // The Answer button leaves while the box is open: focus goes to the box,
  // and back to Answer when it closes.
  useEffect(() => {
    const card = body.current?.closest("article");
    if (answering) card?.querySelector<HTMLTextAreaElement>("textarea")?.focus();
    else if (backToAnswer.current) {
      backToAnswer.current = false;
      [...(card?.querySelectorAll<HTMLButtonElement>(".action-choices button") ?? [])].find((b) => b.textContent === "Answer")?.focus();
    }
  }, [answering]);
  const close = () => {
    backToAnswer.current = true;
    setAnswering(false);
  };
  // an ask crew cannot name (no ask id, issue or subject) gets no action
  const named = !!(ask.ask_id ?? ask.issue ?? ask.subject);
  const can = (a: string) => mine && named && (ask.actions as string[]).includes(a);
  const verdict = can("verdict") && ask.verdict;
  const choices: DecisionChoice[] = [];
  if (verdict) {
    choices.push({ label: "Approve verdict", tone: "primary", onChoose: onVerdict });
  } else if (!answering) {
    if (can("default")) choices.push({ label: "Apply default", tone: "primary", onChoose: onDefault });
    if (can("answer")) choices.push({ label: "Answer", tone: can("default") ? undefined : "primary", onChoose: () => setAnswering(true) });
    // 088 T18: Skip is the third choice, on the buttons' row (it sat alone
    // under them as a "more" row)
    if (can("skip")) choices.push({ label: "Skip", onChoose: onSkip });
  }
  const age = ageText(ask.age_hours);
  const id = ask.ask_id ?? ask.issue ?? "ask";
  return (
    <DecisionCard
      kind="crew_ask"
      avatar={{ role: ask.person, status: STATUS[group] }}
      title={askTitle(ask)}
      choices={choices}
      busy={busy}
      body={
        <div className="crew-ask-body" ref={body}>
          <p>{ask.question}</p>
          {ask.default && <p className="muted small">Default: {ask.default}</p>}
          {(ask.verdict || age || ask.by_date) && (
            <p className="muted small crew-num">
              {[ask.verdict && `PR #${ask.verdict.pr} · ${ask.verdict.cls}`, age, ask.by_date && `due ${ask.by_date}`]
                .filter(Boolean)
                .join(" · ")}
            </p>
          )}
          {ask.url && (
            <p className="small">
              <a href={ask.url} target="_blank" rel="noreferrer noopener">
                Open {ask.issue ?? "the ask"} in Linear<span className="sr-only"> (opens in a new tab)</span>
              </a>
            </p>
          )}
          {!mine && <p className="muted small">Theirs to rule.</p>}
          {onPick && (
            <label className="crew-ask-pick">
              <input type="checkbox" checked={!!picked} onChange={(e) => onPick(e.target.checked)} disabled={busy} />
              Pick for Apply defaults
            </label>
          )}
          {answering && (
            <form
              className="crew-ask-answer"
              onSubmit={(event) => {
                event.preventDefault();
                const answer = text.trim();
                if (!answer) return;
                void onAnswer(answer).then((ok) => {
                  if (!ok) return;
                  setText("");
                  close();
                });
              }}
            >
              <label htmlFor={`crew-answer-${id}`}>Your answer</label>
              <textarea
                id={`crew-answer-${id}`}
                rows={3}
                maxLength={8000}
                value={text}
                onChange={(event) => setText(event.target.value)}
              />
              <div className="crew-ask-answer-actions">
                <Button type="submit" variant="primary" loading={busy} disabled={busy || !text.trim()}>
                  Send answer
                </Button>
                <Button onClick={close}>Cancel</Button>
              </div>
            </form>
          )}
          {typeof error === "string" ? (
            <Notice tone="error" title="Crew refused">
              {error}
            </Notice>
          ) : error ? (
            <ErrorNotice error={error} title="Could not rule" />
          ) : null}
        </div>
      }
    />
  );
}
