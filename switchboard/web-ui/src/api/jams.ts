// 047 Task 8: the jam API's queries and mutations (spec 2026-11-03-jam-design §7).
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, unwrap } from "./client";
import { settleJob } from "./jobs"; // 075d
import type { components } from "./schema";

type S = components["schemas"];
export type JamRow = S["JamRowOut"];
export type JamDetail = S["JamDetailOut"];
export type JamOutput = S["JamOutputOut"];
export type JamKind = "spec" | "note" | "roadmap";

export const jamKeys = {
  list: ["jams"] as const,
  one: (id: string) => ["jam", id] as const,
  versions: (id: string, out: string) => ["jam", id, "versions", out] as const,
};

/** Every jam, active and archived, newest activity first (the sidebar). */
export const useJams = () =>
  useQuery({
    queryKey: jamKeys.list,
    queryFn: async () => {
      const [active, archived] = await Promise.all([
        unwrap(api.GET("/api/jams")),
        unwrap(api.GET("/api/jams", { params: { query: { archived: true } } })),
      ]);
      return [...active, ...archived];
    },
    refetchInterval: 5000,
  });

const LIVE = new Set(["running", "quiet", "waiting"]);

export const useJam = (id: string) =>
  useQuery({
    queryKey: jamKeys.one(id),
    queryFn: () => unwrap(api.GET("/api/jams/{jam_id}", { params: { path: { jam_id: id } } })),
    // live while the agent answers or writes a draft
    refetchInterval: (q) => {
      const d = q.state.data;
      return d && (d.distilling || LIVE.has(d.state ?? "")) ? 1500 : 6000;
    },
  });

export const useJamVersions = (id: string, outputId: string | null) =>
  useQuery({
    queryKey: jamKeys.versions(id, outputId ?? ""),
    enabled: outputId !== null,
    queryFn: () =>
      unwrap(
        api.GET("/api/jams/{jam_id}/outputs/{output_id}/versions", {
          params: { path: { jam_id: id, output_id: outputId ?? "" } },
        }),
      ),
  });

function useRefresh(id?: string) {
  const client = useQueryClient();
  return () => {
    void client.invalidateQueries({ queryKey: jamKeys.list });
    if (id) void client.invalidateQueries({ queryKey: ["jam", id] });
  };
}

/** New jam: create it, then send its first message. Returns the jam id. */
export const useStartJam = () => {
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async ({ repo, text }: { repo: string; text: string }) => {
      const jam = await unwrap(api.POST("/api/jams", { body: { repo } }));
      await unwrap(
        api.POST("/api/jams/{jam_id}/messages", {
          params: { path: { jam_id: jam.jam_id } },
          body: { text },
        }),
      );
      return jam.jam_id;
    },
    onSettled: refresh,
  });
};

export const useJamSay = (id: string) => {
  const refresh = useRefresh(id);
  return useMutation({
    mutationFn: ({ text, revising }: { text: string; revising?: string | null }) =>
      unwrap(
        api.POST("/api/jams/{jam_id}/messages", {
          params: { path: { jam_id: id } },
          body: { text, revising: revising ?? null },
        }),
      ),
    onSettled: refresh,
  });
};

export const useJamDistil = (id: string) => {
  const refresh = useRefresh(id);
  return useMutation({
    mutationFn: (kind: JamKind) =>
      unwrap(api.POST("/api/jams/{jam_id}/distil", { params: { path: { jam_id: id } }, body: { kind } })),
    onSettled: refresh,
  });
};

export const useJamAction = (id: string, action: "archive" | "unarchive" | "refresh") => {
  const refresh = useRefresh(id);
  return useMutation({
    mutationFn: async () => {
      const path = { params: { path: { jam_id: id } } };
      if (action === "archive") return unwrap(api.POST("/api/jams/{jam_id}/archive", path));
      if (action === "unarchive") return unwrap(api.POST("/api/jams/{jam_id}/unarchive", path));
      return settleJob<S["JamOut"]>(await unwrap(api.POST("/api/jams/{jam_id}/refresh", path))); // 075d
    },
    onSettled: refresh,
  });
};

export const useJamPublish = (id: string) => {
  const refresh = useRefresh(id);
  return useMutation({
    mutationFn: async ({ outputId, version, allow }: { outputId: string; version: number; allow?: string | null }) =>
      settleJob<JamOutput>( // 075d: a job when the daemon runs slow calls as jobs
        await unwrap(
          api.POST("/api/jams/{jam_id}/outputs/{output_id}/publish", {
            params: { path: { jam_id: id, output_id: outputId } },
            body: { version, allow_findings: allow ?? null },
          }),
        ),
      ),
    onSettled: refresh,
  });
};

export const useJamSend = (id: string) => {
  const refresh = useRefresh(id);
  return useMutation({
    mutationFn: ({ outputId, version }: { outputId: string; version: number }) =>
      unwrap(
        api.POST("/api/jams/{jam_id}/outputs/{output_id}/send", {
          params: { path: { jam_id: id, output_id: outputId } },
          body: { version },
        }),
      ),
    onSettled: refresh,
  });
};

export const downloadUrl = (id: string, o: Pick<JamOutput, "output_id" | "version">) =>
  `/api/jams/${encodeURIComponent(id)}/outputs/${encodeURIComponent(o.output_id)}/versions/${o.version}/download`;
