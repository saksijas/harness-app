import { useParams } from "react-router";
import { useQuestion } from "../api/queries";
// repolish Task 15: the Inbox groups moved to pages/Inbox.tsx (the one list at /inbox)
import { QuestionCard } from "../components/QuestionCard";
import { ErrorNotice } from "../components/Notice";
import { CardSkeleton } from "../components/Skeleton";

// repolish final fix: the unrouted Questions list is gone (the Inbox is the list)

/** One question, answered or not (the link Telegram and the overview send). */
export function QuestionPage() {
  const { questionId = "" } = useParams();
  const question = useQuestion(questionId);
  if (question.isPending) return <CardSkeleton />;
  if (question.isError) return <ErrorNotice error={question.error} onRetry={() => void question.refetch()} />;
  return <QuestionCard question={question.data} focused />;
}
