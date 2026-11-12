// 086 T1: the plan page's decision as a bar pinned above the tab bar. Approve
// arms only once the end of the plan has been on screen (an
// IntersectionObserver on a sentinel after the last block). Request changes
// opens a sheet with the text and sends Core's `comment`; Stop asks first.
// Core is the guard: a stale approval is a 409 and the plan is read again.
import { useQueryClient } from "@tanstack/react-query";
import { type RefObject, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { ApiError } from "../api/client";
import { keys, useQuestion } from "../api/queries";
import { useIsDesktop } from "./AppShell";
import { useConfirm } from "./ConfirmDialog";
import { ErrorNotice } from "./Notice";
import { answerErrorMessage, useAnswer } from "./QuestionCard";
import { Sheet } from "./Sheet";
import { StickyActionBar } from "./StickyActionBar";
import { Button } from "./ui";

const COMMENT_MAX = 2000; // compose/questions.py COMMENT_MAX
export const NEWER_PLAN = "A newer version of this plan was asked. Showing it now.";
export const ANSWERED = "This plan was already answered. Showing its state now.";
const STOP_ASK = "Stop this task? This cancels the task and stops its agents.";

/** True once `end` has been on screen. A browser without IntersectionObserver
 * arms at once (R6); so does a plan shorter than the screen (it intersects on
 * the first callback). It never disarms. */
export function useReadToEnd(end: RefObject<Element | null>): boolean {
  const [seen, setSeen] = useState(() => typeof IntersectionObserver === "undefined");
  useEffect(() => {
    if (seen) return;
    const target = end.current;
    if (!target) {
      setSeen(true); // nothing to watch: never leave Approve stuck
      return;
    }
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((e) => e.isIntersecting)) setSeen(true);
    });
    observer.observe(target);
    return () => observer.disconnect();
  }, [seen, end]);
  return seen;
}

/* 086 T9 */
/** The plan page's room under the plan follows the bar's real height, so a
 * refusal line that wraps above the buttons (or buttons that wrap on a
 * phone) never covers the plan's last line. `probe` sits inside the bar. */
function useBarRoom(probe: RefObject<HTMLElement | null>, on: boolean) {
  useLayoutEffect(() => {
    const bar = probe.current?.parentElement;
    const page = bar?.closest<HTMLElement>(".plan-page");
    if (!on || !bar || !page) return;
    const set = () => page.style.setProperty("--bar-room", `${Math.ceil(bar.getBoundingClientRect().height)}px`);
    set();
    if (typeof ResizeObserver === "undefined") return () => page.style.removeProperty("--bar-room");
    const observer = new ResizeObserver(set);
    observer.observe(bar);
    return () => {
      observer.disconnect();
      page.style.removeProperty("--bar-room");
    };
  }, [probe, on]);
}
/* end 086 T9 */

export function PlanGateBar({
  taskId,
  questionId,
  end,
}: {
  taskId: string;
  questionId: string;
  /** The sentinel after the plan's last block. */
  end: RefObject<Element | null>;
}) {
  const question = useQuestion(questionId);
  const client = useQueryClient();
  const armed = useReadToEnd(end);
  const desktop = useIsDesktop();
  const ask = useConfirm();
  const [sheet, setSheet] = useState(false);
  const [text, setText] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const sending = useRef(false); // a double tap before the first render
  const hint = useId();
  const probe = useRef<HTMLSpanElement>(null); // 086 T9
  const answer = useAnswer(questionId, (error) => {
    sending.current = false;
    const stale = error instanceof ApiError && error.status === 422 && JSON.stringify(error.detail).includes("a newer plan was asked");
    if (stale || (error instanceof ApiError && error.status === 409)) {
      setProblem(stale ? NEWER_PLAN : ANSWERED);
      setSheet(false);
      void client.invalidateQueries({ queryKey: [...keys.task(taskId), "plan", "composed"] });
    } else setProblem(answerErrorMessage(error));
  });
  const answered = question.data != null && question.data.status !== "pending";
  useBarRoom(probe, question.data != null && !answered); // 086 T9
  useEffect(() => {
    if (answered) void client.invalidateQueries({ queryKey: [...keys.task(taskId), "plan", "composed"] });
  }, [answered, client, taskId]);

  if (question.isPending) return null;
  if (!question.data) return <ErrorNotice error={question.error} onRetry={() => void question.refetch()} />;
  if (answered) return null; // the bar leaves; the plan's state pill says who answered

  const busy = answer.isPending;
  const send = (body: Record<string, unknown>) => {
    if (sending.current) return;
    sending.current = true;
    setProblem(null);
    answer.mutate(body);
  };
  const stop = () =>
    void ask.confirm({ title: "Please confirm", consequence: STOP_ASK, confirmLabel: "Stop" }).then((ok) => {
      if (ok) send({ action: "stop" });
    });
  const trimmed = text.trim();

  return (
    <>
      {ask.dialog}
      <StickyActionBar label="Plan decision">
        <span ref={probe} hidden /> {/* 086 T9: the bar's height is the room under the plan */}
        {problem && (
          <p className="plan-gate-problem" role="alert">
            {problem}
          </p>
        )}
        <Button
          variant="primary"
          disabled={!armed || busy}
          aria-describedby={armed ? undefined : hint}
          onClick={() => send({ action: "approve" })}
        >
          {armed ? "Approve" : "Read to the end to approve"}
        </Button>
        {!armed && (
          <span id={hint} className="sr-only">
            Scroll to the end of the plan to approve it.
          </span>
        )}
        <Button variant="secondary" disabled={busy} onClick={() => setSheet(true)}>
          Request changes
        </Button>
        <Button variant="ghost" className="danger" disabled={busy} onClick={stop}>
          Stop
        </Button>
      </StickyActionBar>
      <Sheet
        open={sheet}
        onOpenChange={setSheet}
        title="Request changes"
        direction={desktop ? "right" : "bottom"}
        className="plan-gate-sheet"
      >
        <form
          className="plan-gate-form"
          onSubmit={(event) => {
            event.preventDefault();
            if (trimmed && !busy) send({ action: "comment", text: trimmed });
          }}
        >
          <label>
            <span>What should change in the plan?</span>
            <textarea rows={6} maxLength={COMMENT_MAX} value={text} onChange={(event) => setText(event.target.value)} />
          </label>
          <Button type="submit" variant="primary" disabled={trimmed === "" || busy} loading={busy}>
            Send
          </Button>
        </form>
      </Sheet>
    </>
  );
}
