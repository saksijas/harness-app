/*
 * M4R Task 13 (M4S product review): the run's tool profile and egress on the
 * Setup card. Failure modes pinned here (written before the code):
 * 1. `tools` and `egress` (M4S Task 11) are on the API but not on the page.
 * 2. A Codex run shows a Claude tool list (Codex has none: its sandbox and
 *    web search off decide).
 * 3. A run with no recorded egress, or an older server without the fields,
 *    shows "null", "undefined" or an empty line.
 * 4. A namespace name or a digest becomes HTML; the full 64-character digest
 *    widens the phone.
 */
import { render, screen } from "@testing-library/react";
import { expect, test } from "vitest";
import { personaSnapshot, setupOut } from "../test/fixtures";
import { EffectiveSetup } from "./EffectiveSetup";

const DIGEST = "a".repeat(64);

test("a Claude run lists its tools and the egress it opened with", () => {
  render(
    <EffectiveSetup
      persona={personaSnapshot()}
      setup={setupOut({
        tools: ["Read", "Grep", "Bash"],
        egress: { mode: "netns", ns: "sb-ro<b>x</b>", hosts_sha256: DIGEST },
      })}
    />,
  );
  expect(screen.getByText("Tools: Read, Grep, Bash")).toBeInTheDocument();
  expect(
    screen.getByText("Internet access: netns (namespace sb-ro<b>x</b>) · allowed hosts sha256 aaaaaaaaaaaa"),
  ).toBeInTheDocument();
  expect(document.querySelector("b")).toBeNull();
});

test("a Codex run has no per-tool list; egress not recorded", () => {
  render(
    <EffectiveSetup
      persona={personaSnapshot({ runtime: "codex" })}
      setup={setupOut({ runtime: "codex", tools: [], egress: null })}
    />,
  );
  expect(
    screen.getByText("Tools: Codex has no per-tool list (its sandbox decides; web search is off)."),
  ).toBeInTheDocument();
  expect(screen.getByText("Internet access: not recorded for this run.")).toBeInTheDocument();
});

test("an older server without the fields says nothing about them", () => {
  const { container } = render(<EffectiveSetup persona={personaSnapshot()} setup={setupOut()} />);
  expect(screen.queryByText(/^Tools:/)).toBeNull();
  expect(screen.queryByText(/^Internet access:/)).toBeNull();
  expect(container.textContent).not.toMatch(/null|undefined/);
});
