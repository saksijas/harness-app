/*
 * 086 T1, the plan gate bar. Failure modes (spec §1), written first:
 * 1. Approve is tapped before the end of the plan was on screen.
 * 2. A browser without IntersectionObserver never arms Approve.
 * 3. Core refuses a stale approval (409) and the bar shows a bare error.
 * 4. The question was answered elsewhere: the bar stays and a tap errors.
 * 5. "Request changes" is sent empty, or twice by a double tap.
 * 6. Stop goes without asking.
 * 7. An older version (?version=1) shows an active bar.
 */
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useRef } from "react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { question } from "../test/fixtures";
import { json, mockApi, mockMatchMedia, renderPage } from "../test/utils";
import { ComposedPlan } from "./ComposedPlan";
import { ANSWERED, NEWER_PLAN, PlanGateBar } from "./PlanGateBar";

const T = "t_1";
const Q = "q_plan1";
const AT = "2026-11-12T10:00:00Z";
const ANSWER = `POST /api/questions/${Q}/answer`;
const PLAN_GET = `GET /api/tasks/${T}/plan`;

const pending = () => question({ id: Q, run_id: null, kind: "approval", body: { compose: "plan", actions: ["approve", "comment", "stop"] } });
const answeredQ = () => question({ id: Q, run_id: null, kind: "approval", status: "answered", body: { compose: "plan" } });
const version = (n: number, state: string) => ({
  version: n, state, path: "docs/plan.md", commit: `c${n}abcdef012345`, blob: `b${n}`, bytes: 5, saved_at: AT,
});
const planOut = (over: Record<string, unknown> = {}) => ({
  approved: false, approved_by: null, asks: [], blob: "b2", commit: "c2abcdef012345", path: "docs/plan.md",
  question_id: Q, text: "# Plan\n\nBody", verified: true, version: 2,
  versions: [version(1, "replaced"), version(2, "asked")], ...over,
});

class FakeObserver {
  static all: FakeObserver[] = [];
  constructor(private cb: (entries: { isIntersecting: boolean }[]) => void) {
    FakeObserver.all.push(this);
  }
  observe() {}
  disconnect() {}
  fire(isIntersecting: boolean) {
    act(() => this.cb([{ isIntersecting }]));
  }
}

function Harness() {
  const end = useRef<HTMLDivElement>(null);
  return (
    <main>
      <h1>Plan</h1>
      <div ref={end} />
      <PlanGateBar taskId={T} questionId={Q} end={end} />
    </main>
  );
}

beforeEach(() => {
  FakeObserver.all = [];
  mockMatchMedia(false);
  vi.stubGlobal("IntersectionObserver", FakeObserver);
  Element.prototype.setPointerCapture = () => {}; // vaul (the sheet) in jsdom
  Element.prototype.releasePointerCapture = () => {};
});
afterEach(() => vi.unstubAllGlobals());

const approve = () => screen.getByRole("button", { name: /approve/i });

test("Approve stays disabled until the end of the plan intersects", async () => {
  mockApi({ [`GET /api/questions/${Q}`]: () => json(pending()) });
  renderPage(<Harness />);
  await screen.findByRole("button", { name: "Request changes" });
  expect(approve()).toBeDisabled();
  expect(approve()).toHaveTextContent("Read to the end to approve");
  expect(approve()).toHaveAccessibleDescription("Scroll to the end of the plan to approve it.");
  expect(screen.getByRole("button", { name: "Request changes" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Stop" })).toBeEnabled();
  FakeObserver.all[0]?.fire(false);
  expect(approve()).toBeDisabled();
  FakeObserver.all[0]?.fire(true);
  await waitFor(() => expect(approve()).toBeEnabled());
  expect(approve()).toHaveTextContent("Approve");
});

test("with no IntersectionObserver Approve is armed at once", async () => {
  vi.stubGlobal("IntersectionObserver", undefined);
  mockApi({ [`GET /api/questions/${Q}`]: () => json(pending()) });
  renderPage(<Harness />);
  await screen.findByRole("button", { name: "Request changes" });
  expect(approve()).toBeEnabled();
});

test("Approve posts {action: approve} once, even on a double tap", async () => {
  const calls = mockApi({
    [`GET /api/questions/${Q}`]: () => json(pending()),
    [ANSWER]: () => json(pending()),
  });
  vi.stubGlobal("IntersectionObserver", undefined);
  renderPage(<Harness />);
  await screen.findByRole("button", { name: "Request changes" });
  const user = userEvent.setup();
  await user.dblClick(approve());
  await waitFor(() => expect(calls.filter((c) => c.path === `/api/questions/${Q}/answer`)).toHaveLength(1));
  expect(calls.find((c) => c.method === "POST")?.body).toEqual({ answer: { action: "approve" } });
});

test("a 422 stale approval shows the newer-version message and reads the plan again", async () => {
  let reads = 0;
  mockApi({
    [PLAN_GET]: () => {
      reads += 1;
      return json(planOut());
    },
    [`GET /api/questions/${Q}`]: () => json(pending()),
    [ANSWER]: () => json({ detail: "a newer plan was asked" }, 422),
  });
  vi.stubGlobal("IntersectionObserver", undefined);
  planPage("");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Approve" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(NEWER_PLAN);
  expect(NEWER_PLAN).toBe("A newer version of this plan was asked. Showing it now.");
  await waitFor(() => expect(reads).toBeGreaterThan(1));
});

test("a 409 (answered elsewhere) says so and reads the plan again", async () => {
  let reads = 0;
  mockApi({
    [PLAN_GET]: () => {
      reads += 1;
      return json(planOut());
    },
    [`GET /api/questions/${Q}`]: () => json(pending()),
    [ANSWER]: () => json({ detail: "a newer plan was asked" }, 409),
  });
  vi.stubGlobal("IntersectionObserver", undefined);
  planPage("");
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Approve" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(ANSWERED);
  await waitFor(() => expect(reads).toBeGreaterThan(1));
});

test("an empty Request changes cannot be sent; text is trimmed and sent once", async () => {
  const calls = mockApi({
    [`GET /api/questions/${Q}`]: () => json(pending()),
    [ANSWER]: () => json(pending()),
  });
  renderPage(<Harness />);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Request changes" }));
  const send = await screen.findByRole("button", { name: "Send" });
  const box = screen.getByRole("textbox", { name: "What should change in the plan?" });
  expect(box).toHaveAttribute("maxlength", "2000");
  expect(send).toBeDisabled();
  await user.type(box, "   ");
  expect(send).toBeDisabled();
  await user.type(box, " Split the session work ");
  expect(send).toBeEnabled();
  await user.dblClick(send);
  await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(1));
  expect(calls.find((c) => c.method === "POST")?.body).toEqual({
    answer: { action: "comment", text: "Split the session work" },
  });
});

test("Stop asks first, and sends only after the confirmation", async () => {
  const calls = mockApi({
    [`GET /api/questions/${Q}`]: () => json(pending()),
    [ANSWER]: () => json(pending()),
  });
  renderPage(<Harness />);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Stop" }));
  await screen.findByRole("alertdialog");
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
  await user.click(screen.getByRole("button", { name: "Keep it" }));
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
  await user.click(screen.getAllByRole("button", { name: "Stop" })[0] as HTMLElement);
  await user.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Stop" }));
  await waitFor(() => expect(calls.find((c) => c.method === "POST")?.body).toEqual({ answer: { action: "stop" } }));
});

test("an answered question removes the bar and focus goes to the heading", async () => {
  let status = pending();
  mockApi({ [`GET /api/questions/${Q}`]: () => json(status) });
  const { client } = renderPage(<Harness />);
  const stop = await screen.findByRole("button", { name: "Stop" });
  stop.focus();
  status = answeredQ();
  await act(() => client.invalidateQueries());
  await waitFor(() => expect(screen.queryByRole("button", { name: "Request changes" })).toBeNull());
  await waitFor(() => expect(screen.getByRole("heading", { name: "Plan" })).toHaveFocus());
});

function planPage(version_param: string) {
  return renderPage(<ComposedPlan taskId={T} title="Login" />, {
    path: `/tasks/${T}/plan${version_param}`,
    route: "/tasks/:taskId/plan",
  });
}

test("the latest asked version shows the bar", async () => {
  mockApi({
    [PLAN_GET]: () => json(planOut()),
    [`GET /api/questions/${Q}`]: () => json(pending()),
  });
  planPage("");
  expect(await screen.findByRole("group", { name: "Plan decision" })).toBeInTheDocument();
  expect(screen.getByTestId("plan-end")).toBeInTheDocument();
});

test("?version=1 shows no bar, only the way to the latest", async () => {
  mockApi({
    [PLAN_GET]: () => json(planOut({ version: 1, text: "old", question_id: Q })),
    [`GET /api/questions/${Q}`]: () => json(pending()),
  });
  planPage("?version=1");
  await screen.findByRole("link", { name: /Read the latest version/ });
  expect(screen.queryByRole("group", { name: "Plan decision" })).toBeNull();
  expect(screen.queryByRole("button", { name: /approve/i })).toBeNull();
});

test("an approved plan has no bar", async () => {
  mockApi({
    [PLAN_GET]: () => json(planOut({ question_id: null, approved: true, versions: [version(1, "replaced"), version(2, "approved")] })),
  });
  planPage("");
  await screen.findByText("Approved");
  expect(screen.queryByRole("group", { name: "Plan decision" })).toBeNull();
});

test("a missing end sentinel arms Approve instead of leaving it stuck", async () => {
  mockApi({ [`GET /api/questions/${Q}`]: () => json(pending()) });
  function NoEnd() {
    const end = useRef<HTMLDivElement>(null);
    return <PlanGateBar taskId={T} questionId={Q} end={end} />;
  }
  renderPage(<NoEnd />);
  await screen.findByRole("button", { name: "Request changes" });
  await waitFor(() => expect(approve()).toBeEnabled());
});
