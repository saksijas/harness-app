/*
 * M4b Task 16 failure modes for the stack review page (written first):
 * 1. A PR title, author, branch, commit subject, file path, verdict summary
 *    or finding with `<img onerror>`, `<script>` or a Markdown link renders
 *    as HTML or as an anchor; a URL field that is not https://github.com/
 *    becomes a link (ruling S6). Every anchor is a github.com link or an
 *    app path.
 * 2. The page does not follow a running review (no polling) or keeps
 *    polling a finished one (tested in lib/stack.test.ts: pollMs).
 * 3. A stale snapshot reads as current: no badge naming the PR, no banner.
 * 4. Check now can be hammered (it must disable itself for 10 s).
 * 5. Rerun runs without a confirmation; a 409 (already running) is lost.
 * 6. A single-PR review shows a cross-stack card; a draft has no way to
 *    start.
 * 7. A pending stack_gate question is missing, or offers other wording
 *    than Telegram ("Allow these changes", "Cancel review").
 * 8. Export: the Markdown is not shown as plain text, cannot be copied, or
 *    the per-PR export asks for the wrong PR.
 * 9. History: an older snapshot cannot be reached, or reads as the latest.
 * 10. Stack page sources import the Markdown renderer (S6: plain text only).
 */
import { readFileSync } from "node:fs";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { question } from "../test/fixtures";
import {
  sha,
  stackCombined,
  stackFinding,
  stackPr,
  stackReview,
  stackSnapshot,
  stackSummary,
} from "../test/stackFixtures";
import { json, mockApi, renderPage } from "../test/utils";
import type { StackReview } from "../api/types";
import { StackReviewPage } from "./StackReviewPage";

const HOSTILE = "<img src=x onerror=alert(1)><script>alert(1)</script> [x](https://evil.example) [y](javascript:alert(1))";

function serve(review: StackReview | (() => StackReview), extra: Parameters<typeof mockApi>[0] = {}) {
  return mockApi({
    "GET /api/stack-reviews/sr_1": () => json(typeof review === "function" ? review() : review),
    ...extra,
  });
}
const open = (path = "/stack-reviews/sr_1") =>
  renderPage(<StackReviewPage />, { path, route: "/stack-reviews/:reviewId" });

afterEach(() => {
  vi.restoreAllMocks();
});

test("a completed review: chips, freshness, one card per PR, the cross-stack card", async () => {
  const review = stackReview({
    snapshot: stackSnapshot({
      prs: [
        stackPr(11),
        stackPr(12, {
          verdict: "corrections_required",
          summary_plain: "One problem.",
          findings: [stackFinding()],
        }),
        stackPr(13),
      ],
      combined: stackCombined(),
    }),
  });
  serve(review);
  open();
  const header = await screen.findByRole("region", { name: "Stack review" });
  expect(within(header).getByText("octo/app")).toBeInTheDocument();
  expect(within(header).getByRole("link", { name: "#11" })).toHaveAttribute(
    "href",
    "https://github.com/octo/app/pull/11",
  );
  expect(within(header).getByText("current")).toBeInTheDocument();
  const pr12 = screen.getByRole("article", { name: "PR #12" });
  expect(within(pr12).getByText("Stack part 2")).toBeInTheDocument();
  expect(within(pr12).getByText("Changes suggested: 1 important")).toBeInTheDocument();
  expect(within(pr12).getByText("reviewed")).toBeInTheDocument();
  expect(within(pr12).getByText("The lock is released twice.")).toBeInTheDocument();
  expect(within(screen.getByRole("article", { name: "PR #11" })).getByText("No blocking findings")).toBeInTheDocument();
  expect(screen.getByRole("article", { name: "Whole stack" })).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "History" })).toBeNull();
});

test("hostile GitHub and agent text stays text; only github.com links are anchors", async () => {
  const hostilePr = stackPr(11, {
    title: HOSTILE,
    author: HOSTILE,
    base_ref: HOSTILE,
    head_ref: HOSTILE,
    url: "javascript:alert(1)",
    compare_url: "https://evil.example/compare",
    commits: [{ sha: sha("a"), subject: HOSTILE, url: "http://github.com/octo/app/commit/a" }],
    files: [{ path: HOSTILE, added: 1, deleted: null }],
    summary_plain: HOSTILE,
    verdict: "corrections_required",
    findings: [stackFinding({ summary_plain: HOSTILE, permalink: "javascript:alert(1)", commit_url: null })],
    notes: [stackFinding({ kind: "note", severity: null, summary_plain: HOSTILE })],
  });
  serve(
    stackReview({
      prs: [{ number: 11, url: "https://evil.example/pull/11" }],
      snapshot: stackSnapshot({
        prs: [hostilePr],
        combined: null,
        waiting_reason: HOSTILE,
        workflow_status: "active",
      }),
    }),
  );
  const { container } = open();
  await screen.findByRole("article", { name: "PR #11" });
  // Open every fold so folded content is in the check too.
  for (const d of container.querySelectorAll("details")) d.setAttribute("open", "");
  expect(container.querySelector("img")).toBeNull();
  expect(container.querySelector("script")).toBeNull();
  const hrefs = [...container.querySelectorAll("a")].map((a) => a.getAttribute("href") ?? "");
  for (const href of hrefs) {
    expect(href.startsWith("https://github.com/") || href.startsWith("/"), href).toBe(true);
  }
  expect(hrefs.some((h) => h.includes("evil"))).toBe(false);
  expect(screen.getAllByText(HOSTILE, { exact: false }).length).toBeGreaterThan(3);
});

test("a stale snapshot: the badge names the PR and the banner offers a rerun", async () => {
  serve(
    stackReview({
      snapshot: stackSnapshot({
        freshness: "stale",
        changes: [{ pr: 12, field: "head", was: sha("b"), now: sha("e") }],
      }),
    }),
  );
  open();
  expect(await screen.findByText("stale: #12 changed")).toBeInTheDocument();
  const banner = screen.getByRole("status", { name: "Stale review" });
  expect(banner).toHaveTextContent(
    "PR #12 changed after this review. Findings may no longer apply.",
  );
  expect(within(banner).getByRole("button", { name: "Rerun" })).toBeInTheDocument();
});

test("Check now posts once and stays disabled", async () => {
  let freshness = "current";
  const now = () => stackReview({ snapshot: stackSnapshot({ freshness }) });
  const calls = serve(now, {
    "POST /api/stack-reviews/sr_1/check": () => {
      freshness = "unknown";
      return json(now());
    },
  });
  open();
  const check = await screen.findByRole("button", { name: "Check now" });
  await userEvent.click(check);
  expect(await screen.findByText("could not check")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Check now" })).toBeDisabled();
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(1);
});

test("Rerun asks first; declining sends nothing; a 409 says a review is running", async () => {
  const calls = serve(stackReview(), {
    "POST /api/stack-reviews/sr_1/rerun": () =>
      json({ detail: { kind: "running", reason: "a review is running", fix: "", suggested_order: null } }, 409),
  });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "Rerun" }));
  let dialog = await screen.findByRole("alertdialog");
  expect(dialog).toHaveTextContent("new snapshot");
  await userEvent.click(within(dialog).getByRole("button", { name: "Keep it" }));
  expect(calls.some((c) => c.method === "POST")).toBe(false);
  await userEvent.click(screen.getByRole("button", { name: "Rerun" }));
  dialog = await screen.findByRole("alertdialog");
  await userEvent.click(within(dialog).getByRole("button", { name: "Review again" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("A review of this stack is running");
});

test("a single-PR review has no cross-stack card", async () => {
  serve(stackReview({ prs: [{ number: 11, url: null }], snapshot: stackSnapshot({ prs: [stackPr(11)], combined: null }) }));
  open();
  await screen.findByRole("article", { name: "PR #11" });
  expect(screen.queryByRole("article", { name: "Whole stack" })).toBeNull();
  // A null PR url is plain text.
  expect(screen.getByText("#11").closest("a")).toBeNull();
});

test("a draft says Not started and Start starts it", async () => {
  let started = false;
  const calls = serve(
    () =>
      started
        ? stackReview({ snapshot: stackSnapshot({ workflow_status: "active" }) })
        : stackReview({ snapshot: null, history: [], draft_task_id: "t_stack" }),
    {
      "POST /api/stack-reviews/sr_1/start": () => {
        started = true;
        return json(stackReview({ snapshot: stackSnapshot({ workflow_status: "active" }) }));
      },
    },
  );
  open();
  expect(await screen.findByText("Not started")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Rerun" })).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Start" }));
  await screen.findByRole("article", { name: "PR #11" });
  expect(calls.filter((c) => c.method === "POST").map((c) => c.path)).toEqual([
    "/api/stack-reviews/sr_1/start",
  ]);
});

test("a running review shows the running step and waiting PRs", async () => {
  serve(
    stackReview({
      snapshot: stackSnapshot({
        workflow_status: "active",
        waiting_reason: "waiting for a free Claude account",
        prs: [
          stackPr(11, { step_state: "running", verdict: null, summary_plain: null }),
          stackPr(12, { step_state: null, verdict: null, summary_plain: null }),
        ],
        combined: stackCombined({ step_state: null, verdict: null, summary_plain: null }),
      }),
    }),
  );
  open();
  expect(await screen.findByText("waiting for a free Claude account")).toBeInTheDocument();
  expect(within(screen.getByRole("article", { name: "PR #11" })).getByText("reviewing")).toBeInTheDocument();
  expect(within(screen.getByRole("article", { name: "PR #12" })).getByText("waiting")).toBeInTheDocument();
});

test("a pending stack gate renders with its paths and Telegram's labels", async () => {
  const gate = question({
    id: "q_gate",
    run_id: null,
    workflow_id: "wf_stack",
    task_id: "t_stack",
    kind: "approval",
    body: {
      gate: "stack_config",
      // M4S final fix E (deliberate change: the stack gate holds agent configuration only)
      detail: "PR #13 of this stack changes 1 agent-configuration file. Allow?",
      paths: ["#13 .claude/settings.json"],
      actions: ["allow", "cancel"],
    },
  });
  const calls = serve(
    stackReview({
      snapshot: stackSnapshot({ workflow_status: "waiting_operator", question_id: "q_gate" }),
    }),
    {
      "GET /api/questions/q_gate": () => json(gate),
      "POST /api/questions/q_gate/answer": () => json({ ...gate, status: "answered" }),
    },
  );
  open();
  // M4S final fix E (deliberate change: the stack gate holds agent configuration only)
  const card = await screen.findByRole("article", { name: "Agent configuration in the stack question" });
  expect(within(card).getByText("#13 .claude/settings.json")).toBeInTheDocument();
  // M4b final fix 6 (deliberate): a stack review's cancel reads as one.
  expect(within(card).getByRole("button", { name: "Cancel review" })).toBeInTheDocument();
  await userEvent.click(within(card).getByRole("button", { name: "Allow these changes" }));
  await waitFor(() =>
    expect(calls.find((c) => c.path === "/api/questions/q_gate/answer")?.body).toEqual({
      answer: { action: "allow" },
    }),
  );
});

test("Export shows the Markdown as text, copies it, and exports one PR", async () => {
  const md = "## Switchboard stack review: octo/app #11 → #12 → #13\n\n<img src=x>";
  const calls = serve(stackReview(), {
    "GET /api/stack-reviews/sr_1/export.md": (_body, url) =>
      new Response(url.searchParams.get("pr") ? `## PR #${url.searchParams.get("pr")}` : md, {
        headers: { "Content-Type": "text/markdown; charset=utf-8" },
      }),
  });
  const writeText = vi.fn(async () => {});
  Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
  const { container } = open();
  await userEvent.click(await screen.findByRole("button", { name: "Export" }));
  const text = await screen.findByRole("textbox", { name: "Exported Markdown" });
  await waitFor(() => expect(text).toHaveValue(md));
  expect(text).toHaveAttribute("readonly");
  expect(container.querySelector("img")).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Copy" }));
  expect(writeText).toHaveBeenCalledWith(md);
  expect(await screen.findByText("Copied.")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Download export.md" })).toHaveAttribute(
    "href",
    "/api/stack-reviews/sr_1/export.md?snapshot=ss_000000000001",
  );
  await userEvent.selectOptions(screen.getByLabelText("Export"), "12");
  await waitFor(() => expect(text).toHaveValue("## PR #12"));
  expect(calls.some((c) => c.path.includes("export.md") && c.path.includes("pr=12"))).toBe(true);
  expect(screen.getByRole("link", { name: "Download export.md" })).toHaveAttribute(
    "href",
    "/api/stack-reviews/sr_1/export.md?snapshot=ss_000000000001&pr=12",
  );
});

test("history links older snapshots; an older one says so", async () => {
  const history = [
    stackSummary({ id: "ss_000000000002", seq: 2, workflow_status: "active" }),
    stackSummary({ id: "ss_000000000001", seq: 1, freshness: "stale", findings: 1 }),
  ];
  const calls = serve(
    stackReview({
      snapshot: stackSnapshot({ id: "ss_000000000001", seq: 1, freshness: "stale", superseded_by: "ss_000000000002" }),
      history,
    }),
  );
  open("/stack-reviews/sr_1?snapshot=ss_000000000001");
  const list = await screen.findByRole("region", { name: "History" });
  expect(within(list).getByRole("link", { name: /Snapshot 2/ })).toHaveAttribute("href", "/stack-reviews/sr_1");
  expect(within(list).getByText(/Snapshot 1/)).toHaveTextContent("stale");
  expect(screen.getByText(/an older snapshot/i)).toBeInTheDocument();
  expect(calls[0]?.path).toBe("/api/stack-reviews/sr_1?snapshot=ss_000000000001");
});

test("not found", async () => {
  mockApi({});
  open();
  expect(await screen.findByRole("alert")).toHaveTextContent("Stack review not found.");
});

test("S6: the stack page sources never use the Markdown renderer", () => {
  for (const file of ["./StackReviewPage.tsx", "../components/StackFinding.tsx"]) {
    const source = readFileSync(new URL(file, import.meta.url), "utf8");
    expect(source.includes("lib/markdown"), file).toBe(false);
    expect(source.includes("<Markdown"), file).toBe(false);
  }
});


// repolish final fix (C-m2): the copy rule's relative time ("just now"),
// never "0s ago", on the stack review page; the absolute time is the title.
test("a snapshot taken a moment ago reads just now, not 0s ago", async () => {
  const at = new Date().toISOString();
  serve(stackReview({ snapshot: stackSnapshot({ taken_at: at, checked_at: at }) }));
  open();
  const header = await screen.findByRole("region", { name: "Stack review" });
  expect(header).toHaveTextContent(/taken just now · checked just now/);
  expect(document.body.textContent).not.toMatch(/\d+s ago/);
});
// end repolish final fix
