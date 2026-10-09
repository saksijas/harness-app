// repolish Task 20
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { WorkingIndicator, workingState } from "./WorkingIndicator";

describe("workingState (repolish Task 20)", () => {
  it("typing until the first tool event", () =>
    expect(workingState(0, 200, 0, null).phase).toBe("typing"));
  it("working with steps", () =>
    expect(workingState(0, 5_000, 3, null)).toMatchObject({ phase: "working", steps: 3 }));
  it("done with seconds from the send", () =>
    expect(workingState(1_000, 99_000, 3, 43_000)).toMatchObject({ phase: "done", seconds: 42 }));
  it("silent after 60 s with nothing", () =>
    expect(workingState(0, 60_001, 0, null).phase).toBe("silent"));
  it("not silent at 60 s exactly, nor once a step arrived", () => {
    expect(workingState(0, 60_000, 0, null).phase).toBe("typing");
    expect(workingState(0, 600_000, 1, null, 599_000).phase).toBe("working");
  });
  it("a turn with steps but no event for 60 s drops to silent", () => {
    expect(workingState(0, 70_000, 2, null, 5_000).phase).toBe("silent");
    expect(workingState(0, 65_000, 2, null, 5_000).phase).toBe("working");
    expect(workingState(0, 65_001, 2, null, 5_000).phase).toBe("silent");
  });
});

describe("WorkingIndicator safety exit (fake timers)", () => {
  afterEach(() => vi.useRealTimers());
  it("stuck 'Working…' becomes 'No reply yet' after 60 s without an event", () => {
    vi.useFakeTimers();
    vi.setSystemTime(1_000_000);
    render(<WorkingIndicator sentAt={1_000_000} toolLines={["a"]} replyAt={null} lastEventAt={1_000_000} />);
    expect(screen.getByRole("button", { name: /Working… 1 step/ })).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(59_000));
    expect(screen.getByRole("button", { name: /Working… 1 step/ })).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(2_000));
    expect(screen.getByText("No reply yet")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });
});

describe("WorkingIndicator", () => {
  const now = Date.now();
  it("shows the typing bubble at once, with no timer", () => {
    render(<WorkingIndicator sentAt={now} toolLines={[]} replyAt={null} />);
    expect(screen.getByLabelText("The orchestrator is typing")).toBeInTheDocument();
  });
  it("working: steps expand to plain lines", async () => {
    render(<WorkingIndicator sentAt={now} toolLines={["Read a file", "Ran a command"]} replyAt={null} />);
    const head = screen.getByRole("button", { name: /Working… 2 steps/ });
    expect(head).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("Read a file")).toBeNull();
    await userEvent.click(head);
    expect(screen.getByText("Read a file")).toBeInTheDocument();
    expect(screen.getByText("Ran a command")).toBeInTheDocument();
  });
  it("done: Worked for Ns, collapsed", () => {
    render(<WorkingIndicator sentAt={now - 50_000} toolLines={["a", "b"]} replyAt={now - 8_000} />);
    const head = screen.getByRole("button", { name: /Worked for 42s/ });
    expect(head).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("a")).toBeNull();
  });
  it("silent: No reply yet, nothing animating", () => {
    const { container } = render(
      <WorkingIndicator sentAt={now - 61_000} toolLines={[]} replyAt={null} />,
    );
    expect(screen.getByText("No reply yet")).toBeInTheDocument();
    // nothing animates and nothing expands: text, phase and aria state only
    expect(container.querySelector("[data-phase]")).toHaveAttribute("data-phase", "silent");
    expect(screen.queryByRole("img")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
    expect(container.querySelector(".working-dots")).toBeNull();
    expect(container.querySelector(".working-steps.working")).toBeNull();
  });
});
// end repolish Task 20
