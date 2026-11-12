// 087 T9: GET /api/doc-pages bodies for the vitest page tests and the
// Playwright shots (one fixed world: a plan's v2 with every state the docs
// page shows, its v1, a paused job). The words are Core's own (handoff.py,
// render.py, leak_scan.banner, job.py), copied from doc_pages_web_087.e2e.json.
import type { DocPage, DocPagesList, DocVersion } from "../api/docPages";

export const DP_TASK = "t_docs";
export const DP_V1 = "20261112T090000Z";
export const DP_V2 = "20261112T100000Z";
export const DP_DOC = `plan:${DP_TASK}:${DP_V2}`;
export const DP_DOC_V1 = `plan:${DP_TASK}:${DP_V1}`;
export const DP_JAM = "jam_ideas";
export const DP_OUTPUT = "out_1";

export const PAUSED = "the Diagrammer persona is archived: doc pages wait until it is restored";
export const BANNER = "Not for sharing yet: 1 finding (internal host in Q1 context)";
export const REFUSED_FINDINGS = "Export refuses a questions brief with findings (internal host).";

const share = (id: string) => ({
  share: `To share: ask Claude Code to publish page ${id}`,
  share_command: `switchboard doc-pages export ${id} --out ~/Desktop`,
});

export function docPage(over: Partial<DocPage> & Pick<DocPage, "id" | "page">): DocPage {
  const state = over.state ?? "ready";
  const ready = state === "ready";
  return {
    state,
    reason: null,
    findings: [],
    finding_kinds: [],
    export: ready,
    export_refused: ready ? null : `Export refuses this page: it is ${state}, not ready.`,
    ...(ready ? share(over.id) : { share: null, share_command: null }),
    url: ready ? `/api/doc-pages/${over.id}/${over.page}.html` : null,
    markdown_url: ready && over.page === "questions" ? `/api/doc-pages/${over.id}/questions.md` : null,
    ready_at: ready ? "2026-11-12T10:04:00Z" : null,
    banner: null,
    ...over,
  };
}

export function docVersion(over: Partial<DocVersion> & Pick<DocVersion, "doc_id" | "version" | "pages">): DocVersion {
  return {
    source_kind: "plan",
    source_id: DP_TASK,
    doc_kind: "plan",
    repo: "app",
    title: "Invoice export",
    created_at: "2026-11-12T10:00:00Z",
    latest: true,
    usd: 0.84,
    makeable: false,
    cap_spent: false,
    label: "plan v2",
    ...over,
  };
}

/** v2: a ready briefing, a waiting spec (the day's cap), a failed review, a
 * soft-flagged brief (ready, banner, export refused). */
export const v2Pages = (): DocPage[] => [
  docPage({ id: "dp_000000000b21", page: "briefing" }),
  docPage({ id: "dp_000000000b22", page: "spec", state: "queued", reason: "waiting: today's cap" }),
  docPage({ id: "dp_000000000b23", page: "review", state: "failed", reason: "the validator refused it twice: figures[2].source: a click line" }),
  docPage({
    id: "dp_000000000b24",
    page: "questions",
    findings: [{ kind: "internal_host", location: "Q1 context" }],
    finding_kinds: ["internal_host"],
    banner: BANNER,
    export: false,
    export_refused: REFUSED_FINDINGS,
    share: null,
    share_command: null,
  }),
];

/** v1: nothing ready; a cap skip and a held-back brief, so Make pages is offered. */
export const v1Pages = (): DocPage[] => [
  docPage({ id: "dp_000000000a11", page: "briefing", state: "failed", reason: "the daemon stopped during its call 2 times: not tried again" }),
  docPage({ id: "dp_000000000a12", page: "spec", state: "skipped", reason: "the version's cap" }),
  docPage({ id: "dp_000000000a13", page: "review", state: "skipped", reason: "the version's cap" }),
  docPage({
    id: "dp_000000000a14",
    page: "questions",
    state: "withheld",
    findings: [
      { kind: "secret", location: "Q2 example" },
      { kind: "personal_data", location: "Q4 backup" },
    ],
    finding_kinds: ["secret", "personal_data"],
    export_refused: "Export refuses this page: it was held back (secret, personal data).",
  }),
];

export function docList(over: Partial<DocPagesList> = {}): DocPagesList {
  return {
    docs: [
      docVersion({ doc_id: DP_DOC, version: DP_V2, pages: v2Pages() }),
      docVersion({ doc_id: DP_DOC_V1, version: DP_V1, pages: v1Pages(), latest: false, makeable: false, label: "plan v1", usd: 1.5 }),
    ],
    paused: null,
    repo_enabled: true,
    ...over,
  };
}

/** The same source where v1 is the newest version (Make pages is offered:
 * its $1.50 is under a raised `per_version_usd`). */
export function makeableList(): DocPagesList {
  return {
    docs: [docVersion({ doc_id: DP_DOC_V1, version: DP_V1, pages: v1Pages(), makeable: true, label: "plan v1", usd: 1.5 })],
    paused: null,
    repo_enabled: true,
  };
}

/** A jam with one published output version that has pages (no brief: the
 * questions were team-only). */
export function jamDocList(): DocPagesList {
  const id = `jam:${DP_OUTPUT}:1`;
  return {
    docs: [
      docVersion({
        doc_id: id, source_kind: "jam", source_id: DP_OUTPUT, version: "1", doc_kind: "spec", label: "spec v1", title: "Saved searches",
        pages: [
          docPage({ id: "dp_000000000c31", page: "briefing" }),
          docPage({ id: "dp_000000000c32", page: "spec" }),
          docPage({ id: "dp_000000000c33", page: "review" }),
          docPage({ id: "dp_000000000c34", page: "questions", state: "skipped", reason: "no outside questions" }),
        ],
      }),
    ],
    paused: null,
    repo_enabled: true,
  };
}

/** v1 the newest version with its cap spent: make would answer 429. */
export function capSpentList(): DocPagesList {
  return {
    docs: [docVersion({ doc_id: DP_DOC_V1, version: DP_V1, pages: v1Pages(), cap_spent: true, label: "plan v1", usd: 1.5 })],
    paused: null,
    repo_enabled: true,
  };
}
