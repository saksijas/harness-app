// 083 T6: the transcript of Task and Run detail. Ways it can fail, written first:
// 1. a tool call is a prose line, or misses its tool, target, duration or status;
// 2. a path tool shows the full path (COPY rule 5) instead of the file name;
// 3. a row does not open on tap, or opens without the whole target;
// 4. consecutive edits or commands fold into one group (only reads may);
// 5. a running or failed call shows its state by colour alone (no word);
// 6. the newest line scrolls the reader away while they read older lines, or
//    nothing tells them new lines arrived (no "Jump to latest");
// 7. the live line is missing, does not count up while the call runs, or
//    claims "running" for a finished call.
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ApiEvent } from "../api/types";
import { LiveLine } from "./LiveLine";
import { toolSpans } from "../lib/toolCalls";
import { Timeline } from "./Timeline";
import { pipelineSteps } from "../lib/pipeline";
import { Stepper } from "./ui";

let id = 0;
const T0 = Date.parse("2026-11-12T10:00:00Z");
const at = (s: number) => new Date(T0 + s * 1000).toISOString();
function call(tool: string, summary: string, group: string, text: string, s: number, toolId?: string): ApiEvent {
  return {
    id: ++id, at: at(s), subject_type: "run", subject_id: "r_1", kind: "run.tool",
    data: { tool, summary, ...(toolId ? { tool_id: toolId } : {}) },
    step: { kind: "tool", icon: group, text, group, resets_at: null },
  };
}
function result(toolId: string, s: number, isError = false): ApiEvent {
  return {
    id: ++id, at: at(s), subject_type: "run", subject_id: "r_1", kind: "run.runtime.tool_result",
    data: { tool_id: toolId, is_error: isError }, step: { kind: "hidden", icon: "dot", text: "", group: null, resets_at: null },
  };
}
function say(text: string, s: number): ApiEvent {
  return {
    id: ++id, at: at(s), subject_type: "run", subject_id: "r_1", kind: "run.message",
    data: { text }, step: { kind: "narration", icon: "say", text, group: null, resets_at: null },
  };
}

afterEach(() => {
  localStorage.clear();
  vi.useRealTimers();
});

describe("a tool call is one mono row", () => {
  it("shows what it did, its target, its duration and its status word", () => {
    render(<Timeline events={[call("Bash", "cargo test", "run", "Ran the tests", 0, "a"), result("a", 41)]} live={false} />);
    const row = screen.getByText("Ran the tests").closest("li")!;
    expect(row).toHaveClass("tl-call");
    const head = within(row).getByRole("button");
    expect(head).toHaveAttribute("aria-expanded", "false");
    expect(head).toHaveTextContent("cargo test");
    expect(head).toHaveTextContent("41s");
    expect(within(head).getByText("done")).toBeInTheDocument();
  });
  it("a path tool shows the file name, never the full path", () => {
    render(<Timeline events={[call("Edit", "/Users/me/app/src/lock.py", "edit", "Edited lock.py", 0)]} live={false} />);
    const head = screen.getByText("Edited lock.py").closest("button")!;
    expect(head.textContent).not.toContain("/Users/me");
    expect(head.textContent!.match(/lock\.py/g)).toHaveLength(1); // not said twice
    fireEvent.click(head);
    expect(head.closest("li")!.querySelector(".tl-call-full")).toHaveTextContent(/^Edit lock\.py$/);
  });
  it("opens on tap with the whole target, and closes again", () => {
    const long = "uv run pytest tests/e2e/test_compose_world.py -k 'long and slow' -x";
    render(<Timeline events={[call("Bash", long, "run", "Ran the tests", 0, "a"), result("a", 3)]} live={false} />);
    const head = screen.getByText("Ran the tests").closest("button")!;
    fireEvent.click(head);
    expect(head).toHaveAttribute("aria-expanded", "true");
    const body = head.closest("li")!.querySelector(".tl-call-body")!;
    expect(within(body as HTMLElement).getByText(long).tagName).toBe("CODE");
    expect(body).toHaveTextContent("took 3s");
    fireEvent.click(head);
    expect(head.closest("li")!.querySelector(".tl-call-body")).toBeNull();
  });
  it("only consecutive reads fold into one row; edits and commands stay rows", () => {
    render(
      <Timeline
        events={[
          call("Read", "/a/x.py", "read", "Read x.py", 0), call("Read", "/a/y.py", "read", "Read y.py", 1),
          call("Edit", "/a/x.py", "edit", "Edited x.py", 2), call("Bash", "ruff check", "run", "Ran the linter", 3),
        ]}
        live={false}
      />,
    );
    expect(screen.getByRole("button", { name: /Read 2 files/ })).toBeInTheDocument();
    expect(screen.queryByText("Read x.py")).toBeNull();
    expect(screen.getByText("Edited x.py").closest("li")).toHaveClass("tl-call");
    expect(screen.getByText("Ran the linter").closest("li")).toHaveClass("tl-call");
  });
  it("a running call and a failed call say so in words", () => {
    const { unmount } = render(<Timeline events={[call("Bash", "cargo test", "run", "Ran the tests", 0, "a")]} live />);
    expect(within(screen.getByText("Ran the tests").closest("li")!).getByText("running")).toBeInTheDocument();
    unmount();
    render(<Timeline events={[call("Bash", "cargo test", "run", "Ran the tests", 0, "a"), result("a", 2, true)]} live={false} />);
    const row = screen.getByText("Ran the tests").closest("li")!;
    expect(row).toHaveClass("tone-danger");
    expect(within(row).getByText("failed")).toBeInTheDocument();
  });
});

describe("following new lines", () => {
  let observed: ((entries: { isIntersecting: boolean }[]) => void) | null = null;
  beforeEach(() => {
    observed = null;
    vi.stubGlobal(
      "IntersectionObserver",
      class {
        constructor(cb: (entries: { isIntersecting: boolean }[]) => void) {
          observed = cb;
        }
        observe() {}
        disconnect() {}
      },
    );
    Element.prototype.scrollIntoView = vi.fn();
  });
  afterEach(() => vi.unstubAllGlobals());

  it("at the bottom: a new line scrolls into view and no pill shows", () => {
    const first = [say("one", 0)];
    const { rerender } = render(<Timeline events={first} live />);
    act(() => observed!([{ isIntersecting: true }]));
    rerender(<Timeline events={[...first, say("two", 1)]} live />);
    expect(Element.prototype.scrollIntoView).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: /Jump to latest/ })).toBeNull();
  });
  it("scrolled away: nothing moves, a Jump to latest pill shows and takes the reader there", () => {
    const first = [say("one", 0)];
    const { rerender } = render(<Timeline events={first} live />);
    act(() => observed!([{ isIntersecting: false }]));
    rerender(<Timeline events={[...first, say("two", 1)]} live />);
    expect(Element.prototype.scrollIntoView).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: /Jump to latest/ }));
    expect(Element.prototype.scrollIntoView).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: /Jump to latest/ })).toBeNull();
  });
  it("the first page never scrolls the reader", () => {
    render(<Timeline events={[say("one", 0), say("two", 1)]} live />);
    expect(Element.prototype.scrollIntoView).not.toHaveBeenCalled();
  });
});

describe("the live line", () => {
  it('reads "running `cargo test` · 41s" and counts up while the call runs', () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval", "Date"] });
    vi.setSystemTime(T0 + 41_000);
    const { container } = render(<LiveLine events={[say("Testing", 0), call("Bash", "cargo test", "run", "Ran the tests", 0, "a")]} live />);
    const line = container.querySelector(".live-line")!;
    expect(line.textContent).toBe("running cargo test · 41s");
    expect(line.querySelector("code")).toHaveTextContent("cargo test");
    act(() => vi.advanceTimersByTime(2000));
    expect(line.textContent).toBe("running cargo test · 43s");
  });
  it("a finished call reads last ran, with the time it took", () => {
    const { container } = render(<LiveLine events={[call("Bash", "cargo test", "run", "Ran the tests", 0, "a"), result("a", 3)]} live />);
    expect(container.querySelector(".live-line")!.textContent).toBe("last ran cargo test · 3s");
  });
  it("a failed call says failed", () => {
    const { container } = render(<LiveLine events={[call("Bash", "cargo test", "run", "Ran the tests", 0, "a"), result("a", 3, true)]} live={false} />);
    expect(container.querySelector(".live-line")!.textContent).toBe("failed cargo test · 3s");
  });
  it("no tool call yet, no line", () => {
    const { container } = render(<LiveLine events={[say("Reading", 0)]} live />);
    expect(container.querySelector(".live-line")).toBeNull();
  });
});

describe("the stepper's steps for a manual task and a stack review", () => {
  const steps = (stage: Parameters<typeof pipelineSteps>[0]) => pipelineSteps(stage).map((s) => `${s.label}:${s.state}`);
  it("a manual task is its one stage; a question blocks it", () => {
    expect(steps({ kind: "manual", current: null, states: { build: "current" }, reason: "running" })).toEqual(["Build:current"]);
    expect(steps({ kind: "manual", current: null, states: { plan: "current" }, reason: "question" })).toEqual(["Plan:blocked"]);
  });
  it("a stack review is one step per PR, then the whole stack", () => {
    expect(
      steps({ kind: "stack", current: "pr:11", states: { "pr:11": "done", "pr:12": "current", stack: "waiting" }, reason: "reviewing" }),
    ).toEqual(["PR #11:done", "PR #12:current", "Whole stack:todo"]);
  });
});

// 083 T6 fix round 1. Ways it can fail, written first:
// 8. an unrelated event after a call with a tool_id "ends" it (a wrong duration, or
//    "done" while the tool still runs);
// 9. the span pass rescans the list per call (slow on a 500-event feed);
// 10. a row's status comes from being the newest row, not from its own result:
//     an older call still running reads "done", a finished newest call reads "running";
// 11. a failed stage behind the current one reads blocked during a correction round;
// 12. a cancelled task's stages all read "not started".

describe("fix round 1: a call's own span and status", () => {
  it("a call with a tool_id is closed only by its result, never by the next event", () => {
    const c = call("Bash", "cargo test", "run", "Ran the tests", 0, "a");
    const spans = toolSpans([c, say("still waiting", 5)]);
    expect(spans.get(c.id)).toEqual({ ms: null, open: true });
    const r = result("a", 41);
    expect(toolSpans([c, say("still waiting", 5), r]).get(c.id)).toEqual({ ms: 41_000, open: false });
  });
  it("a call without a tool_id runs to the next event", () => {
    const c = call("Bash", "ls", "search", "Listed files", 0);
    expect(toolSpans([c, say("next", 3)]).get(c.id)).toEqual({ ms: 3000, open: false });
    expect(toolSpans([c]).get(c.id)).toEqual({ ms: null, open: true });
  });
  it("is linear: 20 000 events take well under a second", () => {
    const many: ApiEvent[] = [];
    for (let i = 0; i < 10_000; i++) many.push(call("Bash", `step ${i}`, "run", "Ran a command", i, `x${i}`), result(`x${i}`, i + 1));
    const t = performance.now();
    const spans = toolSpans(many);
    expect(performance.now() - t).toBeLessThan(1000);
    expect(spans.size).toBe(10_000);
  });
  it("status is the row's own: an older call still open runs; a finished newest call is done", () => {
    const older = call("Bash", "cargo build", "run", "Built it", 0, "a");
    const newest = call("Edit", "/r/x.py", "edit", "Edited x.py", 1, "b");
    const { unmount } = render(<Timeline events={[older, newest, result("b", 2)]} live />);
    expect(within(screen.getByText("Built it").closest("li")!).getByText("running")).toBeInTheDocument();
    expect(within(screen.getByText("Edited x.py").closest("li")!).getByText("done")).toBeInTheDocument();
    unmount();
    // the run stopped with the call still open: it never got a result
    render(<Timeline events={[older]} live={false} />);
    expect(within(screen.getByText("Built it").closest("li")!).getByText("no result")).toBeInTheDocument();
  });
});

describe("fix round 1: the stepper in correction rounds and after a stop", () => {
  const steps = (stage: Parameters<typeof pipelineSteps>[0]) => pipelineSteps(stage).map((s) => `${s.key}:${s.state}`).join(" ");
  it("a failed stage behind the current one reads todo; only the current one blocks", () => {
    expect(
      steps({ kind: "delivery", current: "build", reason: "fixing_checks", states: { plan: "done", build: "current", check: "failed", review: "waiting", pr: "waiting" } }),
    ).toBe("plan:done approve:done build:current check:todo review:todo pr:todo");
    expect(
      steps({ kind: "delivery", current: "pr", reason: "checks_failing", states: { plan: "done", build: "done", check: "done", review: "done", pr: "failed" } }),
    ).toBe("plan:done approve:done build:done check:done review:done pr:blocked");
  });
  it("a cancelled or handed-over task reads stopped where it halted, todo after", () => {
    expect(
      steps({ kind: "delivery", current: "check", reason: "cancelled", states: { plan: "done", build: "done", check: "skipped", review: "skipped", pr: "skipped" } }),
    ).toBe("plan:done approve:done build:done check:stopped review:todo pr:todo");
    expect(
      steps({ kind: "delivery", current: "build", reason: "manual", states: { plan: "done", build: "skipped", check: "skipped", review: "skipped", pr: "skipped" } }),
    ).toBe("plan:done approve:done build:stopped check:todo review:todo pr:todo");
    expect(steps({ kind: "manual", current: null, reason: "cancelled", states: { build: "skipped" } })).toBe("build:stopped");
  });
  it("the stopped step says so in words", () => {
    render(<Stepper steps={pipelineSteps({ kind: "manual", current: null, reason: "cancelled", states: { build: "skipped" } })} />);
    expect(screen.getByRole("listitem")).toHaveTextContent("Build: stopped");
  });
});
