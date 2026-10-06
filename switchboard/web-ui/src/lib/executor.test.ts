/*
 * M5 final fix C (product review P2-3, P2-4 and the minors): failure modes for
 * the display helpers, written first. Everything here is a UI-only mapping of
 * what the API sends; the API is not changed.
 * 1. `await_outcome` or `__end__` shown raw; a phase name (or any other node,
 *    or a hostile one) changed, so the chip and the graph disagree.
 * 2. An unavailable reason keeps its prefix ("the langgraph executor is not
 *    available: ..."), so a chip that already says "LangGraph unavailable"
 *    repeats itself. The prefix is matched loosely (group B rewords it to "the
 *    LangGraph executor is unavailable: <cause>; see `switchboard doctor`
 *    (executor)"): a reason in any other wording must come back whole, never
 *    emptied or cut in the middle.
 * 3. A Python delivery admitted because LangGraph was unavailable is not told
 *    from one the operator chose (reason "setting"), or from a legacy row (no
 *    reason, "default"); a wording change makes the fallback invisible; a
 *    reason that merely names LangGraph ("delivery.executor is langgraph")
 *    reads as a fallback.
 * 4. The setting's reason "setting" reads as "(setting)" in Settings; another
 *    reason is changed too (only the exact word is the mapping).
 * 5. A save id is shown in full (a 36-character UUID on a phone), or cut so
 *    far that it stops being an id; a short id gains an ellipsis or is lost.
 * 6. The doctor hint is added to a reason that already says "doctor" (read
 *    twice), or left off one that does not.
 */
import { expect, test } from "vitest";
import { executor } from "../test/m5Fixtures";
import {
  fellBackToPython,
  mentionsDoctor,
  nodeLabel,
  reasonLabel,
  shortId,
  unavailableCause,
} from "./executor";

// M5 final fix C
test("await_outcome and __end__ get friendly names; every other node is as sent", () => {
  expect(nodeLabel("await_outcome")).toBe("waiting for an outcome");
  expect(nodeLabel("__end__")).toBe("finished");
  for (const phase of ["plan", "plan_gate", "build", "freeze", "validate", "review", "publish", "failure"]) {
    expect(nodeLabel(phase)).toBe(phase);
  }
  expect(nodeLabel("<img src=x>")).toBe("<img src=x>");
});

test("the unavailable prefix is dropped in the old and the new wording", () => {
  expect(unavailableCause("the langgraph executor is not available: not started")).toBe("not started");
  expect(unavailableCause("langgraph unavailable: not started")).toBe("not started");
  expect(
    unavailableCause("the LangGraph executor is unavailable: pins failed; see `switchboard doctor` (executor)"),
  ).toBe("pins failed; see `switchboard doctor` (executor)");
});

test("a reason in any other wording comes back whole", () => {
  for (const reason of [
    "graph deliver/9 is not in this daemon",
    "langgraph has no graph for deliver",
    "something else entirely",
    "the langgraph executor is not available:",
    "",
  ]) {
    expect(unavailableCause(reason)).toBe(reason);
  }
});

test("a Python delivery that fell back is told from one that was chosen", () => {
  const python = (reason: string | null | undefined) => executor({ name: "python", version: null, reason });
  expect(fellBackToPython(python("langgraph unavailable: not started"))).toBe(true);
  expect(
    fellBackToPython(python("the LangGraph executor is unavailable: x; see `switchboard doctor` (executor)")),
  ).toBe(true);
  expect(fellBackToPython(python("langgraph has no graph for deliver"))).toBe(true);
  for (const reason of [
    "setting",
    "default",
    "delivery.executor is python",
    "delivery.executor is langgraph", // names LangGraph, says nothing was unavailable
    "",
    null,
    undefined,
  ]) {
    expect(fellBackToPython(python(reason)), String(reason)).toBe(false);
  }
  // A LangGraph delivery never "fell back".
  expect(fellBackToPython(executor({ reason: "langgraph unavailable: x" }))).toBe(false);
  expect(fellBackToPython(null)).toBe(false);
  expect(fellBackToPython(undefined)).toBe(false);
});

test("only the exact reason 'setting' is shown as delivery.executor", () => {
  expect(reasonLabel("setting")).toBe("delivery.executor");
  expect(reasonLabel("settings changed")).toBe("settings changed");
  expect(reasonLabel("delivery.executor is python")).toBe("delivery.executor is python");
  expect(reasonLabel("langgraph unavailable: not started")).toBe("langgraph unavailable: not started");
});

test("an id is cut to eight characters; a shorter one is untouched", () => {
  expect(shortId("1f0abcde-1234-5678-9abc-def012345678")).toBe("1f0abcde");
  expect(shortId("sv_00")).toBe("sv_00");
  expect(shortId("12345678")).toBe("12345678");
});

test("the doctor hint is told from a reason that already carries it", () => {
  expect(mentionsDoctor("x; see `switchboard doctor` (executor)")).toBe(true);
  expect(mentionsDoctor("the langgraph executor is not available: not started")).toBe(false);
});
// end M5 final fix C
