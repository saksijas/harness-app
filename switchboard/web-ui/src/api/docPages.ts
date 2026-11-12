// 087 T9 (spec §5 R26, §8 R37): a doc's pages, made by Core from a plan or a
// jam output (briefing, spec, review, questions brief). GET /api/doc-pages is
// 404 while doc pages are off (R24): the hooks then read `null`, and the
// task page and the jam show no line and no button.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, api, unwrap } from "./client";
import type { components } from "./schema";

type S = components["schemas"];
export type DocPagesList = S["DocPagesOut"];
export type DocVersion = S["DocOut"];
export type DocPage = S["DocPageOut"];
export type DocPageKind = DocPage["page"];
export type MakePagesIn = S["MakePagesIn"];

export type DocPagesQuery = { task_id: string } | { jam_id: string } | { doc_id: string };

export const docPagesKeys = {
  all: ["doc-pages"] as const,
  list: (q: DocPagesQuery) => ["doc-pages", q] as const,
};

/** Refetch while a page is still being made (or waits), so the rows move. */
const LIVE_MS = 15_000;
const moving = (d: DocPagesList | null | undefined) =>
  !!d && d.docs.some((doc) => doc.pages.some((p) => p.state === "queued" || p.state === "running"));

export const useDocPages = (q: DocPagesQuery, enabled = true) =>
  useQuery({
    queryKey: docPagesKeys.list(q),
    queryFn: async (): Promise<DocPagesList | null> => {
      try {
        return await unwrap(api.GET("/api/doc-pages", { params: { query: q } }));
      } catch (e) {
        if (e instanceof ApiError && e.status === 404) return null; // doc pages are off
        throw e;
      }
    },
    enabled,
    refetchInterval: (query) => (moving(query.state.data) ? LIVE_MS : false),
  });

export const useMakePages = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (body: MakePagesIn) => unwrap(api.POST("/api/doc-pages/make", { body })),
    onSettled: () => client.invalidateQueries({ queryKey: docPagesKeys.all }),
  });
};

export const PAGE_NAMES: Record<DocPageKind, string> = {
  briefing: "Briefing",
  spec: "Spec",
  review: "Review",
  questions: "Questions brief",
};

/** The dashboard route of a doc (its id carries colons: `plan:<task>:<stamp>`). */
export const docHref = (docId: string) => `/docs/${encodeURIComponent(docId)}`;

/** Where "Open" goes: the page route, which redirects to `<id>/<page>.html`. */
export const openHref = (p: DocPage) => `/api/doc-pages/${p.id}`;

/** "Pages · briefing · review · questions": the ready pages of a version,
 * null when none is ready. */
export function pagesLineText(doc: DocVersion): string | null {
  const ready = doc.pages.filter((p) => p.state === "ready").map((p) => (p.page === "questions" ? "questions" : p.page));
  return ready.length ? ["Pages", ...ready].join(" · ") : null;
}

/** The newest version that has a ready page (R26: the task page's line). */
export function latestWithPages(list: DocPagesList | null | undefined): DocVersion | null {
  return list?.docs.find((d) => pagesLineText(d) !== null) ?? null;
}

/** The share line with its command, as Core words it (R37). */
export function shareText(p: DocPage): string | null {
  return p.share && p.share_command ? `${p.share} (${p.share_command})` : null;
}
