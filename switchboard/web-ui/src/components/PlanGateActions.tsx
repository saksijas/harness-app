// P2e Task 4: the plan gate's decision on the task page: Approve the latest
// version, or Request changes on the plan page (where the plan is read and the
// feedback written). A version replaced meanwhile answers 409 and approves
// nothing; the notice says so.
import { useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router";
import { keys } from "../api/queries";
import type { Delivery } from "../api/types";
import { ErrorNotice } from "./Notice";
import { useAnswer } from "./QuestionCard";

/** The pending plan-gate question of a delivery, if any. */
export function planGateOf(delivery: Delivery | null | undefined) {
  if (!delivery) return undefined;
  return delivery.questions.find(
    (q) => q.id === delivery.question_id && q.status === "pending" && q.body.gate === "plan",
  );
}

export function PlanGateActions({ taskId, delivery }: { taskId: string; delivery: Delivery }) {
  const client = useQueryClient();
  const gate = planGateOf(delivery);
  const answer = useAnswer(gate?.id ?? "");
  if (!gate) return null;
  const busy = answer.isPending || answer.isSuccess || !delivery.latest_plan_id;
  return (
    <>
      <button
        type="button"
        className="primary"
        disabled={busy}
        onClick={() =>
          answer.mutate(
            { action: "approve", plan_output_id: delivery.latest_plan_id },
            { onSettled: () => void client.invalidateQueries({ queryKey: keys.task(taskId) }) },
          )
        }
      >
        Approve plan
      </button>
      <Link className="button" to={`/tasks/${taskId}/plan?changes=1`}>
        Request changes
      </Link>
      {answer.isSuccess && <p role="status" className="small">Sent.</p>}
      {answer.error && <ErrorNotice error={answer.error} />}
    </>
  );
}
