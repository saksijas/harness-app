/*
 * 086 T6: SpendBar. Ways it can fail, written before the code:
 * 1. a cap of 0, null or undefined draws a bar, or hides the used number;
 * 2. a NaN or negative used, or a NaN/negative cap, crashes or draws a wrong bar;
 * 3. over the cap the fill spills out of the track (width above 100 %);
 * 4. the near or over state shows by colour alone (no icon or no words);
 * 5. exactly 80 % is not near, or exactly 100 % is not over;
 * 6. the bar is not a meter with a spoken value;
 * 7. an incomplete cost is not said.
 * 8. (086 T9) an odd used value draws a calm "ok" bar, or the meter speaks a
 *    value outside [0, cap] or a non-number, or leaves out the note.
 */
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { SpendBar, spendState } from ".";

const usd = (n: number) => `$${n.toFixed(2)}`;
const fill = (c: HTMLElement) => c.querySelector<HTMLElement>(".ui-spend-fill");

describe("SpendBar", () => {
  it.each([0, null, undefined, -5, Number.NaN])("cap %s draws no bar and keeps the number", (cap) => {
    const { container } = render(<SpendBar label="Today" used={3} cap={cap} format={usd} />);
    expect(screen.queryByRole("meter")).toBeNull();
    expect(fill(container)).toBeNull();
    expect(screen.getByText("$3.00 · no cap")).toBeTruthy();
  });

  it("odd used values read as 0 and hide the bar (no misleading ok)", () => {
    for (const used of [Number.NaN, -1, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY]) {
      const { container, unmount } = render(<SpendBar label="x" used={used} cap={10} format={String} />);
      expect(screen.queryByRole("meter")).toBeNull();
      expect(fill(container)).toBeNull();
      expect(container.querySelector(".ui-spend")?.getAttribute("data-state")).toBe("unknown");
      expect(screen.getByText("0 of 10")).toBeTruthy();
      expect(screen.queryByText(/cap$/)).toBeNull();
      unmount();
    }
  });

  it("the meter's value stays inside [0, cap] and carries the note", () => {
    render(<SpendBar label="Tokens" used={25} cap={10} format={String} note="(extended by 2)" />);
    const m = screen.getByRole("meter", { name: "Tokens" });
    expect(m.getAttribute("aria-valuenow")).toBe("10");
    expect(m.getAttribute("aria-valuetext")).toBe("25 of 10, over cap (extended by 2)");
  });

  it("clamps the fill at the track but keeps the real numbers", () => {
    const { container } = render(<SpendBar label="Today" used={25} cap={10} format={usd} />);
    expect(fill(container)?.style.width).toBe("100%");
    expect(screen.getByText("$25.00 of $10.00")).toBeTruthy();
  });

  it("is neutral below 80 %, with no flag", () => {
    const { container } = render(<SpendBar label="Today" used={7.9} cap={10} format={usd} />);
    expect(container.querySelector(".ui-spend")?.getAttribute("data-state")).toBe("ok");
    expect(screen.queryByText("Near cap")).toBeNull();
    expect(screen.queryByText("Over cap")).toBeNull();
  });

  it("flags near at exactly 80 % and over at exactly 100 %, with icon and words", () => {
    const near = render(<SpendBar label="Today" used={8} cap={10} format={usd} />);
    expect(screen.getByText("Near cap")).toBeTruthy();
    expect(near.container.querySelector(".ui-spend-flag svg")).toBeTruthy();
    near.unmount();
    const over = render(<SpendBar label="Today" used={10} cap={10} format={usd} />);
    expect(screen.getByText("Over cap")).toBeTruthy();
    expect(over.container.querySelector(".ui-spend-flag svg")).toBeTruthy();
  });

  it("is a meter with a spoken value", () => {
    render(<SpendBar label="This week" used={9} cap={10} format={usd} />);
    const m = screen.getByRole("meter", { name: "This week" });
    expect(m.getAttribute("aria-valuenow")).toBe("9");
    expect(m.getAttribute("aria-valuemax")).toBe("10");
    expect(m.getAttribute("aria-valuetext")).toBe("$9.00 of $10.00, near cap");
  });

  it("says an incomplete cost, with Core's words when given", () => {
    const a = render(<SpendBar label="Cost" used={1} cap={10} format={usd} incomplete />);
    expect(screen.getByText("Some usage has no price")).toBeTruthy();
    a.unmount();
    render(<SpendBar label="Cost" used={1} cap={10} format={usd} incomplete="model unpriced" note="(extended by $2)" />);
    expect(screen.getByText("model unpriced")).toBeTruthy();
    expect(screen.getByText(/extended by \$2/)).toBeTruthy();
  });

  it("spendState thresholds", () => {
    expect(spendState(0, 10)).toBe("ok");
    expect(spendState(8, 10)).toBe("near");
    expect(spendState(10, 10)).toBe("over");
    expect(spendState(1, 0)).toBe("none");
    expect(spendState(Number.NaN, 10)).toBe("unknown");
    expect(spendState(-1, 10)).toBe("unknown");
  });
});
