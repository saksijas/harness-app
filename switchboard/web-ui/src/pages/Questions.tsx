import { useRef, useState } from "react";
import { useParams } from "react-router";
import { ApiError } from "../api/client";
import { useInbox, useOverview, useQuestion } from "../api/queries";
import { Inbox } from "../components/Inbox"; // repolish Task 5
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
 * the user's `a`. Nothing is selected until j/k or a click picks a card (a
 * question arriving while the user looks elsewhere is never pre-selected),
 * and a selected question that disappears leaves nothing selected. */
export function Questions() {
  const inbox = useInbox();
  const overview = useOverview(); // repolish Task 5: the groups below the cards
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [notices, setNotices] = useState<Notice[]>([]);
  const noticeIds = useRef(0);
  const questions = inbox.data?.questions ?? [];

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
    const notice = {
      key: ++noticeIds.current,
      label: questionLabel(question),
      message: answerErrorMessage(error),
    };
    setNotices((all) => [...all, notice]);
  };

  if (inbox.isPending) return <p className="muted">Loading…</p>;
  if (inbox.isError) return <p role="alert">{inbox.error.message}</p>;
  return (
    <section aria-labelledby="questions-heading">
      <h2 id="questions-heading">Inbox</h2>{/* repolish Task 5 */}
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
      {questions.length === 0 && <p className="muted">You're all caught up.</p>}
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
      {/* repolish Task 5 */}
      {overview.data && <Inbox overview={overview.data} />}
      {/* end repolish Task 5 */}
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
