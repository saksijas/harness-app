// 086 T2 (spec §2, R11, R13, R53): the permission prompt's data. One card
// from Core (GET /api/approvals/{question_id}: the exact lines, the offer,
// `destructive`) and "Always allow" (POST .../always), which sends only the
// question id: Core recomputes the grant from the question.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, unwrap } from "./client";
import { keys } from "./queries";

/** Under `keys.approvals`, so every refresh of the chat's cards (an answer,
 * a batch, Always) refetches the open prompts too. */
export const approvalKeys = {
  card: (questionId: string) => [...keys.approvals, "card", questionId] as const,
};

/** Core's card for a permission question; `null` reads nothing (a question
 * that is not a card). No retry: a failed read shows the fallback at once. */
export const useApprovalCard = (questionId: string | null) =>
  useQuery({
    queryKey: approvalKeys.card(questionId ?? ""),
    queryFn: () =>
      unwrap(
        api.GET("/api/approvals/{question_id}", {
          params: { path: { question_id: questionId ?? "" } },
        }),
      ),
    enabled: questionId !== null,
    retry: false,
  });

/** "Always allow" from one card: the server recomputes the grant. */
export function useAlwaysAllow(questionId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: () =>
      unwrap(
        api.POST("/api/approvals/{question_id}/always", {
          params: { path: { question_id: questionId } },
        }),
      ),
    onSettled: () => {
      void client.invalidateQueries({ queryKey: keys.approvals });
      void client.invalidateQueries({ queryKey: keys.inbox });
      void client.invalidateQueries({ queryKey: keys.overview });
      void client.invalidateQueries({ queryKey: keys.question(questionId) });
    },
  });
}
