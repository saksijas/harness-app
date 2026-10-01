import { useState } from "react";
import { useParams } from "react-router";
import { useInbox, useQuestion } from "../api/queries";
import { QuestionCard } from "../components/QuestionCard";
import { step, useHotkeys } from "../lib/hotkeys";

/** Every pending question; j/k select, a/d allow or deny the selected one. */
export function Questions() {
  const inbox = useInbox();
  const [selected, setSelected] = useState(0);
  const questions = inbox.data?.questions ?? [];
  const index = Math.min(selected, Math.max(questions.length - 1, 0));
  useHotkeys({
    j: () => setSelected(step(index, 1, questions.length)),
    k: () => setSelected(step(index, -1, questions.length)),
  });

  if (inbox.isPending) return <p className="muted">Loading…</p>;
  if (inbox.isError) return <p role="alert">{inbox.error.message}</p>;
  return (
    <section aria-labelledby="questions-heading">
      <h2 id="questions-heading">Waiting on you ({questions.length})</h2>
      {questions.length === 0 && <p className="muted">Nothing waiting.</p>}
      <p className="muted small hint">
        <kbd>j</kbd>/<kbd>k</kbd> select · <kbd>a</kbd> allow · <kbd>d</kbd> deny
      </p>
      {questions.map((question, i) => (
        <QuestionCard key={question.id} question={question} focused={i === index} />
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
