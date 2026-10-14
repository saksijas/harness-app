// P2e Task 3: the pipeline stepper, over the backend's own worlds
// (tests/e2e/artifacts/p2e_stage.e2e.json).
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { Stage } from "../api/types";
import { StageStepper } from "./StageStepper";

const worlds = JSON.parse(
  // jsdom's import.meta.url is not a file URL: read from the package root
  readFileSync(resolve(process.cwd(), "../tests/e2e/artifacts/p2e_stage.e2e.json"), "utf8"),
) as { worlds: Record<string, { stage: Stage }[]> };
const stage = (w: string): Stage => worlds.worlds[w]![0]!.stage;

const items = () => within(screen.getByRole("list", { name: "Stages" })).getAllByRole("listitem");

describe("StageStepper", () => {
  it("a delivery: five stages in order, the current one marked, outcomes in words", () => {
    render(<StageStepper stage={stage("build_round_2")} />);
    const li = items();
    expect(li.map((x) => x.dataset.stage)).toEqual(["plan", "build", "check", "review", "pr"]);
    expect(li.map((x) => x.dataset.state)).toEqual(["done", "current", "done", "failed", "waiting"]);
    expect(li[1]!.getAttribute("aria-current")).toBe("step");
    expect(li[1]!.textContent).toContain("Build");
    expect(li[1]!.textContent).toContain("round 2 of 3");
    expect(li[3]!.textContent).toContain("Review");
    expect(li[3]!.textContent).toContain("needs changes");
  });

  it("compact: dots only, each stage still named for screen readers", () => {
    const { container } = render(<StageStepper stage={stage("checks_failed")} compact />);
    expect(container.querySelector(".stepper.compact")).not.toBeNull();
    expect(container.querySelectorAll(".stepper-label:not(.sr-only)")).toHaveLength(0);
    expect(items()[2]!.textContent).toBe("Check: failed");
  });

  it("a manual task shows only its one stage", () => {
    render(<StageStepper stage={stage("manual_running")} />);
    expect(items().map((x) => x.dataset.stage)).toEqual(["build"]);
  });

  it("a stack review has its own stages", () => {
    render(<StageStepper stage={stage("stack_reviewing")} />);
    expect(items().map((x) => x.textContent)).toEqual([
      "PR #11: in progress", "PR #12: not started", "Whole stack: not started",
    ]);
    expect(items()[0]!.getAttribute("aria-current")).toBe("step");
  });

  it("a cancelled delivery shows every stage skipped", () => {
    render(<StageStepper stage={stage("cancelled")} />);
    expect(items().every((x) => x.dataset.state === "skipped")).toBe(true);
    expect(items().some((x) => x.getAttribute("aria-current"))).toBe(false);
  });
});
