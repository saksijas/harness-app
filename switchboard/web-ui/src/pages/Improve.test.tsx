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
    expect(names).toEqual(["Your bucket list", "Ideas found", "Paste ideas", "This week"]);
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
