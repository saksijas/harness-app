// P2e Task 4: the task page's parts (UI review U4, U10, U11).
// Ways they can fail, written first:
// 1. PrRow says "Open" for a merged or closed PR, or a paused watch reads as watching;
// 2. PrRow's checks read a bare verdict word ("failed") instead of counts, or count a
//    skipped check, or say "passed" with nothing judged;
// 3. a non-https PR URL (javascript:, http:) becomes a link (the receipt URL is raw);
// 4. Stop on a watch has no Undo, or Undo does not re-watch;
// 5. the header's one action is missing, doubled, or an open_pr action links a bad URL;
// 6. a folded stage card still shows its body, or the open one hides it from the a11y tree;
// 7. Details is a side column on a phone or a sheet on a desktop;
// 8. the sticky bar is not a named group.
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import { afterEach, describe, expect, test, vi } from "vitest";
import { pillOf } from "../lib/status";
import { json, mockApi, renderPage } from "../test/utils";
import { DetailsPanel } from "./DetailsPanel";
import { NextActionButton, PageHeader } from "./PageHeader";
import { checksText, PrRow, prStateOf, type PrRowWatch } from "./PrRow";
import { StageCard } from "./StageCard";
import { StickyActionBar } from "./StickyActionBar";

const W: PrRowWatch = {
  id: "pw_1",
  url: "https://github.com/octo/app/pull/7",
  slug: "octo/app",
  number: 7,
  state: "watching",
  stop_reason: null,
  pr_state: "OPEN",
  checks: "passed",
  checks_passed: 3,
  checks_failing: 0,
  checks_total: 3,
  open_comments: 2,
};

describe("PrRow", () => {
  test("state words: Open, Draft, Merged, Closed, Watching paused", () => {
    expect(prStateOf({}).word).toBe("Open");
    expect(prStateOf({ draft: true }).word).toBe("Draft");
    expect(prStateOf({ watch: { ...W, state: "stopped", stop_reason: "merged" } }).word).toBe("Merged");
    expect(prStateOf({ watch: { ...W, pr_state: "MERGED" } }).word).toBe("Merged");
    expect(prStateOf({ watch: { ...W, state: "stopped", stop_reason: "closed" } }).word).toBe("Closed");
    expect(prStateOf({ watch: { ...W, state: "parked" } }).word).toBe("Watching paused");
    // stopped by the operator: the PR itself is still open (and a draft stays a draft)
    expect(prStateOf({ draft: true, watch: { ...W, state: "stopped", stop_reason: "operator" } }).word).toBe("Draft");
  });

  test("checks in counts, never a bare verdict", () => {
    expect(checksText(W)).toBe("3 of 3 passed");
    expect(checksText({ ...W, checks: "failed", checks_passed: 2, checks_failing: 1, checks_total: 3 })).toBe("1 failing");
    expect(checksText({ ...W, checks: "pending", checks_passed: 1, checks_failing: 0, checks_total: 3 })).toBe("1 of 3 passed, the rest running");
    expect(checksText({ ...W, checks: "none", checks_passed: 0, checks_total: 0 })).toBe("No checks");
    expect(checksText({ ...W, checks: "unknown", checks_passed: 0, checks_total: 0 })).toBe("Checks not read yet");
    expect(checksText({ ...W, checks: "failed", checks_passed: 0, checks_failing: 0, checks_total: 0 })).toBe("Checks failing");
  });

  test("the row: glyph and word, #n, title, checks, comments; Open on GitHub", () => {
    renderPage(<PrRow number={7} url={W.url} title="Invoice export" watch={W} />);
    const row = screen.getByTestId("pr-row");
    expect(row).toHaveAttribute("data-state", "open");
    for (const part of ["Open", "#7", "Invoice export", "3 of 3 passed", "2 open comments"]) {
      expect(within(row).getByText(part)).toBeInTheDocument();
    }
    expect(within(row).getByRole("link", { name: "Open octo/app#7 on GitHub" })).toHaveAttribute("href", W.url);
  });

  test("a URL that is not https is never a link", () => {
    renderPage(<PrRow number={7} url="javascript:alert(1)" title="x" />);
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByText("#7")).toBeInTheDocument();
  });

  test("Stop waits out its Undo window and Undo sends nothing; a paused watch offers Re-watch", async () => {
    const calls = mockApi({
      "POST /api/pr-watches/pw_1/stop": () => json({ ...W, state: "stopped" }),
      "POST /api/pr-watches/pw_1/rewatch": () => json(W),
    });
    const toasted = vi.spyOn(toast, "success").mockReturnValue("t");
    const { unmount } = renderPage(<PrRow number={7} url={W.url} watch={W} />);
    expect(screen.queryByRole("button", { name: /Re-watch/ })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Stop watching octo/app#7" }));
    (toasted.mock.calls[0]?.[1] as unknown as { action: { onClick: () => void } }).action.onClick();
    await new Promise((r) => setTimeout(r, 50));
    expect(calls.some((c) => c.path.endsWith("/stop") || c.path.endsWith("/rewatch"))).toBe(false);
    expect(screen.getByRole("button", { name: "Stop watching octo/app#7" })).toBeEnabled(); // usable again
    unmount();
    renderPage(<PrRow number={7} url={W.url} watch={{ ...W, state: "parked" }} />);
    expect(screen.getByRole("button", { name: "Re-watch octo/app#7" })).toBeInTheDocument();
    expect(screen.getByText("Watching paused")).toBeInTheDocument();
  });

  test("a stopped watch offers neither Stop nor Re-watch", () => {
    renderPage(<PrRow number={7} url={W.url} watch={{ ...W, state: "stopped", stop_reason: "merged" }} />);
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getByText("Merged")).toBeInTheDocument();
  });
});

describe("PageHeader", () => {
  test("back link, one h1, the pill, the sentence and the action", () => {
    renderPage(
      <PageHeader
        back={{ to: "/agents", label: "Tasks" }}
        title="Invoice export"
        pill={pillOf("needs_you")}
        meta="app"
        sentence="Waiting for you to approve the plan."
        action={<button type="button">Review plan</button>}
      />,
    );
    expect(screen.getByRole("link", { name: /Tasks/ })).toHaveAttribute("href", "/agents");
    expect(screen.getAllByRole("heading", { level: 1 })).toHaveLength(1);
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Invoice export");
    expect(screen.getByTestId("task-status")).toHaveTextContent("Needs you");
    expect(screen.getByText("Waiting for you to approve the plan.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Review plan" })).toBeInTheDocument();
  });

  test("next action: a dashboard path is a link; open_pr only for https; none is nothing", () => {
    const { rerender, container } = render(<NextActionButton action={{ kind: "none", label: "", href: "/tasks/t_1" }} />);
    expect(container).toBeEmptyDOMElement();
    rerender(<NextActionButton action={{ kind: "open_pr", label: "Open on GitHub", href: "javascript:alert(1)" }} />);
    expect(container).toBeEmptyDOMElement();
    rerender(<NextActionButton action={{ kind: "open_pr", label: "Open on GitHub", href: "https://github.com/o/a/pull/1" }} />);
    expect(screen.getByRole("link", { name: "Open on GitHub" })).toHaveAttribute("href", "https://github.com/o/a/pull/1");
  });

  test("an app path renders through the router", () => {
    renderPage(<NextActionButton action={{ kind: "open_run", label: "Open run", href: "/runs/r_1" }} />);
    expect(screen.getByRole("link", { name: "Open run" })).toHaveAttribute("href", "/runs/r_1");
  });
});

describe("StageCard", () => {
  test("open shows the body; folded is one line and opens on tap", () => {
    render(
      <>
        <StageCard stage="build" state="current" summary="round 2 of 3" open>
          <p>builder body</p>
        </StageCard>
        <StageCard stage="review" state="waiting" summary="not started">
          <p>review body</p>
        </StageCard>
      </>,
    );
    expect(screen.getByText("builder body")).toBeVisible();
    expect(screen.queryByText("review body")).toBeNull();
    const toggle = screen.getByRole("button", { name: /Review/ });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveTextContent("not started");
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("review body")).toBeVisible();
    expect(screen.getByTestId("stage-build")).toHaveAttribute("data-state", "current");
  });
});

describe("DetailsPanel", () => {
  test("desktop: a labelled column, always shown", () => {
    render(
      <DetailsPanel desktop open={false} onOpenChange={() => {}}>
        <p>repo app</p>
      </DetailsPanel>,
    );
    expect(screen.getByRole("region", { name: "Details" })).toHaveTextContent("repo app");
  });

  test("phone: a sheet, shown only while open", () => {
    const { rerender } = render(
      <DetailsPanel desktop={false} open={false} onOpenChange={() => {}}>
        <p>repo app</p>
      </DetailsPanel>,
    );
    expect(screen.queryByText("repo app")).toBeNull();
    rerender(
      <DetailsPanel desktop={false} open onOpenChange={() => {}}>
        <p>repo app</p>
      </DetailsPanel>,
    );
    expect(within(screen.getByRole("dialog", { name: "Details" })).getByText("repo app")).toBeInTheDocument();
  });
});

test("StickyActionBar is a named group", () => {
  render(
    <StickyActionBar label="Plan decision">
      <button type="button">Approve plan</button>
    </StickyActionBar>,
  );
  expect(within(screen.getByRole("group", { name: "Plan decision" })).getByRole("button")).toHaveTextContent("Approve plan");
});

describe("Stop watching is deferred (P2e Task 10 fix round 2, R11)", () => {
  afterEach(() => vi.useRealTimers());

  test("Stop then the 5 s timeout sends exactly one stop", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const calls = mockApi({ "POST /api/pr-watches/pw_1/stop": () => json({ ...W, state: "stopped" }) });
    vi.spyOn(toast, "success").mockReturnValue("t");
    renderPage(<PrRow number={7} url={W.url} watch={W} />);
    fireEvent.click(screen.getByRole("button", { name: "Stop watching octo/app#7" }));
    fireEvent.click(screen.getByRole("button", { name: "Stop watching octo/app#7" })); // disabled: no second one
    expect(calls.filter((c) => c.path.endsWith("/stop"))).toHaveLength(0);
    await vi.advanceTimersByTimeAsync(4900);
    expect(calls.filter((c) => c.path.endsWith("/stop"))).toHaveLength(0);
    await vi.advanceTimersByTimeAsync(200);
    expect(calls.filter((c) => c.path.endsWith("/stop"))).toHaveLength(1);
  });

  test("leaving the screen inside the window sends the stop at once", async () => {
    const calls = mockApi({ "POST /api/pr-watches/pw_1/stop": () => json({ ...W, state: "stopped" }) });
    vi.spyOn(toast, "success").mockReturnValue("t");
    const { unmount } = renderPage(<PrRow number={7} url={W.url} watch={W} />);
    await userEvent.click(screen.getByRole("button", { name: "Stop watching octo/app#7" }));
    expect(calls.filter((c) => c.path.endsWith("/stop"))).toHaveLength(0);
    unmount();
    await waitFor(() => expect(calls.filter((c) => c.path.endsWith("/stop"))).toHaveLength(1));
  });

  // P2e final fix: an unmount flushed every pending Undo app-wide.
  test("two stops inside 5 s: the first row unmounting sends its own stop only; the second stays undoable", async () => {
    const W2 = { ...W, id: "pw_2", number: 9 };
    const calls = mockApi({
      "POST /api/pr-watches/pw_1/stop": () => json({ ...W, state: "stopped" }),
      "POST /api/pr-watches/pw_2/stop": () => json({ ...W2, state: "stopped" }),
    });
    const undos: Array<() => void> = [];
    vi.spyOn(toast, "success").mockImplementation((_label, opts) => {
      const action = (opts as { action?: { onClick: () => void } } | undefined)?.action;
      if (action) undos.push(action.onClick);
      return "t";
    });
    vi.spyOn(toast, "dismiss").mockImplementation(() => "t");
    const first = renderPage(<PrRow number={7} url={W.url} watch={W} />);
    renderPage(<PrRow number={9} url={W2.url} watch={W2} />);
    await userEvent.click(screen.getByRole("button", { name: "Stop watching octo/app#7" }));
    await userEvent.click(screen.getByRole("button", { name: "Stop watching octo/app#9" }));
    expect(undos).toHaveLength(2);
    first.unmount();
    await waitFor(() => expect(calls.filter((c) => c.path.endsWith("/pw_1/stop"))).toHaveLength(1));
    expect(calls.filter((c) => c.path.endsWith("/pw_2/stop"))).toHaveLength(0);
    // the second is still waiting: Undo cancels it and nothing is ever sent
    undos[1]!();
    await new Promise((r) => setTimeout(r, 50));
    expect(calls.filter((c) => c.path.endsWith("/pw_2/stop"))).toHaveLength(0);
    expect(screen.getByRole("button", { name: "Stop watching octo/app#9" })).toBeEnabled();
  });
});
