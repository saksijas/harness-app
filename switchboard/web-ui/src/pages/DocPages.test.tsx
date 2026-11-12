/*
 * 087 T9: the doc pages route, the task page's line and the jam's (spec §5
 * R26, §8 R37).
 *
 * Ways it can fail, written before the page:
 * 1. a state is drawn as colour alone, or two states read the same (a
 *    waiting page looks stuck, a paused job looks like it moves);
 * 2. a withheld brief shows anything but the finding kinds and places, or a
 *    soft-flagged brief has no banner and offers a share line export refuses;
 * 3. "Open" is not a new tab with noopener/noreferrer, or points anywhere but
 *    /api/doc-pages/{id} (the redirect that makes the sibling links work);
 * 4. the copy button copies something else than Core's export command;
 * 5. Make pages is offered where `make` would refuse it, or missing for a cap
 *    skip; a repo not opted in gets the button;
 * 6. an older version is not marked as one, on the page and on the task;
 * 7. with the flag off (404) the task page and the jam still show a line.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Route, Routes } from "react-router";
import { json, mockApi, mockMatchMedia, renderPage } from "../test/utils";
import {
  BANNER,
  DP_DOC,
  DP_DOC_V1,
  DP_JAM,
  DP_OUTPUT,
  DP_TASK,
  PAUSED,
  REFUSED_FINDINGS,
  docList,
  jamDocList,
  capSpentList,
  makeableList,
} from "../test/docPagesFixtures";
import { docHref } from "../api/docPages";
import { DocPages, parseDocId } from "./DocPages";
import { TaskDetail } from "./TaskDetail";
import { OutputsPanel } from "../components/jam/OutputsPanel";
import { run, task } from "../test/fixtures";
import type { TaskDetail as Detail } from "../api/types";
import type { JamDetail } from "../api/jams";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function openDoc(docId: string, body: unknown, status = 200, more: Parameters<typeof mockApi>[0] = {}) {
  mockMatchMedia(false);
  const calls = mockApi({ "GET /api/doc-pages": () => json(body, status), ...more });
  renderPage(
    <Routes>
      <Route path="/docs/:docId" element={<DocPages />} />
    </Routes>,
    { path: docHref(docId), route: "/*" },
  );
  return calls;
}

const row = (name: string) => screen.getByText(name, { selector: ".dp-page-name" }).closest("li")!;

describe("the docs page", () => {
  it("asks for every version of the source by the doc id", async () => {
    const calls = openDoc(DP_DOC, docList());
    await screen.findByRole("heading", { level: 1, name: "Invoice export" });
    expect(calls.some((c) => c.path === `/api/doc-pages?doc_id=${encodeURIComponent(DP_DOC)}`)).toBe(true);
    expect(screen.getByText("plan v2 · app · $0.84")).toBeInTheDocument();
  });

  it("draws each state as an icon and a word", async () => {
    openDoc(DP_DOC, docList());
    await screen.findByRole("heading", { level: 1 });
    expect(within(row("Briefing")).getByText("Ready")).toBeInTheDocument();
    expect(within(row("Spec")).getByText("Waiting")).toBeInTheDocument();
    expect(within(row("Spec")).getByText("waiting: today's cap")).toBeInTheDocument();
    expect(within(row("Review")).getByText("Failed")).toBeInTheDocument();
    expect(within(row("Review")).getByText(/the validator refused it twice/)).toBeInTheDocument();
    for (const name of ["Briefing", "Spec", "Review", "Questions brief"])
      expect(row(name).querySelector(".status-ring svg, .status-ring [aria-hidden]") ?? row(name).querySelector(".status-ring")).not.toBeNull();
  });

  it("opens a ready page in a new tab through the redirect route", async () => {
    openDoc(DP_DOC, docList());
    const open = await screen.findByRole("link", { name: "Open the briefing in a new tab" });
    expect(open).toHaveAttribute("href", "/api/doc-pages/dp_000000000b21");
    expect(open).toHaveAttribute("target", "_blank");
    expect(open).toHaveAttribute("rel", "noopener noreferrer");
    // not ready: no Open
    expect(within(row("Review")).queryByRole("link")).toBeNull();
  });

  it("a soft-flagged brief shows Core's banner, its kinds and places, and the export refusal", async () => {
    openDoc(DP_DOC, docList());
    await screen.findByRole("heading", { level: 1 });
    const brief = row("Questions brief");
    expect(within(brief).getByText(BANNER)).toBeInTheDocument();
    expect(within(brief).getByText("internal host in Q1 context")).toBeInTheDocument();
    const share = screen.getByRole("region", { name: "Share" });
    expect(within(share).getByText("Export refused")).toBeInTheDocument();
    expect(within(share).getByText(REFUSED_FINDINGS)).toBeInTheDocument();
    expect(within(share).queryByText(/dp_000000000b24 --out/)).toBeNull();
  });

  it("the copy button copies Core's export command", async () => {
    const writeText = vi.fn(() => Promise.resolve());
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
    openDoc(DP_DOC, docList());
    const share = await screen.findByRole("region", { name: "Share" });
    expect(within(share).getByText("switchboard doc-pages export dp_000000000b21 --out ~/Desktop")).toBeInTheDocument();
    await userEvent.click(within(share).getByRole("button", { name: "Copy command: switchboard doc-pages export dp_000000000b21 --out ~/Desktop" }));
    expect(writeText).toHaveBeenCalledWith("switchboard doc-pages export dp_000000000b21 --out ~/Desktop");
    expect(await within(share).findByRole("button", { name: "Copied" })).toBeInTheDocument();
  });

  it("an older version says so and links to the latest; the versions list marks it", async () => {
    openDoc(DP_DOC_V1, docList());
    await screen.findByRole("heading", { level: 1 });
    expect(screen.getByText("plan v1 · app · $1.50 · older version")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open the latest" })).toHaveAttribute("href", docHref(DP_DOC));
    const versions = screen.getByRole("region", { name: "Versions" });
    expect(within(versions).getByText("This version · older version")).toBeInTheDocument();
    expect(within(versions).getByRole("link", { name: "plan v2" })).toHaveAttribute("href", docHref(DP_DOC));
  });

  it("a withheld brief lists the finding kinds and places only", async () => {
    openDoc(DP_DOC_V1, docList());
    await screen.findByRole("heading", { level: 1 });
    const brief = row("Questions brief");
    expect(within(brief).getByText("Held back")).toBeInTheDocument();
    expect(within(brief).getByText("Held back: 2 findings")).toBeInTheDocument();
    const kinds = within(brief).getByRole("list", { name: "Findings by kind" });
    expect(within(kinds).getAllByRole("listitem").map((li) => li.textContent)).toEqual(["secret", "personal data"]);
    const places = within(brief).getByRole("list", { name: "Where" });
    expect(within(places).getAllByRole("listitem").map((li) => li.textContent)).toEqual(["secret in Q2 example", "personal data in Q4 backup"]);
    expect(within(brief).queryByRole("link")).toBeNull();
  });

  it("offers Make pages only when Core says make takes the version, and posts the doc's parts", async () => {
    const calls = openDoc(DP_DOC_V1, makeableList(), 200, {
      "POST /api/doc-pages/make": () => json({ doc_id: DP_DOC_V1, queued: ["dp_000000000a11"], requested: false }, 202),
    });
    await screen.findByRole("heading", { level: 1 });
    expect(within(row("Spec")).getByText("Skipped")).toBeInTheDocument();
    expect(within(row("Spec")).getByText("the version's cap")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Make pages" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
    expect(calls.find((c) => c.method === "POST")!.body).toEqual({ source_kind: "plan", source_id: DP_TASK, version: "20261112T090000Z" });
  });

  it("no Make pages when a page is ready, or the repo is not opted in", async () => {
    openDoc(DP_DOC, docList());
    await screen.findByRole("heading", { level: 1 });
    expect(screen.queryByRole("button", { name: "Make pages" })).toBeNull();
  });

  it("a spent version cap says so and to raise the setting, with no Make pages", async () => {
    openDoc(DP_DOC_V1, capSpentList());
    expect(await screen.findByText("This version's cap is spent")).toBeInTheDocument();
    expect(screen.getByText("doc_pages.per_version_usd")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Make pages" })).toBeNull();
  });

  it("no cap notice while the cap has room", async () => {
    openDoc(DP_DOC_V1, makeableList());
    await screen.findByRole("heading", { level: 1 });
    expect(screen.queryByText("This version's cap is spent")).toBeNull();
  });

  it("no Make pages for a repo that is off, even with a cap skip", async () => {
    openDoc(DP_DOC_V1, { ...makeableList(), repo_enabled: false });
    await screen.findByRole("heading", { level: 1 });
    expect(screen.queryByRole("button", { name: "Make pages" })).toBeNull();
  });

  it("a paused job says why, and queued pages read Paused", async () => {
    openDoc(DP_DOC, docList({ paused: PAUSED }));
    expect(await screen.findByText("Doc pages are paused")).toBeInTheDocument();
    expect(screen.getByText(/The Diagrammer persona is archived: doc pages wait until it is restored\./)).toBeInTheDocument();
    expect(within(row("Spec")).getByText("Paused")).toBeInTheDocument();
    expect(within(row("Spec")).getByText("Waits until the job runs again.")).toBeInTheDocument();
  });

  it("a version with no pages yet offers Make pages", async () => {
    const id = `plan:${DP_TASK}:20261112T110000Z`;
    openDoc(id, docList());
    expect(await screen.findByText("No pages yet")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Make pages" })).toBeInTheDocument();
  });

  it("the flag off (404) says so, with one way back", async () => {
    openDoc(DP_DOC, { detail: "Doc pages are off." }, 404);
    expect(await screen.findByText("Doc pages are off")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Back to the task" })).toHaveAttribute("href", `/tasks/${DP_TASK}`);
  });

  it("an error offers a retry", async () => {
    openDoc(DP_DOC, { detail: "boom" }, 500);
    expect(await screen.findByText("Could not load the pages")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /retry/i })).toBeInTheDocument();
  });

  it("a doc id Core would refuse asks nothing", async () => {
    expect(parseDocId("plan:t_1:../x")).toBeNull();
    expect(parseDocId(DP_DOC)).toEqual({ source_kind: "plan", source_id: DP_TASK, version: "20261112T100000Z" });
    const calls = openDoc("nope", docList());
    expect(await screen.findByText("Not a doc")).toBeInTheDocument();
    expect(calls.filter((c) => c.path.startsWith("/api/doc-pages"))).toEqual([]);
  });
});

describe("the task page's line", () => {
  const detail = { ...task({ id: DP_TASK, title: "Invoice export", status: "active", workflow: "composed" }), runs: [run({ id: "r1", status: "running" })], events: [], delivery: null } as unknown as Detail;
  const openTask = (docs: unknown, status = 200) => {
    mockMatchMedia(false);
    mockApi({
      [`GET /api/tasks/${DP_TASK}`]: () => json(detail),
      "GET /api/runs/r1/activity": () => json({ events: [], next_before: null }),
      "GET /api/doc-pages": () => json(docs, status),
    });
    renderPage(<TaskDetail />, { path: `/tasks/${DP_TASK}`, route: "/tasks/:taskId" });
  };

  it("links the latest version with ready pages", async () => {
    openTask(docList());
    const link = await screen.findByRole("link", { name: /^Pages · briefing · questions/ });
    expect(link).toHaveAttribute("href", docHref(DP_DOC));
  });

  it("says when the newest pages are of an older version", async () => {
    const list = docList();
    list.docs[0]!.pages = list.docs[0]!.pages.map((p) => ({ ...p, state: "queued" as const }));
    list.docs[1]!.pages = [{ ...list.docs[0]!.pages[0]!, id: "dp_000000000a99", state: "ready" }];
    openTask(list);
    expect(await screen.findByRole("link", { name: /Pages · briefing \(plan v1, older version\)/ })).toHaveAttribute("href", docHref(DP_DOC_V1));
  });

  it("the flag off means no line", async () => {
    openTask({ detail: "Doc pages are off." }, 404);
    await screen.findByRole("heading", { level: 1, name: "Invoice export" });
    await new Promise((r) => setTimeout(r, 30));
    expect(screen.queryByText(/^Pages ·/)).toBeNull();
  });
});

describe("the jam's line", () => {
  const output = (over: object = {}) => ({
    branch: null, created_at: "2026-11-12T10:00:00Z", kind: "spec", markdown: "# Saved searches\n", output_id: DP_OUTPUT,
    path: null, pr_url: null, slug: "saved-searches", status: "published", title: "Saved searches", unformatted: false, version: 1, ...over,
  });
  const jam = (o: object): JamDetail =>
    ({ jam: { jam_id: DP_JAM, archived_at: null, repo: "app", title: "Ideas" }, outputs: [o], distilling: false, state: "idle", run_id: null, run_ids: [] }) as unknown as JamDetail;
  const openJam = (o: object, docs: unknown, status = 200) => {
    const calls = mockApi({
      "GET /api/doc-pages": () => json(docs, status),
      [`GET /api/jams/${DP_JAM}/outputs/${DP_OUTPUT}/versions`]: () => json([o]),
      "POST /api/doc-pages/make": () => json({ doc_id: `jam:${DP_OUTPUT}:1`, queued: [], requested: true }, 202),
    });
    renderPage(<OutputsPanel jam={jam(o)} onRevise={() => {}} />);
    return calls;
  };

  it("links a published version's pages", async () => {
    openJam(output(), jamDocList());
    expect(await screen.findByRole("link", { name: /Pages · briefing · spec · review/ })).toHaveAttribute("href", docHref(`jam:${DP_OUTPUT}:1`));
  });

  it("a draft gets Make pages, which asks for that version", async () => {
    const calls = openJam(output({ status: "draft" }), { docs: [], paused: null, repo_enabled: true });
    await userEvent.click(await screen.findByRole("button", { name: "Make pages" }));
    await waitFor(() => expect(calls.find((c) => c.method === "POST" && c.path === "/api/doc-pages/make")?.body).toEqual({ source_kind: "jam", source_id: DP_OUTPUT, version: "1" }));
    expect(await screen.findByRole("button", { name: "Pages asked for" })).toBeDisabled();
  });

  it("no button for a repo that is off, and nothing with the flag off", async () => {
    openJam(output({ status: "draft" }), { docs: [], paused: null, repo_enabled: false });
    await screen.findByRole("article", { name: "spec Saved searches" });
    await new Promise((r) => setTimeout(r, 30));
    expect(screen.queryByRole("button", { name: "Make pages" })).toBeNull();
  });

  it("the flag off (404) shows no line and no button", async () => {
    openJam(output({ status: "draft" }), { detail: "Doc pages are off." }, 404);
    await screen.findByRole("article", { name: "spec Saved searches" });
    await new Promise((r) => setTimeout(r, 30));
    expect(screen.queryByRole("button", { name: "Make pages" })).toBeNull();
    expect(screen.queryByText(/^Pages ·/)).toBeNull();
  });
});
