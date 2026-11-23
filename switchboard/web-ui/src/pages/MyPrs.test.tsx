// 090 Task 7: the My PRs page.
//
// Ways it can fail, written first:
// 1. buckets out of order, or an empty bucket drawn, or counts wrong;
// 2. first load (refreshing, no rows) reads as "no open PRs" (Review Focus 5);
// 3. Run offered outside Changes requested, or the started task not linked;
//    a 409 loses the task it names;
// 4. Ping opens with the wrong people, or sends a different set than shown, or
//    drops the pick made for an unmapped reviewer (remember);
// 5. a disabled Ping gives no reason;
// 6. a repeat ping goes out without the operator confirming;
// 7. a failed refresh hides itself or the age of what is shown;
// 8. the off state (404) reads as an error, or a failed re-request has no retry.
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeAll, describe, expect, it } from "vitest";
import { MyPrs } from "./MyPrs";
import { json, renderApp } from "../test/utils";

const NOW = Date.now();
const ago = (min: number) => new Date(NOW - min * 60_000).toISOString();

const pr = (n: number, over: Record<string, unknown> = {}) => ({
  number: n,
  title: `PR title ${n}`,
  url: `https://github.com/octo/app/pull/${n}`,
  draft: false,
  head: `feat-${n}`,
  base: "main",
  head_sha: "abc1234",
  bucket: "review_needed",
  kind: "code",
  review: "review_needed",
  ci: "green",
  merge: "mergeable",
  requested: [],
  changes_by: [],
  changes_at: null,
  task_id: null,
  task_status: null,
  rerequest: null,
  pings: [],
  ...over,
});

const changes = pr(11, { bucket: "changes_requested", review: "changes_requested", changes_by: ["ana"], ci: "failing", merge: "conflicts" });
const needed = pr(12, { requested: ["ana", "bo"], kind: "spec", merge: "stacked:#11" });
const approved = pr(13, { bucket: "approved", review: "approved", kind: "docs", merge: "behind" });
const draft = pr(14, { bucket: "draft", draft: true, review: "none", ci: "not_run" });

const mine = (rows: unknown[], over: Record<string, unknown> = {}) => ({
  repo: "octo/app",
  rows,
  as_of: ago(3),
  refreshing: false,
  refresh_error: null,
  tally: { changes_requested: 0, review_needed: 0, approved: 0, no_review: 0, draft: 0 },
  ...over,
});

const people = (over: Record<string, unknown> = {}) => ({
  people: [
    { id: "U1", name: "ana", display: "Ana Li", first_name: "Ana", email: "ana@x.io" },
    { id: "U2", name: "bo", display: "Bo Kim", first_name: "Bo", email: "bo@x.io" },
    { id: "U3", name: "cy", display: "Cy Dee", first_name: "Cy", email: null },
  ],
  scopes: { ok: true, missing: [] },
  mapped: { ana: "U1" },
  as_of: ago(5),
  refreshing: false,
  refresh_error: null,
  ...over,
});

const base = (rows: unknown[], p = people()) => ({
  "GET /api/my-prs": () => json(mine(rows)),
  "GET /api/my-prs/people": () => json(p),
});

describe("MyPrs", () => {
  beforeAll(() => {
    Element.prototype.setPointerCapture ??= () => {}; // vaul (the sheet) in jsdom
  });

  it("renders buckets in order with counts", async () => {
    renderApp(<MyPrs />, { route: "/my-prs", routes: base([draft, approved, needed, changes]) });
    const heads = await screen.findAllByRole("heading", { level: 2 });
    expect(heads.map((h) => h.textContent)).toEqual(["Changes requested 1", "Review needed 1", "Approved 1", "Draft 1"]);
    expect(screen.queryByRole("heading", { name: /No review yet/ })).toBeNull();
    const card = screen.getByRole("article", { name: "PR #11" });
    expect(within(card).getByRole("link", { name: "#11" })).toHaveAttribute("href", changes.url);
    expect(within(card).getByText("PR title 11")).toBeInTheDocument();
    for (const chip of ["Code", "Changes requested", "CI failing", "Conflicts"]) expect(within(card).getByText(chip)).toBeInTheDocument();
    const spec = screen.getByRole("article", { name: "PR #12" });
    for (const chip of ["Spec or plan", "Review needed", "CI green", "Stacked on #11"]) expect(within(spec).getByText(chip)).toBeInTheDocument();
    expect(within(screen.getByRole("article", { name: "PR #13" })).getByText("Docs only")).toBeInTheDocument();
    expect(within(screen.getByRole("article", { name: "PR #13" })).getByText("Behind main")).toBeInTheDocument();
    expect(screen.getByText(/4 open/)).toBeInTheDocument();
  });

  it("first load shows loading, not empty", async () => {
    let refreshing = true;
    renderApp(<MyPrs />, {
      route: "/my-prs",
      routes: {
        "GET /api/my-prs": () => json(mine([], { refreshing, as_of: null })),
        "GET /api/my-prs/people": () => json(people()),
      },
    });
    expect(await screen.findByRole("status", { name: "Reading your PRs" })).toBeInTheDocument();
    expect(screen.queryByText("No open PRs")).toBeNull();
    refreshing = false;
  });

  it("says no open PRs once the read is done", async () => {
    renderApp(<MyPrs />, { route: "/my-prs", routes: base([]) });
    expect(await screen.findByText("No open PRs")).toBeInTheDocument();
  });

  it("is off when my_prs.repo is not set", async () => {
    renderApp(<MyPrs />, {
      route: "/my-prs",
      routes: { "GET /api/my-prs": () => json({ detail: "My PRs is off: set my_prs.repo" }, 404) },
    });
    expect(await screen.findByText("My PRs is off")).toBeInTheDocument();
    expect(screen.getByText(/my_prs\.repo/)).toBeInTheDocument();
  });

  it("Run shows only on changes requested and links the task after click", async () => {
    const user = userEvent.setup();
    const calls: string[] = [];
    renderApp(<MyPrs />, {
      route: "/my-prs",
      routes: {
        ...base([changes, needed, approved]),
        "POST /api/my-prs/11/run": () => {
          calls.push("run");
          return json({ task_id: "t_abc" }, 201);
        },
      },
    });
    await screen.findByRole("article", { name: "PR #11" });
    expect(screen.getAllByRole("button", { name: "Run" })).toHaveLength(1);
    expect(within(screen.getByRole("article", { name: "PR #12" })).queryByRole("button", { name: "Run" })).toBeNull();
    await user.click(within(screen.getByRole("article", { name: "PR #11" })).getByRole("button", { name: "Run" }));
    const link = await screen.findByRole("link", { name: /t_abc/ });
    expect(link).toHaveAttribute("href", "/tasks/t_abc");
    expect(calls).toEqual(["run"]);
  });

  it("a refused Run links the task it names", async () => {
    const user = userEvent.setup();
    renderApp(<MyPrs />, {
      route: "/my-prs",
      routes: {
        ...base([changes]),
        "POST /api/my-prs/11/run": () => json({ detail: "A task already continues PR #11", task_id: "t_old" }, 409),
      },
    });
    await user.click(await screen.findByRole("button", { name: "Run" }));
    expect(await screen.findByText("A task already continues PR #11")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /t_old/ })).toHaveAttribute("href", "/tasks/t_old");
  });

  it("status line: agent, re-request and pings", async () => {
    const rows = [
      pr(11, {
        bucket: "changes_requested",
        review: "changes_requested",
        task_id: "t_run1",
        task_status: "active", // 090 final fix: a working composed task's status
      }),
      pr(15, {
        bucket: "changes_requested",
        review: "changes_requested",
        task_id: "t_run2",
        task_status: "done",
        rerequest: { task_id: "t_run2", at: ago(2), logins: ["ana"], error: null, state: "done" },
      }),
      pr(16, {
        bucket: "changes_requested",
        review: "changes_requested",
        task_id: "t_run3",
        task_status: "done",
        rerequest: { task_id: "t_run3", at: null, logins: ["ana"], error: "GitHub said 422", state: "failed" },
      }),
      pr(12, { requested: ["ana"], pings: [{ slack_user_id: "U1", name: "Ana", at: ago(120), ok: true }] }),
    ];
    const user = userEvent.setup();
    const calls: string[] = [];
    renderApp(<MyPrs />, {
      route: "/my-prs",
      routes: {
        ...base(rows),
        "POST /api/my-prs/16/rerequest": () => {
          calls.push("again");
          return json({ task_id: "t_run3", at: ago(0), logins: ["ana"], error: null, state: "done" });
        },
      },
    });
    const a = await screen.findByRole("article", { name: "PR #11" });
    expect(within(a).getByText(/Agent on it/)).toBeInTheDocument();
    expect(within(a).getByText("Working")).toBeInTheDocument(); // icon plus word
    expect(within(a).queryByRole("button", { name: "Run" })).toBeNull(); // A: an open task is on it
    expect(within(screen.getByRole("article", { name: "PR #15" })).getByText(/Review re-requested from ana/)).toBeInTheDocument();
    const failed = screen.getByRole("article", { name: "PR #16" });
    expect(within(failed).getByText(/GitHub said 422/)).toBeInTheDocument();
    expect(within(screen.getByRole("article", { name: "PR #12" })).getByText("Pinged Ana 2 h ago")).toBeInTheDocument();
    await user.click(within(failed).getByRole("button", { name: "Re-request review" }));
    await waitFor(() => expect(calls).toEqual(["again"]));
  });

  // 090 final fix
  it("an ended task is the last run, not an agent on it", async () => {
    const rows = [
      pr(11, { bucket: "changes_requested", review: "changes_requested", task_id: "t_q", task_status: "queued" }),
      pr(15, { bucket: "changes_requested", review: "changes_requested", task_id: "t_end", task_status: "done" }),
    ];
    renderApp(<MyPrs />, { route: "/my-prs", routes: base(rows) });
    const queued = await screen.findByRole("article", { name: "PR #11" });
    expect(within(queued).getByText(/Agent on it/)).toBeInTheDocument();
    expect(within(queued).getByText("Waiting")).toBeInTheDocument(); // the plain pill
    expect(within(queued).queryByText("Working")).toBeNull();
    expect(within(queued).queryByText("Needs you")).toBeNull();
    const ended = screen.getByRole("article", { name: "PR #15" });
    expect(within(ended).getByText(/Last run/)).toBeInTheDocument();
    expect(within(ended).queryByText(/Agent on it/)).toBeNull();
  });

  it("a stopped agent says so and offers Re-request review", async () => {
    const user = userEvent.setup();
    const calls: string[] = [];
    const stopped = pr(11, {
      bucket: "changes_requested",
      review: "changes_requested",
      task_id: "t_stop",
      task_status: "cancelled",
      rerequest: { task_id: "t_stop", at: null, logins: ["ana"], error: null, state: "skipped" },
    });
    renderApp(<MyPrs />, {
      route: "/my-prs",
      routes: {
        ...base([stopped]),
        "POST /api/my-prs/11/rerequest": () => {
          calls.push("again");
          return json({ task_id: "t_stop", at: ago(0), logins: ["ana"], error: null, state: "done" });
        },
      },
    });
    const card = await screen.findByRole("article", { name: "PR #11" });
    expect(within(card).getByText("Agent stopped; review not re-requested")).toBeInTheDocument();
    await user.click(within(card).getByRole("button", { name: "Re-request review" }));
    await waitFor(() => expect(calls).toEqual(["again"]));
  });

  it("no Run while the reviewers were asked again and have not answered", async () => {
    const asked = (changes_at: string) =>
      pr(11, {
        bucket: "changes_requested",
        review: "changes_requested",
        task_id: "t_done",
        task_status: "done",
        changes_at,
        rerequest: { task_id: "t_done", at: ago(10), logins: ["ana"], error: null, state: "done" },
      });
    const { unmount } = renderApp(<MyPrs />, { route: "/my-prs", routes: base([asked(ago(60))]) });
    const card = await screen.findByRole("article", { name: "PR #11" });
    expect(within(card).getByText(/Review re-requested from ana/)).toBeInTheDocument();
    expect(within(card).queryByRole("button", { name: "Run" })).toBeNull();
    unmount();
    // a newer review asked for changes again: Run is back
    renderApp(<MyPrs />, { route: "/my-prs", routes: base([asked(ago(1))]) });
    expect(await screen.findByRole("button", { name: "Run" })).toBeInTheDocument();
  });

  it("Ping waits for the first Slack read, then says if it failed", async () => {
    const placeholder = { scopes: { ok: false, missing: ["im:write", "users:read", "chat:write"] }, as_of: null };
    const { unmount } = renderApp(<MyPrs />, {
      route: "/my-prs",
      routes: base([needed], people({ ...placeholder, refreshing: true })),
    });
    expect(await screen.findByText("Reading Slack people…")).toBeInTheDocument();
    expect(screen.queryByText(/Slack token lacks/)).toBeNull();
    unmount();
    renderApp(<MyPrs />, {
      route: "/my-prs",
      routes: base([needed], people({ ...placeholder, refresh_error: "Slack could not be read (auth.test)" })),
    });
    expect(await screen.findByText("Ping is off. Slack could not be read.")).toBeInTheDocument();
    expect(screen.queryByText(/Slack token lacks/)).toBeNull();
  });
  // end 090 final fix

  it("Run is back once the task is over", async () => {
    const done = pr(11, { bucket: "changes_requested", review: "changes_requested", task_id: "t_old", task_status: "done" });
    renderApp(<MyPrs />, { route: "/my-prs", routes: base([done]) });
    expect(await screen.findByRole("button", { name: "Run" })).toBeInTheDocument();
  });

  it("hides the tally while the first read loads", async () => {
    renderApp(<MyPrs />, {
      route: "/my-prs",
      routes: {
        "GET /api/my-prs": () => json(mine([], { refreshing: true, as_of: null })),
        "GET /api/my-prs/people": () => json(people()),
      },
    });
    await screen.findByRole("status", { name: "Reading your PRs" });
    expect(screen.queryByText(/0 open/)).toBeNull();
  });

  it("after a partial failure Send ping does not message the pinged person again", async () => {
    const user = userEvent.setup();
    const sent: { slack_user_ids: string[] }[] = [];
    renderApp(<MyPrs />, {
      route: "/my-prs",
      routes: {
        ...base([pr(12, { requested: ["ana", "bo"] })], people({ mapped: { ana: "U1", bo: "U2" } })),
        "POST /api/my-prs/12/ping": (body) => {
          sent.push(body as { slack_user_ids: string[] });
          return sent.length === 1
            ? json([
                { slack_user_id: "U1", ok: true, ts: "1.1" },
                { slack_user_id: "U2", ok: false, error: "user_not_found" },
              ])
            : json([{ slack_user_id: "U2", ok: true, ts: "1.2" }]);
        },
      },
    });
    await user.click(await screen.findByRole("button", { name: "Ping" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Send ping" }));
    expect(await within(dialog).findByText(/Bo Kim: user_not_found/)).toBeInTheDocument();
    expect(within(dialog).queryByRole("checkbox", { name: /Ana Li/ })).toBeNull();
    await user.click(within(dialog).getByRole("button", { name: "Send ping" }));
    await waitFor(() => expect(sent.map((x) => x.slack_user_ids)).toEqual([["U1", "U2"], ["U2"]]));
  });

  it("an empty ping result does not close the sheet or toast", async () => {
    const user = userEvent.setup();
    renderApp(<MyPrs />, {
      route: "/my-prs",
      routes: { ...base([pr(12, { requested: ["ana"] })]), "POST /api/my-prs/12/ping": () => json([]) },
    });
    await user.click(await screen.findByRole("button", { name: "Ping" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Send ping" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Send ping" })).toBeEnabled());
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("Ping disabled while Slack people are not read still says why", async () => {
    renderApp(<MyPrs />, {
      route: "/my-prs",
      routes: { "GET /api/my-prs": () => json(mine([needed])), "GET /api/my-prs/people": () => json({ detail: "x" }, 500) },
    });
    expect(await screen.findByText("Ping is off. Slack people could not be read.")).toBeInTheDocument();
  });

  it("Ping dialog preselects mapped reviewers and sends", async () => {
    const user = userEvent.setup();
    const sent: unknown[] = [];
    renderApp(<MyPrs />, {
      route: "/my-prs",
      routes: {
        ...base([needed]),
        "POST /api/my-prs/12/ping": (body) => {
          sent.push(body);
          return json([
            { slack_user_id: "U1", ok: true, ts: "1.1" },
            { slack_user_id: "U2", ok: true, ts: "1.2" },
          ]);
        },
      },
    });
    await user.click(await screen.findByRole("button", { name: "Ping" }));
    const dialog = await screen.findByRole("dialog", { name: "Ping about #12" });
    // ana is mapped, so preselected; bo is not, so the dialog asks
    expect(within(dialog).getByRole("checkbox", { name: /Ana Li/ })).toBeChecked();
    expect(within(dialog).queryByRole("checkbox", { name: /Bo Kim/ })).toBeNull();
    await user.selectOptions(within(dialog).getByLabelText("Slack person for bo"), "U2");
    expect(within(dialog).getByRole("checkbox", { name: /Bo Kim/ })).toBeChecked();
    await user.type(within(dialog).getByLabelText("Note (optional)"), "please look today");
    await user.click(within(dialog).getByRole("button", { name: "Send ping" }));
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toEqual({
      slack_user_ids: ["U1", "U2"],
      note: "please look today",
      confirm: false,
      remember: { bo: "U2" },
    });
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Ping about #12" })).toBeNull());
  });

  it("an unchecked person is not pinged", async () => {
    const user = userEvent.setup();
    const sent: unknown[] = [];
    renderApp(<MyPrs />, {
      route: "/my-prs",
      routes: {
        ...base([pr(12, { requested: ["ana"] })], people({ mapped: { ana: "U1" } })),
        "POST /api/my-prs/12/ping": (body) => {
          sent.push(body);
          return json([{ slack_user_id: "U3", ok: true, ts: "1.1" }]);
        },
      },
    });
    await user.click(await screen.findByRole("button", { name: "Ping" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("checkbox", { name: /Ana Li/ }));
    expect(within(dialog).getByRole("button", { name: "Send ping" })).toBeDisabled();
    await user.selectOptions(within(dialog).getByLabelText("Add a person"), "U3");
    await user.click(within(dialog).getByRole("button", { name: "Send ping" }));
    await waitFor(() => expect(sent).toEqual([{ slack_user_ids: ["U3"], note: null, confirm: false, remember: {} }]));
  });

  it("Ping disabled shows the scope reason", async () => {
    renderApp(<MyPrs />, {
      route: "/my-prs",
      routes: base([needed], people({ scopes: { ok: false, missing: ["im:write"] } })),
    });
    const button = await screen.findByRole("button", { name: "Ping" });
    expect(button).toBeDisabled();
    expect(
      await screen.findByText("Ping is off. Slack token lacks im:write: add it to the user token and reinstall."),
    ).toBeInTheDocument();
  });

  it("repeat ping asks to confirm then resends with confirm:true", async () => {
    const user = userEvent.setup();
    const sent: { confirm: boolean }[] = [];
    renderApp(<MyPrs />, {
      route: "/my-prs",
      routes: {
        ...base([pr(12, { requested: ["ana"] })]),
        "POST /api/my-prs/12/ping": (body) => {
          sent.push(body as { confirm: boolean });
          return (body as { confirm: boolean }).confirm
            ? json([{ slack_user_id: "U1", ok: true, ts: "1.1" }])
            : json({ detail: "Pinged Ana 1 h ago" }, 409);
        },
      },
    });
    await user.click(await screen.findByRole("button", { name: "Ping" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Send ping" }));
    expect(await within(dialog).findByText("Pinged Ana 1 h ago")).toBeInTheDocument();
    expect(sent.map((s) => s.confirm)).toEqual([false]);
    await user.click(within(dialog).getByRole("button", { name: "Ping again" }));
    await waitFor(() => expect(sent.map((s) => s.confirm)).toEqual([false, true]));
  });

  it("a Slack error is shown per person and the dialog stays", async () => {
    const user = userEvent.setup();
    renderApp(<MyPrs />, {
      route: "/my-prs",
      routes: {
        ...base([pr(12, { requested: ["ana"] })]),
        "POST /api/my-prs/12/ping": () => json([{ slack_user_id: "U1", ok: false, error: "user_not_found" }]),
      },
    });
    await user.click(await screen.findByRole("button", { name: "Ping" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Send ping" }));
    expect(await within(dialog).findByText(/Ana Li: user_not_found/)).toBeInTheDocument();
  });

  it("refresh error is shown with as_of", async () => {
    renderApp(<MyPrs />, {
      route: "/my-prs",
      routes: {
        "GET /api/my-prs": () => json(mine([approved], { refresh_error: "gh timed out" })),
        "GET /api/my-prs/people": () => json(people()),
      },
    });
    expect(await screen.findByText(/Couldn't refresh: gh timed out/)).toBeInTheDocument();
    expect(screen.getByText(/As of 3 min ago/)).toBeInTheDocument();
    expect(screen.getByRole("article", { name: "PR #13" })).toBeInTheDocument();
  });

  it("Refresh posts and the header names the repo", async () => {
    const user = userEvent.setup();
    const calls: string[] = [];
    renderApp(<MyPrs />, {
      route: "/my-prs",
      routes: {
        ...base([approved]),
        "POST /api/my-prs/refresh": () => {
          calls.push("refresh");
          return json(mine([approved]), 202);
        },
      },
    });
    expect(await screen.findByText("octo/app")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(calls).toEqual(["refresh"]));
  });
});
