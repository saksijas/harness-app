/*
 * M4b Task 16 failure modes for one finding (ruling S6, written first):
 * 1. Agent text (summary, evidence, correction, tests, file path) is
 *    rendered as Markdown or HTML: `<img onerror>` becomes an element,
 *    `[x](https://evil)` or `javascript:` becomes an anchor.
 * 2. A permalink or commit URL from the API that is not https://github.com/
 *    becomes a link; a null link hides the location instead of showing it.
 * 3. The technical fields crowd the phone view instead of folding away.
 */
import { render, screen } from "@testing-library/react";
import { expect, test } from "vitest";
import { sha, stackFinding } from "../test/stackFixtures";
import { StackFinding } from "./StackFinding";

const HOSTILE = "<img src=x onerror=alert(1)> [click](javascript:alert(1)) [x](https://evil.example)";

test("severity, summary, a github permalink and the commit; details folded", () => {
  const { container } = render(<StackFinding finding={stackFinding()} />);
  expect(screen.getByText("Important")).toBeInTheDocument();
  expect(screen.getByText("The lock is released twice.")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "core/lock.py:3-5" })).toHaveAttribute(
    "href",
    `https://github.com/octo/app/blob/${sha("b")}/core/lock.py#L3-L5`,
  );
  const commit = screen.getByRole("link", { name: "bbbbbbb" });
  expect(commit).toHaveAttribute("href", `https://github.com/octo/app/commit/${sha("b")}`);
  expect(commit).toHaveAttribute("rel", "noreferrer noopener");
  const details = container.querySelector("details");
  expect(details).not.toBeNull();
  expect(details).not.toHaveAttribute("open");
  expect(details).toHaveTextContent("drop the second release");
  expect(details).toHaveTextContent("test_release_once");
});

test("hostile text stays text and hostile links stay text", () => {
  const { container } = render(
    <StackFinding
      finding={stackFinding({
        summary_plain: HOSTILE,
        file: "<script>x</script>.py",
        details: {
          evidence: HOSTILE,
          acceptance_criterion: HOSTILE,
          required_correction: HOSTILE,
          required_tests: [HOSTILE],
        },
        permalink: "javascript:alert(1)",
        commit_url: "https://evil.example/commit/1",
      })}
    />,
  );
  expect(container.querySelector("img")).toBeNull();
  expect(container.querySelector("script")).toBeNull();
  expect(container.querySelectorAll("a")).toHaveLength(0);
  expect(screen.getAllByText(HOSTILE, { exact: false }).length).toBeGreaterThan(0);
  // The location and commit are still shown, as text.
  expect(screen.getByText("<script>x</script>.py:3-5")).toBeInTheDocument();
  expect(screen.getByText("bbbbbbb")).toBeInTheDocument();
});

test("a null permalink shows the location as text; a note has no severity", () => {
  const { container } = render(
    <StackFinding
      finding={stackFinding({
        kind: "note",
        severity: null,
        line_start: 7,
        line_end: 7,
        permalink: null,
        commit_sha: null,
        commit_url: null,
        summary_plain: "Consider a helper.",
      })}
    />,
  );
  expect(screen.getByText("Note")).toBeInTheDocument();
  expect(screen.getByText("core/lock.py:7")).toBeInTheDocument();
  expect(container.querySelectorAll("a")).toHaveLength(0);
});
