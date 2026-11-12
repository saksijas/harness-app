/*
 * 083 T3: the shared components.
 *
 * Ways it can fail, written before the code:
 * 1. a Tile with `to` is not a link, or one without `to` or `onClick` is focusable;
 * 2. a toned StatCard shows colour with no icon or no word;
 * 3. a Badge of any tone (neutral included) has no icon;
 * 4. a loading Button loses its label or still fires its click;
 * 5. a Row with an action nests a button in a link, or loses its chevron when it is a link;
 * 6. the Stepper shows a state only by colour (no mark or no spoken word), or two steps are "current";
 * 7. StaleBanner is not announced (no role=status).
 * The layout cases (Board columns, the focus ring) need a real browser: e2e/gallery.spec.ts.
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { describe, expect, it, vi } from "vitest";
import { Badge, Board, Button, Row, StaleBanner, StatCard, Stepper, Tile, TONE_ICON, type Tone } from ".";

const wrap = (ui: React.ReactElement) => render(<MemoryRouter>{ui}</MemoryRouter>);
const TONES = Object.keys(TONE_ICON) as Tone[];

describe("Tile", () => {
  it("with `to` renders a link", () => {
    wrap(<Tile to="/tasks">Go</Tile>);
    expect(screen.getByRole("link", { name: "Go" })).toHaveAttribute("href", "/tasks");
  });
  it("with `onClick` renders a button that fires", async () => {
    const onClick = vi.fn();
    wrap(<Tile onClick={onClick}>Press</Tile>);
    await userEvent.click(screen.getByRole("button", { name: "Press" }));
    expect(onClick).toHaveBeenCalledOnce();
  });
  it("with neither renders a div that is not focusable", () => {
    const { container } = wrap(<Tile>Plain</Tile>);
    const el = container.firstElementChild as HTMLElement;
    expect(el.tagName).toBe("DIV");
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
    expect(el).not.toHaveAttribute("tabindex");
  });
  it("interactive tiles are reachable by keyboard (so the focus ring can show)", async () => {
    wrap(<><Tile to="/a">A</Tile><Tile onClick={() => {}}>B</Tile></>);
    await userEvent.tab();
    expect(screen.getByRole("link", { name: "A" })).toHaveFocus();
    await userEvent.tab();
    expect(screen.getByRole("button", { name: "B" })).toHaveFocus();
  });
});

describe("StatCard", () => {
  it("a toned card has an icon and its label word", () => {
    for (const tone of TONES.filter((t) => t !== "neutral")) {
      const { container, unmount } = wrap(<StatCard label={`Label ${tone}`} value={3} tone={tone} />);
      expect(container.querySelector(".ui-stat-icon svg")).not.toBeNull();
      expect(screen.getByText(`Label ${tone}`)).toBeVisible();
      unmount();
    }
  });
  it("an explicit icon replaces the tone's", () => {
    const { container } = wrap(<StatCard label="L" value={1} tone="danger" icon="x" />);
    const withX = container.querySelector(".ui-stat-icon")?.innerHTML;
    const { container: other } = wrap(<StatCard label="L" value={1} tone="danger" />);
    expect(withX).not.toBe(other.querySelector(".ui-stat-icon")?.innerHTML);
  });
  it("shows value and hint, and is a link with `to`", () => {
    wrap(<StatCard label="Spent" value="$4" hint="of $20" to="/agents/spend" />);
    expect(screen.getByRole("link", { name: /Spent/ })).toHaveAttribute("href", "/agents/spend");
    expect(screen.getByText("$4")).toHaveClass("num");
    expect(screen.getByText("of $20")).toBeInTheDocument();
  });
});

describe("Board", () => {
  it("records the phone column count", () => {
    const { container, rerender } = render(<Board>x</Board>);
    expect(container.firstElementChild).toHaveAttribute("data-min", "1");
    rerender(<Board min={4}>x</Board>);
    expect(container.firstElementChild).toHaveAttribute("data-min", "4");
  });
});

describe("Badge", () => {
  it("never renders a tone without an icon", () => {
    for (const tone of TONES) {
      const { container, unmount } = render(<Badge tone={tone}>word</Badge>);
      expect(container.querySelector("svg"), tone).not.toBeNull();
      expect(screen.getByText("word")).toBeInTheDocument();
      unmount();
    }
  });
});

describe("Button", () => {
  it("sets the variant", () => {
    render(<Button variant="danger">Delete</Button>);
    expect(screen.getByRole("button", { name: "Delete" })).toHaveAttribute("data-variant", "danger");
  });
  it("loading keeps its label, shows a spinner and ignores clicks", async () => {
    const onClick = vi.fn();
    const { container } = render(<Button loading onClick={onClick}>Save</Button>);
    const b = screen.getByRole("button", { name: "Save" });
    expect(b).toHaveAttribute("aria-busy", "true");
    expect(container.querySelector(".ui-btn-spin svg")).not.toBeNull();
    await userEvent.click(b);
    expect(onClick).not.toHaveBeenCalled();
  });
  it("a loading button stays focusable (aria-disabled, not disabled)", () => {
    render(<Button loading>Save</Button>);
    expect(screen.getByRole("button", { name: "Save" })).not.toBeDisabled();
  });
  it("fires when idle, not when disabled", async () => {
    const onClick = vi.fn();
    const { rerender } = render(<Button onClick={onClick}>Go</Button>);
    await userEvent.click(screen.getByRole("button", { name: "Go" }));
    rerender(<Button onClick={onClick} disabled>Go</Button>);
    await userEvent.click(screen.getByRole("button", { name: "Go" }));
    expect(onClick).toHaveBeenCalledOnce();
  });
});

describe("Row", () => {
  it("a row with `to` has one link (the title) and a chevron", () => {
    const { container } = wrap(<Row status={<Badge tone="success">Done</Badge>} title="Fix login" meta="app" to="/tasks/1" />);
    expect(screen.getAllByRole("link")).toHaveLength(1);
    expect(screen.getByRole("link", { name: "Fix login" })).toHaveAttribute("href", "/tasks/1");
    expect(container.querySelector(".ui-row-chevron")).not.toBeNull();
    expect(screen.getByText("app")).toBeInTheDocument();
  });
  it("an action replaces the chevron and nothing nests a button in a link", async () => {
    const act = vi.fn();
    const { container } = wrap(<Row title="T" to="/x" action={<Button onClick={act}>Open</Button>} />);
    expect(container.querySelector(".ui-row-chevron")).toBeNull();
    expect(container.querySelector("a button")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Open" }));
    expect(act).toHaveBeenCalledOnce();
  });
  it("a plain row is not interactive", () => {
    const { container } = wrap(<Row title="Just text" />);
    expect(container.querySelector("a, button")).toBeNull();
    expect(container.querySelector(".ui-row-chevron")).toBeNull();
  });
});

describe("Stepper", () => {
  const steps = [
    { key: "a", label: "Plan", state: "done" as const },
    { key: "b", label: "Build", state: "current" as const },
    { key: "c", label: "Check", state: "blocked" as const },
    { key: "d", label: "PR", state: "todo" as const },
  ];
  it("speaks every state and marks only the current step", () => {
    const { container } = render(<Stepper steps={steps} />);
    const items = screen.getAllByRole("listitem");
    expect(items.map((i) => i.textContent)).toEqual(["Plan: done", "Build: in progress", "Check: blocked", "PR: not started"]);
    expect(container.querySelectorAll('[aria-current="step"]')).toHaveLength(1);
  });
  it("done and blocked carry an icon; current is the dot", () => {
    const { container } = render(<Stepper steps={steps} />);
    const mark = (n: number) => container.querySelectorAll(".ui-step")[n]!.querySelector(".ui-step-mark")!;
    expect(mark(0).querySelector("svg")).not.toBeNull();
    expect(mark(2).querySelector("svg")).not.toBeNull();
    expect(mark(1).querySelector("svg")).toBeNull();
    expect(container.querySelectorAll(".ui-step")[1]).toHaveAttribute("data-state", "current");
  });
});

describe("StaleBanner", () => {
  it("says stale · reconnecting, announced politely", () => {
    render(<StaleBanner />);
    expect(screen.getByRole("status")).toHaveTextContent("stale · reconnecting");
  });
});
