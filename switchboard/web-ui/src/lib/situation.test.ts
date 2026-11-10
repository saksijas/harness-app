// 050 Task 3 (spec 2026-11-03-048-050 §5, §8; plan Q3): the card's pure
// pieces. Core writes the card's words; the UI only names the stop kind and
// turns the API's actions into buttons.
//
// Ways it can fail, written first:
// 1. a kind shows as its code, or an unknown one breaks the chip;
// 2. a disabled action is clickable, or loses its why_not;
// 3. the buttons come in another order than Retry, Resume, Start over.
import { describe, expect, it } from "vitest";
import { cardButtons, kindChip } from "./situation";

describe("kindChip", () => {
  it("names each stop kind", () => {
    expect(kindChip("failed")).toEqual({ text: "Failed", tone: "bad" });
    expect(kindChip("stalled")).toEqual({ text: "Stalled", tone: "bad" });
    expect(kindChip("stopped")).toEqual({ text: "Stopped", tone: "muted" });
    expect(kindChip("paused")).toEqual({ text: "Paused", tone: "warn" });
    expect(kindChip("limit")).toEqual({ text: "Usage limit", tone: "warn" }); // 057
  });
});

describe("cardButtons", () => {
  it("keeps the order and the why_not of a disabled one", () => {
    const got = cardButtons([
      { name: "start_over", enabled: true, why_not: null },
      { name: "retry", enabled: false, why_not: "3 retries used: start over or ask in Chat" },
      { name: "resume", enabled: true, why_not: null },
    ]);
    expect(got.map((b) => b.label)).toEqual(["Retry", "Resume", "Start over"]);
    expect(got[0]).toMatchObject({ disabled: true, title: "3 retries used: start over or ask in Chat" });
    expect(got[1]).toMatchObject({ disabled: false, title: undefined });
  });

  it("is empty when nothing applies", () => {
    expect(cardButtons([])).toEqual([]);
  });
});
