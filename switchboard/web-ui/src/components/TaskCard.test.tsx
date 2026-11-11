// Pair Task 16: the shared task card. Ways it can fail, written first: a tint
// on a working or idle card; agent text rendered as HTML or Markdown; two
// primary buttons, or the rest of the actions outside the "⋯" menu; a Deliver
// card without its step; children listed as cards of their own; the unread
// dot missing.
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Toaster } from "sonner"; // 075 Task 3
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Card } from "../api/types";
import { cardMeta, stepLine, waitingLine } from "../lib/cards";
import { json, mockApi, renderPage } from "../test/utils";
import { StateDot, TaskCard } from "./TaskCard";

export function card(over: Partial<Card> = {}): Card {
  return {
    task_id: "t_1",
    title: "Add login",
    state: "working",
    dot: "working",
    preview: "",
    preview_kind: "none",
    repo: "app",
    branch: "sb/t_1-add-login",
    age_seconds: 240,
    primary: { label: "Open", action: "open", href: "/tasks/t_1", question_id: null, item_key: null },
    menu: [{ label: "Open task", action: "open_task", href: "/tasks/t_1", question_id: null, item_key: null }],
    step: null,
    children: [],
    unread: false,
    settled_at: null,
    waiting_until: null,
    why: null, // 068 Task 5
    declines: [], // 069 Task 4
    ...over,
  };
}

const show = (c: Card, variant: "board" | "header" = "board") => {
  mockApi({});
  return renderPage(<TaskCard card={c} variant={variant} />);
};

describe("TaskCard", () => {
  // 068 Task 5: why a composed task waits. Ways it can fail: no reason on a
  // waiting card; the evidence shown without asking or rendered as HTML; a
  // "Why stuck" control on a card with no reason.
  it("shows why it waits, with its evidence behind Why stuck", async () => {
    const { container } = show(
      card({
        state: "idle",
        dot: "neutral",
        why: {
          kind: "waits",
          who: "reviewer",
          label: "⏳ Waits: reviewer",
          evidence: ["review agent t_2 (codex) is running, started 2026-11-10T09:00:00+00:00", "<b>x</b>"],
        },
      }),
    );
    expect(screen.getByText("⏳ Waits: reviewer")).toBeInTheDocument();
    const why = screen.getByText("Why stuck");
    expect(screen.getByText(/review agent t_2/)).not.toBeVisible();
    await userEvent.click(why);
    expect(screen.getByText(/review agent t_2/)).toBeVisible();
    expect(screen.getByText("<b>x</b>")).toBeInTheDocument();
    expect(container.querySelector(".card-why b")).toBeNull();
  });

  // 069 Task 4: the loop guard's declines. Ways it can fail: none listed;
  // the reviewer's text rendered as HTML; Reopen calls nothing; a list on a
  // card with none.
  it("lists declined review findings, each with Reopen", async () => {
    const path = "/api/tasks/t_1/review-declines/t_2.1/reopen";
    const calls = mockApi({ [`POST ${path}`]: () => json({ detail: "Reopened" }) });
    const { container } = renderPage(
      <TaskCard
        variant="board"
        card={card({
          declines: [
            {
              decline_id: "t_2.1",
              agent_id: "t_2",
              severity: "Important",
              where: "app/report.py:3",
              text: "<b>slow</b> loop",
              reason: "unchanged since your first review at abc1234",
            },
          ],
        })}
      />,
    );
    expect(screen.getByText("Important · app/report.py:3 — <b>slow</b> loop")).toBeInTheDocument();
    expect(container.querySelector(".card-declines b")).toBeNull();
    await userEvent.click(screen.getByText("1 declined review finding(s)"));
    await userEvent.click(screen.getByRole("button", { name: "Reopen" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === path)).toBe(true));
  });

  it("lists no declines on a card with none", () => {
    show(card());
    expect(screen.queryByText(/declined review finding/)).toBeNull();
  });

  it("shows no Why stuck without a reason", () => {
    show(card());
    expect(screen.queryByText("Why stuck")).toBeNull();
  });

  it("tints only Needs you and Done", () => {
    const { unmount } = show(card({ state: "needs_you", dot: "attention" }));
    expect(screen.getByRole("article", { name: /Add login/ })).toHaveAttribute("data-tint", "attention");
    unmount();
    const done = show(card({ state: "done", dot: "success" }));
    expect(screen.getByRole("article", { name: /Add login/ })).toHaveAttribute("data-tint", "success");
    done.unmount();
    for (const state of ["working", "idle"] as const) {
      const r = show(card({ state, dot: state === "idle" ? "neutral" : "working" }));
      expect(screen.getByRole("article", { name: /Add login/ })).not.toHaveAttribute("data-tint");
      r.unmount();
    }
  });

  it("renders a hostile preview as text", () => {
    const { container } = show(
      card({ preview: "<img src=x onerror=alert(1)> one\n**two**", preview_kind: "message" }),
    );
    const preview = container.querySelector("p.card-preview") as HTMLElement;
    expect(preview.textContent).toBe("<img src=x onerror=alert(1)> one\n**two**");
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("strong")).toBeNull();
  });

  it("has one primary button and the rest in ⋯", async () => {
    const { container } = show(
      card({
        state: "needs_you",
        dot: "attention",
        primary: { label: "Answer", action: "answer", href: "/questions/q_1", question_id: "q_1", item_key: "question:q_1" },
        menu: [
          { label: "Open task", action: "open_task", href: "/tasks/t_1", question_id: null, item_key: null },
          { label: "Snooze 1 hour", action: "snooze", href: null, question_id: null, item_key: "question:q_1" },
        ],
      }),
    );
    expect(container.querySelectorAll(".button-primary")).toHaveLength(1);
    expect(screen.getByRole("link", { name: "Answer" })).toHaveAttribute("href", "/questions/q_1");
    await userEvent.click(screen.getByRole("button", { name: "More actions for Add login" }));
    const menu = screen.getByRole("menu");
    expect(within(menu).getAllByRole("menuitem").map((b) => b.textContent)).toEqual(["Open task", "Snooze 1 hour"]);
  });

  it("snoozes its item for an hour from the menu", async () => {
    const calls = mockApi({});
    renderPage(
      <TaskCard
        variant="board"
        card={card({
          state: "needs_you",
          dot: "attention",
          menu: [{ label: "Snooze 1 hour", action: "snooze", href: null, question_id: null, item_key: "question:q_1" }],
        })}
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "More actions for Add login" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Snooze 1 hour" }));
    const sent = await waitFor(() => {
      const got = calls.find((c) => decodeURIComponent(c.path) === "/api/inbox/items/question:q_1/snooze");
      expect(got).toBeDefined();
      return got;
    });
    expect(sent?.method).toBe("POST");
    const until = new Date((sent?.body as { until: string }).until).getTime();
    expect(Math.abs(until - Date.now() - 3_600_000)).toBeLessThan(60_000);
  });

  // Orchestrator push_branch: the agent/CI push question on the card. Ways
  // it can fail: Allow navigates or pushes without asking first; Deny calls
  // the wrong endpoint; the ask id is taken from anything but the item key.
  it("answers the push question: Allow asks first, Deny from the menu", async () => {
    const calls = mockApi({
      "POST /api/ci-gate/pc_1/allow": () => json({ id: "pc_1", status: "pushed", detail: "Pushed 1 commit" }),
      "POST /api/ci-gate/pc_1/deny": () => json({ id: "pc_1", status: "denied", detail: "Not pushed" }),
    });
    renderPage(
      <TaskCard
        variant="board"
        card={card({
          state: "needs_you",
          dot: "attention",
          primary: { label: "Allow push", action: "allow_push", href: null, question_id: null, item_key: "push_ci:pc_1" },
          menu: [{ label: "Deny push", action: "deny_push", href: null, question_id: null, item_key: "push_ci:pc_1" }],
        })}
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Allow push" }));
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(0); // asked first
    await userEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Allow push" }));
    await waitFor(() => expect(calls.map((c) => c.path)).toContain("/api/ci-gate/pc_1/allow"));
    await userEvent.click(screen.getByRole("button", { name: "More actions for Add login" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Deny push" }));
    await waitFor(() => expect(calls.map((c) => c.path)).toContain("/api/ci-gate/pc_1/deny"));
  });

  // 075 Task 3: a server button shows that it works. Failure modes: the
  // primary looks idle while its call runs (and a second tap sends again);
  // what Core did is not said; a refused call hides why or stays disabled.
  const PUSH_ITEM = "push_ci:pc_1"; // the push question's Inbox item id (not a credential)
  const pushCard = (action: "allow_push" | "deny_push", label: string) =>
    card({
      state: "needs_you",
      dot: "attention",
      primary: { label, action, href: null, question_id: null, item_key: PUSH_ITEM },
      menu: [],
    });

  it("the primary shows Working… while its call runs, then what Core did", async () => {
    let answer: (r: Response) => void = () => {};
    const calls = mockApi({
      "POST /api/ci-gate/pc_1/deny": () => new Promise<Response>((done) => (answer = done)),
    });
    renderPage(
      <>
        <Toaster />
        <TaskCard variant="board" card={pushCard("deny_push", "Deny push")} />
      </>,
    );
    await userEvent.click(screen.getByRole("button", { name: "Deny push" }));
    const busy = await screen.findByRole("button", { name: "Working…" });
    expect(busy).toBeDisabled();
    expect(busy).toHaveAttribute("aria-busy", "true");
    await userEvent.click(busy);
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(1);
    answer(json({ id: "pc_1", status: "denied", detail: "Not pushed: denied from the card" }));
    expect(await screen.findByText("Not pushed: denied from the card")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Deny push" })).toBeEnabled();
  });

  it("a refused primary says why in the card and can be pressed again", async () => {
    mockApi({ "POST /api/ci-gate/pc_1/deny": () => json({ detail: "this push was already answered" }, 409) });
    renderPage(<TaskCard variant="board" card={pushCard("deny_push", "Deny push")} />);
    await userEvent.click(screen.getByRole("button", { name: "Deny push" }));
    expect(await screen.findByText(/this push was already answered/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Deny push" })).toBeEnabled();
  });

  it("a Stop from the menu says Stop sent", async () => {
    mockApi({ "POST /api/runs/r_1/stop": () => json({ id: "r_1", status: "stopped" }) });
    renderPage(
      <>
        <Toaster />
        <TaskCard
          variant="board"
          card={card({ menu: [{ label: "Stop", action: "stop", href: "/runs/r_1", question_id: null, item_key: null }] })}
        />
      </>,
    );
    await userEvent.click(screen.getByRole("button", { name: "More actions for Add login" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Stop" }));
    await userEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Stop" }));
    expect(await screen.findByText("Stop sent")).toBeInTheDocument();
  });
  // end 075 Task 3

  it("shows the step and cycle on a Deliver card", () => {
    show(card({ step: { label: "Build", cycle: 2 } }));
    expect(screen.getByText("Build · round 2")).toBeInTheDocument();
  });

  it("folds children behind '2 agents'", async () => {
    const kid = { role: "review", dot: "working" as const, preview: "Reading", age_seconds: 60 };
    show(card({ children: [{ ...kid, task_id: "t_2" }, { ...kid, task_id: "t_3", role: "research" }] }));
    const fold = screen.getByText("2 agents");
    const details = fold.closest("details") as HTMLDetailsElement;
    expect(details.open).toBe(false);
    await userEvent.click(fold);
    expect(details.open).toBe(true);
    expect(within(details).getByRole("link", { name: /Review helper/ })).toHaveAttribute("href", "/tasks/t_2");
    expect(within(details).getByRole("link", { name: /Research helper/ })).toHaveAttribute("href", "/tasks/t_3");
    expect(screen.getAllByRole("article")).toHaveLength(1); // the children are not cards
  });

  it("shows the unread dot and the state in words", () => {
    show(card({ unread: true, state: "needs_you", dot: "danger" }));
    expect(screen.getByRole("img", { name: "Unread" })).toBeInTheDocument();
    expect(screen.getByRole("img", { name: "Stopped" })).toBeInTheDocument();
  });

  it("the header variant offers no Open of the page it heads", () => {
    show(card(), "header");
    expect(screen.queryByRole("link", { name: "Open" })).toBeNull();
    expect(screen.queryByRole("button", { name: /More actions/ })).toBeNull();
  });
});

describe("StateDot and the lines", () => {
  it("names the state", () => {
    mockApi({});
    renderPage(<StateDot dot="attention" label="Needs you" />);
    expect(screen.getByRole("img", { name: "Needs you" })).toBeInTheDocument();
  });

  it("cardMeta and stepLine", () => {
    expect(cardMeta(card())).toBe("app · sb/t_1-add-login · 4m");
    expect(cardMeta(card({ branch: null, age_seconds: 7200 }))).toBe("app · 2h");
    expect(cardMeta(card({ age_seconds: 20 }))).toBe("app · sb/t_1-add-login · now");
    // 037 Task 1: the board's cost; no price (null) or no cost field: none shown
    expect(cardMeta(card({ cost_usd: 4.2 }))).toBe("app · sb/t_1-add-login · 4m · $4.20");
    expect(cardMeta(card({ cost_usd: null }))).toBe("app · sb/t_1-add-login · 4m");
    expect(stepLine({ label: "Build", cycle: 2 })).toBe("Build · round 2");
    expect(stepLine({ label: "Plan", cycle: null })).toBe("Plan");
  });

  // Pair Task 11 fix round 1: a run waiting quietly for its account's reset
  // The card reads the clock to decide whether to name the day: fix it to the
  // morning of the reset's own local day, so the line has no weekday whatever
  // the date or the time zone the suite runs in.
  afterEach(() => {
    vi.useRealTimers();
  });

  it("shows a quiet limit wait instead of working", () => {
    vi.useFakeTimers({ now: new Date(2026, 9, 19, 9, 0), toFake: ["Date"] });
    const at = new Date(2026, 9, 19, 14, 30); // the same local day, later
    const until = at.toISOString();
    const time = at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    show(card({ waiting_until: until }));
    expect(screen.getByText(`Waiting for capacity until ${time}`)).toBeInTheDocument();
    expect(screen.getByRole("img", { name: "Waiting for capacity" })).toBeInTheDocument();
    expect(screen.queryByRole("img", { name: "Working" })).toBeNull();
  });

  it("names the day when the reset is not today", () => {
    const now = new Date(2026, 9, 19, 9, 0); // Monday 19 October, local
    const today = new Date(2026, 9, 19, 14, 30);
    const thursday = new Date(2026, 9, 22, 14, 30);
    const hm = (d: Date) => d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    const wd = thursday.toLocaleDateString([], { weekday: "short" });
    expect(waitingLine({ waiting_until: today.toISOString() }, now)).toBe(
      `Waiting for capacity until ${hm(today)}`,
    );
    expect(waitingLine({ waiting_until: thursday.toISOString() }, now)).toBe(
      `Waiting for capacity until ${wd} ${hm(thursday)}`,
    );
  });

  it("shows no wait line for a working run", () => {
    show(card());
    expect(screen.queryByText(/Waiting for capacity/)).toBeNull();
    expect(screen.getByRole("img", { name: "Working" })).toBeInTheDocument();
  });
  // end Pair Task 11
});
