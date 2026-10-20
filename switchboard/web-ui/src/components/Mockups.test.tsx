// mockups Task 6: the mockups on a question card (the browser E2E,
// e2e/mockups.spec.ts, is the main proof: sandboxing, the dialog, the plan).
//
// Failure modes written down first:
// 1. an HTML mockup is framed without an empty `sandbox` attribute;
// 2. a mockup with a problem is shown as an image (it has no bytes) instead
//    of its plain line;
// 3. a decision's option mockups land under the wrong option;
// 4. the compact chat row gives no hint that the card has mockups.
import { screen, within } from "@testing-library/react";
import { expect, test } from "vitest";
import type { Mockup } from "../api/types";
import { question } from "../test/fixtures";
import { mockApi, renderPage } from "../test/utils";
import { Mockups } from "./Mockups";
import { ChatQuestionCard, QuestionCard } from "./QuestionCard";

const m = (over: Partial<Mockup>): Mockup => ({
  id: "mk_1", name: "a.svg", kind: "svg", question: 0, option: null, problem: null, ...over,
});

test("SVG and PNG are images, HTML a sandboxed frame, a problem one line", () => {
  renderPage(
    <Mockups
      mockups={[
        m({ id: "mk_1", name: "a.svg" }),
        m({ id: "mk_2", name: "b.html", kind: "html" }),
        m({ id: "mk_3", name: "c.png", kind: "png" }),
        m({ id: "mk_4", name: "../x.svg", kind: null, problem: "not a plain file name" }),
      ]}
    />,
  );
  expect(screen.getByRole("img", { name: "Mockup: a.svg" })).toHaveAttribute("src", "/api/mockups/mk_1");
  expect(screen.getByRole("img", { name: "Mockup: c.png" })).toHaveAttribute("src", "/api/mockups/mk_3");
  const frame = screen.getByTitle("Mockup: b.html");
  expect(frame.tagName).toBe("IFRAME");
  expect(frame).toHaveAttribute("sandbox", "");
  expect(screen.queryByRole("img", { name: "Mockup: ../x.svg" })).toBeNull();
  expect(screen.getByText("Mockup ../x.svg not shown: not a plain file name")).toBeInTheDocument();
});

const decision = question({
  kind: "decision",
  body: {
    questions: [{ question: "Which layout?", options: [{ label: "Cards" }, { label: "List" }] }],
  },
  mockups: [
    m({ id: "mk_q", name: "today.png", kind: "png" }),
    m({ id: "mk_a", name: "cards.svg", option: 0 }),
    m({ id: "mk_b", name: "list.html", kind: "html", option: 1 }),
  ],
});

test("each option shows its own mockup, the question's sits under the legend", () => {
  mockApi({});
  renderPage(<QuestionCard question={decision} />);
  const rows = document.querySelectorAll(".option-row");
  expect(within(rows[0] as HTMLElement).getByRole("img", { name: "Mockup: cards.svg" })).toBeInTheDocument();
  expect(within(rows[1] as HTMLElement).getByTitle("Mockup: list.html")).toBeInTheDocument();
  const legendMockups = document.querySelector("fieldset > .mockups") as HTMLElement;
  expect(within(legendMockups).getByRole("img", { name: "Mockup: today.png" })).toBeInTheDocument();
});

test("the compact chat row hints at the mockups", () => {
  mockApi({});
  renderPage(<ChatQuestionCard question={decision} compact />);
  expect(screen.getByText(/Which layout\? 🖼 3/)).toBeInTheDocument();
  expect(screen.queryByRole("img", { name: /^Mockup:/ })).toBeNull();
});
