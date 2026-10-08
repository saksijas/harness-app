// repolish Task 20
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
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
    expect(workingState(0, 600_000, 1, null).phase).toBe("working");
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
    expect(container.querySelector(".working-dots, .animating")).toBeNull();
  });
});
// end repolish Task 20
