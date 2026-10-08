import { render, screen } from "@testing-library/react";
import { expect, test } from "vitest";
import { StatusRing } from "./StatusRing";

test("without a visible label, the label is the aria-label", () => {
  render(<StatusRing status="needs_you" showLabel={false} />);
  expect(screen.getByLabelText("Needs you")).toBeTruthy();
});

test("a working ring keeps its icon", () => {
  const { container } = render(<StatusRing status="working" />);
  expect(container.querySelector(".status-ring svg")).not.toBeNull();
});
