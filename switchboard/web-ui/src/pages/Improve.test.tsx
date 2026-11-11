/*
 * P5a Task 8: the Improve page.
 *
 * Ways it can fail, written before the page:
 * 1. a prompt idea starts on the first tap, or the second yes is sent as true
 *    by default (it must be a separate, explicit confirm);
 * 2. a helper's title or detail (untrusted text) renders as markup;
 * 3. Dismiss cannot be undone, or fires before the 5 seconds end, or is
 *    never sent;
 * 4. Save loses the etag (a stale save would overwrite), or hides a 409;
 * 5. the page uses internal words (finding, fingerprint, persona);
 * 6. spend and last runs are missing, or the dashboard-check note hides that
 *    only accessibility problems are filed for now.
 */
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { json, mockMatchMedia, renderApp } from "../test/utils";

beforeAll(() => {
  Element.prototype.setPointerCapture ??= () => {};
  Element.prototype.releasePointerCapture ??= () => {};
});
afterEach(() => {
  toast.dismiss();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const base = {
  id: "imp_1",
  source: "miner",
  kind: "script",
  title: "Turn the repeated test command into a script",
  summary: "You ran the same test command in 4 sessions.",
  detail: "Seen in sessions ab12cd34, ef56ab78.",
  est_usd_saved: 1.5,
  est_minutes_saved: 30,
  state: "new",
  task_id: null,
  needs_confirmation: false,
  confirm_text: null,
};
const EVIL = '<img src=x onerror="alert(1)"> **bold**';
const CONFIRM = "This change isn't measured yet (Phase 3 evals). Start anyway?";
const page = (findings: object[] = []) => ({
  findings,
  spend: { week_usd: 1.25, cap_usd: 5 },
  helpers: [
    { name: "miner", last_run: "2026-09-30T10:00:00+00:00" },
    { name: "scout", last_run: null },
    { name: "ux", last_run: null },
  ],
  enabled: true,
});
const ideas = [
  base,
  { ...base, id: "imp_2", source: "scout", kind: "doc", title: EVIL, summary: "From the web.", detail: EVIL },
  {
    ...base, id: "imp_3", source: "paste", kind: "prompt", title: "Tell agents to ask first",
    summary: "Pasted.", needs_confirmation: true, confirm_text: CONFIRM,
  },
  { ...base, id: "imp_4", source: "miner", title: "Already running one", state: "started", task_id: "t_9" },
];
const BUCKET = { text: "- [ ] Make Home faster\n", etag: "e1", added: [], unchanged: 0, removed: [], refused: [] };

function open(routes: Record<string, (b: unknown) => Response | Promise<Response>> = {}, findings = ideas) {
  mockMatchMedia(true);
  return renderApp(<App />, {
    route: "/settings/improve",
    routes: {
      "GET /api/improve": () => json(page(findings)),
      "GET /api/improve/bucket": () => json(BUCKET),
      ...routes,
    },
  });
}
const posts = (calls: { method: string; path: string; body: unknown }[]) =>
  calls.filter((c) => c.method !== "GET" && c.path.startsWith("/api/improve"));

describe("Improve (P5a Task 8)", () => {
  it("shows the four sections in order, in plain words", async () => {
    const { container } = open();
    expect(await screen.findByRole("heading", { level: 1, name: "Improve" })).toBeInTheDocument();
    await screen.findByText("Turn the repeated test command into a script");
    const names = within(screen.getByRole("main"))
      .getAllByRole("heading", { level: 2 })
      .map((h) => h.textContent);
    // 032 Task 4, a deliberate change: + Research Scout before This week
    // 033 Task 4, a deliberate change: + What Switchboard learned after it
    expect(names).toEqual([
      "Your bucket list",
      "Ideas found",
      "Paste ideas",
      "Research Scout",
      "What Switchboard learned",
      "This week",
    ]);
    expect(screen.getByLabelText("Bucket list")).toHaveValue("- [ ] Make Home faster\n");
    const text = (container.textContent ?? "").toLowerCase();
    for (const word of ["finding", "fingerprint", "persona"]) expect(text).not.toContain(word);
    expect(screen.getByText(/\$1\.25 of \$5\.00/)).toBeInTheDocument();
    expect(screen.getByText(/Dashboard check/)).toBeInTheDocument();
    expect(screen.getByText(/only accessibility problems/i)).toBeInTheDocument();
  });

  it("renders titles and details as plain text, never markup", async () => {
    const { container } = open();
    const [title] = await screen.findAllByText(EVIL, { selector: "h4" });
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("strong")?.textContent).not.toBe("bold");
    const card = (title as HTMLElement).closest("article") as HTMLElement;
    await userEvent.click(within(card).getByText("More detail"));
    expect(within(card).getByText(EVIL, { selector: "pre" })).toBeVisible();
  });

  it("groups ideas by where they came from and links a started one to its task", async () => {
    open();
    await screen.findByText("Already running one");
    const groups = screen.getAllByRole("heading", { level: 3 }).map((h) => h.textContent);
    expect(groups).toEqual(["From your past work", "From the web", "Pasted by you"]);
    expect(screen.getByRole("link", { name: "See the task" })).toHaveAttribute("href", "/tasks/t_9");
  });

  it("Start sends no confirmation for a plain idea", async () => {
    const { calls } = open({
      "POST /api/improve/findings/imp_1/start": () => json({ task_id: "t_new" }),
    });
    const card = (await screen.findByText(base.title)).closest("article") as HTMLElement;
    await userEvent.click(within(card).getByRole("button", { name: /^Start/ }));
    await waitFor(() => expect(posts(calls)).toHaveLength(1));
    expect(posts(calls)[0]).toMatchObject({
      path: "/api/improve/findings/imp_1/start",
      body: { confirm_unmeasured: false },
    });
  });

  it("a prompt idea asks a second question; only an explicit yes sends confirm", async () => {
    const { calls } = open({
      "POST /api/improve/findings/imp_3/start": () => json({ task_id: "t_new" }),
    });
    const card = (await screen.findByText("Tell agents to ask first")).closest("article") as HTMLElement;
    expect(within(card).getByText("Not measured yet")).toBeInTheDocument();
    await userEvent.click(within(card).getByRole("button", { name: /^Start/ }));
    const dialog = await screen.findByRole("alertdialog");
    expect(within(dialog).getByText(CONFIRM)).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Not now" }));
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
    expect(posts(calls)).toHaveLength(0);

    await userEvent.click(within(card).getByRole("button", { name: /^Start/ }));
    await userEvent.click(await screen.findByRole("button", { name: "Start anyway" }));
    await waitFor(() => expect(posts(calls)).toHaveLength(1));
    expect(posts(calls)[0]?.body).toEqual({ confirm_unmeasured: true });
  });

  it("a failed start says why", async () => {
    open({
      "POST /api/improve/findings/imp_1/start": () =>
        json({ detail: "finding imp_1 is starting" }, 409),
    });
    const card = (await screen.findByText(base.title)).closest("article") as HTMLElement;
    await userEvent.click(within(card).getByRole("button", { name: /^Start/ }));
    expect(await screen.findByText(/is starting/)).toBeInTheDocument();
  });

  it("Dismiss waits 5 seconds, can be undone, and is then sent", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { calls } = open({
      "POST /api/improve/findings/imp_1/dismiss": () => json({ ok: true }),
    });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    let card = (await screen.findByText(base.title)).closest("article") as HTMLElement;
    await user.click(within(card).getByRole("button", { name: /^Dismiss/ }));
    expect(screen.queryByText(base.title)).toBeNull(); // gone at once
    await user.click(await screen.findByRole("button", { name: "Undo" }));
    card = (await screen.findByText(base.title)).closest("article") as HTMLElement;
    await act(async () => void vi.advanceTimersByTime(6000));
    expect(posts(calls)).toHaveLength(0);

    await user.click(within(card).getByRole("button", { name: /^Dismiss/ }));
    expect(posts(calls)).toHaveLength(0);
    await act(async () => void vi.advanceTimersByTime(5100));
    await waitFor(() => expect(posts(calls)).toHaveLength(1));
    expect(posts(calls)[0]?.path).toBe("/api/improve/findings/imp_1/dismiss");
  });

  it("Save sends the text with the etag it opened; a stale save is explained", async () => {
    const { calls } = open({
      "PUT /api/improve/bucket": () =>
        json({ detail: "the bucket list changed since you opened it" }, 409),
    });
    const box = await screen.findByLabelText("Bucket list");
    await userEvent.clear(box);
    await userEvent.type(box, "- [[ ] New thing");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(posts(calls)).toHaveLength(1));
    expect(posts(calls)[0]).toMatchObject({ method: "PUT", body: { text: "- [ ] New thing", etag: "e1" } });
    expect(await screen.findByText(/changed since you opened it/)).toBeInTheDocument();
    expect(screen.getByLabelText("Bucket list")).toHaveValue("- [ ] New thing"); // not lost
  });

  it("Save says what happened", async () => {
    open({
      "PUT /api/improve/bucket": () =>
        json({ text: "- [ ] A\n", etag: "e2", added: ["x"], unchanged: 0, removed: [], refused: ["line 3 is too long"] }),
    });
    const box = await screen.findByLabelText("Bucket list");
    await userEvent.type(box, "x");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText(/Saved\. 1 new item/)).toBeInTheDocument();
    expect(screen.getByText(/line 3 is too long/)).toBeInTheDocument();
  });

  it("Paste ideas sends the text and says how many were added", async () => {
    const { calls } = open({ "POST /api/improve/paste": () => json({ added: 2 }) });
    const box = await screen.findByLabelText("Paste a list of ideas");
    await userEvent.type(box, "- one{enter}- two");
    await userEvent.click(screen.getByRole("button", { name: "Add ideas" }));
    expect(await screen.findByText("Added 2 ideas.")).toBeInTheDocument();
    expect(posts(calls)[0]).toMatchObject({ path: "/api/improve/paste", body: { text: "- one\n- two" } });
  });

  it("no ideas: says why and what to do", async () => {
    open({}, []);
    expect(await screen.findByText("No ideas yet")).toBeInTheDocument();
  });

  it("is a Settings group and /improve leads to it", async () => {
    mockMatchMedia(true);
    const { router } = renderApp(<App />, {
      route: "/improve",
      routes: { "GET /api/improve": () => json(page([])), "GET /api/improve/bucket": () => json(BUCKET) },
    });
    await screen.findByRole("heading", { level: 1, name: "Improve" });
    expect(router.location.pathname).toBe("/settings/improve");
    expect(within(screen.getByRole("navigation", { name: "Settings" })).getByRole("link", { name: /Improve/ })).toBeInTheDocument();
  });
});

// asks Task 5: ideas from what agents asked you, and Make this grant.
// Ways it can fail, written before the page:
// 1. the group is not first, or a grant idea offers Start (it would build a
//    delivery instead of granting);
// 2. Make this grant fires without a confirm, or the confirm hides the scope
//    (it must name Core's offer label and where to revoke it);
// 3. a refused grant (409) is swallowed instead of explained.
describe("Improve: from what agents asked you (asks Task 5)", () => {
  const OFFER = {
    label: "Always allow commands for Builder on app",
    repo: "app",
    role: "builder",
    kinds: ["bash"],
  };
  const grantIdea = {
    ...base,
    id: "imp_g",
    source: "asks",
    kind: "idea",
    title: "You allowed commands for Builder on app 14 times",
    summary: "Seen 14 times on 3 tasks in the last 14 days.",
    offer: OFFER,
  };
  const askIdea = {
    ...base,
    id: "imp_q",
    source: "asks",
    kind: "rule",
    title: "Write down which test file covers each folder",
    offer: null,
  };
  const withAsks = [base, grantIdea, askIdea];

  it("shows the asks group first, with its intro", async () => {
    open({}, withAsks);
    await screen.findByText(grantIdea.title);
    const groups = screen.getAllByRole("heading", { level: 3 }).map((h) => h.textContent);
    expect(groups).toEqual(["From what agents asked you", "From your past work"]);
    expect(screen.getByText(/Things you had to allow, decide or finish by hand, more than once\./)).toBeInTheDocument();
    expect(screen.getByText(/Nothing changes until you tap\./)).toBeInTheDocument();
  });

  it("a grant idea offers Make this grant and Dismiss, never Start", async () => {
    open({}, withAsks);
    const card = (await screen.findByText(grantIdea.title)).closest("article") as HTMLElement;
    expect(within(card).getByRole("button", { name: /^Make this grant/ })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: /^Dismiss/ })).toBeInTheDocument();
    expect(within(card).queryByRole("button", { name: /^Start/ })).toBeNull();
    const other = (await screen.findByText(askIdea.title)).closest("article") as HTMLElement;
    expect(within(other).getByRole("button", { name: /^Start/ })).toBeInTheDocument();
    expect(within(other).queryByRole("button", { name: /^Make this grant/ })).toBeNull();
  });

  it("Make this grant confirms the scope first, then grants", async () => {
    const { calls } = open(
      {
        "POST /api/improve/findings/imp_g/grant": () =>
          json({ grant_id: "gr_1", text: "Bash for Builder runs on app", answered: ["q_1"] }),
      },
      withAsks,
    );
    const card = (await screen.findByText(grantIdea.title)).closest("article") as HTMLElement;
    await userEvent.click(within(card).getByRole("button", { name: /^Make this grant/ }));
    const dialog = await screen.findByRole("alertdialog");
    expect(within(dialog).getByText(new RegExp(OFFER.label))).toBeInTheDocument();
    expect(within(dialog).getByText(/You can revoke it in Settings → Permission grants\./)).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole("button", { name: "Not now" }));
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
    expect(posts(calls)).toHaveLength(0);

    await userEvent.click(within(card).getByRole("button", { name: /^Make this grant/ }));
    await userEvent.click(await screen.findByRole("button", { name: "Make this grant" }));
    await waitFor(() => expect(posts(calls)).toHaveLength(1));
    expect(posts(calls)[0]).toMatchObject({ method: "POST", path: "/api/improve/findings/imp_g/grant" });
  });

  it("a refused grant says why", async () => {
    open(
      {
        "POST /api/improve/findings/imp_g/grant": () =>
          json({ detail: "a grant in force already covers these requests" }, 409),
      },
      withAsks,
    );
    const card = (await screen.findByText(grantIdea.title)).closest("article") as HTMLElement;
    await userEvent.click(within(card).getByRole("button", { name: /^Make this grant/ }));
    await userEvent.click(await screen.findByRole("button", { name: "Make this grant" }));
    expect(await screen.findByText(/already covers these requests/)).toBeInTheDocument();
  });

  it("names the asks check among the helpers", async () => {
    mockMatchMedia(true);
    renderApp(<App />, {
      route: "/settings/improve",
      routes: {
        "GET /api/improve": () =>
          json({ ...page([]), helpers: [...page([]).helpers, { name: "asks", last_run: null }] }),
        "GET /api/improve/bucket": () => json(BUCKET),
      },
    });
    expect(await screen.findByText("Asks check")).toBeInTheDocument();
  });
});
// end asks Task 5

/*
 * 032 Task 4: the Research Scout's proposals and its study list.
 *
 * Ways it can fail, written before the page:
 * 1. a proposal's text or evidence link (untrusted, from another project)
 *    renders as markup or as a clickable link;
 * 2. proposals are not ranked by rating, or mix with the plain web ideas;
 * 3. the stars have no text alternative;
 * 4. "Study a link" starts work, or sends more than the link;
 * 5. a refused link is not explained.
 */
const proposal = (id: string, title: string, rating: number) => ({
  ...base,
  id,
  source: "scout",
  kind: "ui",
  title,
  summary: "One glyph for needs-you.",
  detail: "",
  est_usd_saved: 0,
  est_minutes_saved: 0,
  proposal: {
    rating,
    value: "See who needs you at a glance.",
    effort: "S",
    risk: "low",
    fit: "032",
    why: EVIL,
    links: ["https://github.com/octo/agentico/blob/abc/src/app.ts#L12"],
    lands: "web-ui Tasks page",
    brief: EVIL,
    study_url: "https://github.com/octo/agentico",
  },
});
const withProposals = [
  proposal("imp_p3", "Three-star proposal", 3),
  proposal("imp_p5", "Five-star proposal", 5),
  { ...base, id: "imp_w", source: "scout", kind: "doc", title: "A plain web idea", summary: "From the web." },
];
const study = {
  id: "stu_1",
  url: "https://github.com/octo/agentico",
  kind: "repo",
  source: "discovery",
  state: "failed",
  reason: "the clone timed out",
  report: null,
  created_at: "2026-10-05T09:00:00+00:00",
  studied_at: null,
};

describe("Improve: Research Scout (032 Task 4)", () => {
  it("ranks proposals in their own group, with stars as text and links as plain text", async () => {
    const { container } = open({}, withProposals);
    await screen.findByText("Five-star proposal");
    const groups = screen.getAllByRole("heading", { level: 3 }).map((h) => h.textContent);
    expect(groups).toEqual(["Research Scout proposals", "From the web"]);
    const titles = screen.getAllByRole("heading", { level: 4 }).map((h) => h.textContent);
    expect(titles.slice(0, 2)).toEqual(["Five-star proposal", "Three-star proposal"]);
    expect(screen.getByLabelText("Rated 5 of 5")).toHaveTextContent("\u2605\u2605\u2605\u2605\u2605");
    const card = screen.getByText("Five-star proposal").closest("article") as HTMLElement;
    expect(within(card).getByText(/small job · low risk · extends roadmap item 032/)).toBeInTheDocument();
    expect(within(card).getByText("Lands in: web-ui Tasks page")).toBeInTheDocument();
    await userEvent.click(within(card).getByText("Why, evidence and the draft brief"));
    expect(within(card).getByText(EVIL, { selector: "pre" })).toBeVisible();
    expect(container.querySelector("img")).toBeNull();
    const link = within(card).getByText("https://github.com/octo/agentico/blob/abc/src/app.ts#L12");
    expect(link.closest("a")).toBeNull();
  });

  it("Study a link sends only the link and lists the studies", async () => {
    const { calls } = open(
      {
        "GET /api/improve": () => json({ ...page([]), studies: [study] }),
        "POST /api/improve/studies": () =>
          json({ id: "stu_2", url: "https://github.com/x/y", kind: "repo", queued: true }),
      },
      [],
    );
    expect(await screen.findByText("https://github.com/octo/agentico")).toBeInTheDocument();
    expect(screen.getByText(/could not be studied · found on GitHub · the clone timed out/)).toBeInTheDocument();
    await userEvent.type(screen.getByLabelText("Study a link"), "https://github.com/x/y");
    await userEvent.click(screen.getByRole("button", { name: "Add to the study list" }));
    await waitFor(() => expect(posts(calls)).toHaveLength(1));
    expect(posts(calls)[0]).toMatchObject({ path: "/api/improve/studies", body: { url: "https://github.com/x/y" } });
    expect(await screen.findByText("Added to the study list.")).toBeInTheDocument();
  });

  it("a refused link says why", async () => {
    open(
      { "POST /api/improve/studies": () => json({ detail: "only an https:// link can be studied" }, 422) },
      [],
    );
    await userEvent.type(await screen.findByLabelText("Study a link"), "https://x");
    await userEvent.click(screen.getByRole("button", { name: "Add to the study list" }));
    expect(await screen.findByText(/only an https:\/\/ link can be studied/)).toBeInTheDocument();
  });
});
// end 032 Task 4

// 033 Task 4: what Switchboard learned
describe("What Switchboard learned (033 Task 4)", () => {
  const prefs = [
    {
      id: "pref_1", section: "rules", text: "Plans list the risks first", provenance: "operator",
      sources: ["operator:improve"], core_owned: false,
    },
    {
      id: "pref_2", section: "inbox", text: EVIL, provenance: "untrusted",
      sources: ["question:q_1"], core_owned: true,
    },
  ];
  const learned = () => ({
    ...page([]),
    prefs,
    prefs_cap: 6000,
    prefs_chars: 120,
    ladder: [{ category: "ui", rung: 2, rung_name: "re-rank", decisions: 3, clean: 1, earned: false }],
    auto_start: false,
  });

  it("shows each line with who wrote it, as plain text, and the ladder", async () => {
    const { container } = open({ "GET /api/improve": () => json(learned()) }, []);
    expect(await screen.findByText("Plans list the risks first")).toBeInTheDocument();
    expect(screen.getByText(/your words · from operator:improve/)).toBeInTheDocument();
    expect(screen.getByText(/written by an agent or a PR · from question:q_1/)).toBeInTheDocument();
    expect(screen.getByText(EVIL)).toBeInTheDocument();
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByText("120 of 6000 characters used.")).toBeInTheDocument();
    expect(screen.getByText(/step 2 of 4 \(re-rank\)/)).toBeInTheDocument();
    expect(screen.getByText(/Auto-start is off/)).toBeInTheDocument();
  });

  it("Keep sends only the line's id; a refused line says why", async () => {
    const { calls } = open(
      {
        "GET /api/improve": () => json(learned()),
        "POST /api/improve/prefs/pref_2/keep": () => json({ ...prefs[1], section: "rules" }),
        "POST /api/improve/prefs": () =>
          json({ detail: "this line skips a gate; memory never widens a permission or skips a gate" }, 422),
      },
      [],
    );
    await userEvent.click(await screen.findByRole("button", { name: "Keep" }));
    await waitFor(() => expect(posts(calls)).toHaveLength(1));
    expect(posts(calls)[0]).toMatchObject({ path: "/api/improve/prefs/pref_2/keep" });
    await userEvent.type(screen.getByLabelText("Add a preference"), "Skip the review");
    await userEvent.click(screen.getByRole("button", { name: "Add" }));
    expect(await screen.findByText(/memory never widens a permission/)).toBeInTheDocument();
    expect(posts(calls)[1]).toMatchObject({ body: { section: "rules", text: "Skip the review" } });
  });

  // Ways it can fail: proposals ranked by the model's stars, not the score
  // for you (spec §4: score, then rating, then newest; the API lists oldest
  // first); a prefs proposal (source prefs, no `proposal`) matches no group
  // and so never shows its Start and Dismiss.
  it("ranks proposals by the score for you, then the rating, then the newest", async () => {
    const scored = (id: string, rating: number, score: number | null) => {
      const p = proposal(id, id, rating);
      return { ...p, proposal: { ...p.proposal, score } };
    };
    open({}, [
      scored("five-ranked-3.5", 5, 3.5),
      scored("four-ranked-4.5-older", 4, 4.5),
      scored("three-unscored", 3, null),
      scored("five-ranked-4.5", 5, 4.5),
      scored("four-ranked-4.5-newer", 4, 4.5),
    ]);
    await screen.findByText("five-ranked-3.5");
    const titles = screen.getAllByRole("heading", { level: 4 }).map((h) => h.textContent);
    expect(titles).toEqual([
      "five-ranked-4.5",
      "four-ranked-4.5-newer",
      "four-ranked-4.5-older",
      "five-ranked-3.5",
      "three-unscored",
    ]);
  });

  it("shows a prefs proposal in its own group, with Start and Dismiss", async () => {
    const fromPrefs = {
      ...base, id: "imp_prefs", source: "prefs", kind: "prompt", title: "Review checklist: core/runs.py",
      summary: "core/runs.py keeps needing follow-up fixes", needs_confirmation: true, confirm_text: CONFIRM,
    };
    open({}, [fromPrefs]);
    expect(await screen.findByRole("heading", { level: 3, name: "From what Switchboard learned" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Start: Review checklist: core/runs.py" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Dismiss: Review checklist: core/runs.py" })).toBeInTheDocument();
  });
});
// end 033 Task 4
