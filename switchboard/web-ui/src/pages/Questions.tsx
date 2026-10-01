import { useState } from "react";
import { useParams } from "react-router";
import { ApiError } from "../api/client";
import { useInbox, useQuestion } from "../api/queries";
import type { Question } from "../api/types";
import { QuestionCard, answerErrorMessage, questionLabel } from "../components/QuestionCard";
import { step, useHotkeys } from "../lib/hotkeys";

interface Notice {
  key: number;
  label: string;
  message: string;
}

/** Every pending question; j/k select, a/d allow or deny the selected one.
 *
 * The selection is the question's id, never its position: when a card goes
 * away (answered on Telegram, cancelled) the next one must not slide under
 * the user's `a`. A selected question that disappears leaves nothing
 * selected until j/k or a click picks one again. */
export function Questions() {
  const inbox = useInbox();
  // undefined: not chosen yet (the first card is taken once data arrives);
  // null: the selected question went away.
  const [selectedId, setSelectedId] = useState<string | null | undefined>(undefined);
  const [notices, setNotices] = useState<Notice[]>([]);
  const questions = inbox.data?.questions ?? [];

  const firstId = questions[0]?.id;
  if (selectedId === undefined && firstId !== undefined) setSelectedId(firstId);
  const found = questions.findIndex((q) => q.id === selectedId);
  if (selectedId && found === -1) setSelectedId(null);
  const index = found;

  const move = (delta: number) => {
    if (questions.length === 0) return;
    const next = index === -1 ? 0 : step(index, delta, questions.length);
    setSelectedId(questions[next]?.id ?? null);
  };
  useHotkeys({ j: () => move(1), k: () => move(-1) });

  // A 409 means the answer did not count; the refetch then removes the card,
  // so the page keeps the message until it is dismissed.
  const onAnswerError = (question: Question, error: Error) => {
    if (!(error instanceof ApiError) || error.status !== 409) return;
    setNotices((all) => [
      ...all,
      { key: Date.now() + all.length, label: questionLabel(question), message: answerErrorMessage(error) },
    ]);
  };

  if (inbox.isPending) return <p className="muted">Loading…</p>;
  if (inbox.isError) return <p role="alert">{inbox.error.message}</p>;
  return (
    <section aria-labelledby="questions-heading">
      <h2 id="questions-heading">Waiting on you ({questions.length})</h2>
      {notices.length > 0 && (
        <section aria-label="Not answered" className="card">
          {notices.map((notice) => (
            <div key={notice.key} className="row">
              <p role="alert">
                <strong>{notice.label}</strong>: {notice.message}
              </p>
              <button
                type="button"
                onClick={() => setNotices((all) => all.filter((n) => n.key !== notice.key))}
              >
                Dismiss
              </button>
            </div>
          ))}
        </section>
      )}
      {questions.length === 0 && <p className="muted">Nothing waiting.</p>}
      <p className="muted small hint">
        <kbd>j</kbd>/<kbd>k</kbd> select · <kbd>a</kbd> allow · <kbd>d</kbd> deny
      </p>
      {questions.map((question, i) => (
        <QuestionCard
          key={question.id}
          question={question}
          focused={i === index}
          onSelect={() => setSelectedId(question.id)}
          onAnswerError={onAnswerError}
        />
      ))}
    </section>
  );
}

/** One question, answered or not (the link Telegram and the overview send). */
export function QuestionPage() {
  const { questionId = "" } = useParams();
  const question = useQuestion(questionId);
  if (question.isPending) return <p className="muted">Loading…</p>;
  if (question.isError) return <p role="alert">{question.error.message}</p>;
  return <QuestionCard question={question.data} focused />;
}
