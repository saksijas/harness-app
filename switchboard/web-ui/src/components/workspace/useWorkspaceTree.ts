// workspace Task 5: the workspace tree. LiveEvents refreshes it on a run's
// status, a task event and a pause or resume (keysFor); an agent's message
// (its last line) refreshes it here, at most once every TREE_MESSAGE_MS.
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { api, unwrap } from "../../api/client";
import { keys } from "../../api/queries";
import { useLiveEvents } from "../../live/LiveEvents";
import { throttle } from "../../lib/workspace";

export const TREE_MESSAGE_MS = 2000;

export function useWorkspaceTree() {
  const client = useQueryClient();
  const refetch = useRef<ReturnType<typeof throttle> | null>(null);
  refetch.current ??= throttle(() => void client.invalidateQueries({ queryKey: keys.workspaceTree }), TREE_MESSAGE_MS);
  useEffect(() => () => refetch.current?.cancel(), []);
  useLiveEvents((event) => {
    if (event.kind === "run.message") refetch.current?.();
  });
  return useQuery({ queryKey: keys.workspaceTree, queryFn: () => unwrap(api.GET("/api/workspace/tree")) });
}
