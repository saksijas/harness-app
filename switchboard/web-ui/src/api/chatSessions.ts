// 051 Task 4: the orchestrator chat's sessions (spec 2026-11-03-051 §7).
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, unwrap } from "./client";
import { keys } from "./queries";
import type { components } from "./schema";

export type ChatSession = components["schemas"]["ChatSessionOut"];

/** Every session, active then archived, newest activity first (the
 * sidebar). The live stream refreshes it (LiveEvents: chat_session, message). */
export const useChatSessions = () =>
  useQuery({
    queryKey: keys.chatSessions,
    queryFn: async () => {
      const [active, archived] = await Promise.all([
        unwrap(api.GET("/api/chat/sessions")),
        unwrap(api.GET("/api/chat/sessions", { params: { query: { archived: true } } })),
      ]);
      return [...active, ...archived];
    },
    refetchInterval: 15_000,
  });

function useRefresh() {
  const client = useQueryClient();
  return () => {
    void client.invalidateQueries({ queryKey: keys.chatSessions });
    void client.invalidateQueries({ queryKey: keys.conversation });
  };
}

/** New session: answers after the running reply ends (spec §9). */
export const useNewSession = () => {
  const refresh = useRefresh();
  return useMutation({
    mutationFn: () => unwrap(api.POST("/api/chat/sessions")),
    onSettled: refresh,
  });
};

/** Make current: Telegram talks to it from now on. */
export const useMakeCurrent = () => {
  const refresh = useRefresh();
  return useMutation({
    mutationFn: (id: string) =>
      unwrap(api.POST("/api/chat/sessions/{session_id}/current", { params: { path: { session_id: id } } })),
    onSettled: refresh,
  });
};

/** Rename, archive or unarchive. */
export const usePatchSession = () => {
  const refresh = useRefresh();
  return useMutation({
    mutationFn: ({ id, title, archived }: { id: string; title?: string; archived?: boolean }) =>
      unwrap(
        api.PATCH("/api/chat/sessions/{session_id}", {
          params: { path: { session_id: id } },
          body: { title, archived },
        }),
      ),
    onSettled: refresh,
  });
};
