// P2e Task 3: the one pill (ring + icon + word) every status uses.
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { pillOf } from "../lib/status";
import { StatusPill } from "./StatusPill";

describe("StatusPill", () => {
  it("shows the word next to its ring and icon", () => {
    const { container } = render(<StatusPill status={pillOf("needs_you")} />);
    expect(screen.getByText("Needs you")).toBeTruthy();
    const pill = container.firstElementChild as HTMLElement;
    expect(pill.className).toContain("status-pill");
    expect(pill.className).toContain("status-attention");
    expect(pill.dataset.status).toBe("needs_you");
    expect(container.querySelector(".status-ring svg")).not.toBeNull();
  });

  it("without the word, the word is the accessible name", () => {
    const { container } = render(<StatusPill status={pillOf("failed")} showWord={false} />);
    expect(screen.getByRole("img", { name: "Failed" })).toBeTruthy();
    expect(container.querySelector(".status-pill")).toBeNull();
    expect(container.querySelector(".status-danger")).not.toBeNull();
  });

  it("working spins; a still status does not move", () => {
    const { container, rerender } = render(<StatusPill status={pillOf("working")} />);
    expect(container.querySelector(".status-spin")).not.toBeNull();
    rerender(<StatusPill status={pillOf("done")} size="md" />);
    expect(container.querySelector(".status-spin, .status-pulse")).toBeNull();
    expect(container.querySelector(".status-md")).not.toBeNull();
  });
});
