// 054 Task 6 (spec 2026-11-03-054 §2): Settings → Advanced → Knobs.
//
// Ways it can fail, written first:
// 1. a knob's value in use, default, crew's value, bounds or state is missing;
// 2. Pin posts the wrong knob or the wrong value, or the card does not show
//    the answer;
// 3. the card shows while crew is off;
// 4. (054 v1.2) a running trial reads like a kept one, or a verdict loses
//    its numbers or its reason.
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { KnobsCard } from "./KnobsCard";
import { trialText } from "../../api/protocol";
import { knobsView, trial } from "../../test/protocolFixtures";
import { json, renderApp } from "../../test/utils";

describe("KnobsCard", () => {
  it("lists each knob read-only with its bounds and state", async () => {
    renderApp(<KnobsCard />, { routes: { "GET /api/knobs": () => json(knobsView()) } });
    const list = await screen.findByRole("list", { name: "Knobs" });
    const rows = within(list).getAllByRole("listitem");
    expect(rows).toHaveLength(3);
    expect(rows[0]).toHaveTextContent("Retries per task");
    expect(rows[0]).toHaveTextContent("In use2");
    expect(rows[0]).toHaveTextContent("Default3");
    expect(rows[0]).toHaveTextContent("Bounds1–5");
    expect(rows[0]).toHaveTextContent("Statemoved by crew");
    expect(rows[0]).toHaveTextContent("Last trial kept on 2026-11-04: 3 → 2; tokens per merged PR 1000 → 700");
    expect(rows[1]).toHaveTextContent("Stateon trial");
    expect(rows[1]).toHaveTextContent("On trial: 2 → 1 until 2026-11-04 23:00 UTC");
    expect(rows[2]).toHaveTextContent("claude-haiku-5-5, claude-sonnet-5-5");
    expect(within(rows[2]!).getByRole("checkbox", { name: /Pin/ })).toBeChecked();
    expect(screen.queryByRole("spinbutton")).toBeNull(); // read-only
  });

  it("pins a knob and shows crew's answer", async () => {
    const posted: unknown[] = [];
    renderApp(<KnobsCard />, {
      routes: {
        "GET /api/knobs": () => json(knobsView()),
        "POST /api/knobs/tasks.retry_limit/pin": (body) => {
          posted.push(body);
          return json(knobsView({ note: "Saved; crew hears of it at the next sync (crew unavailable)." }));
        },
      },
    });
    const list = await screen.findByRole("list", { name: "Knobs" });
    fireEvent.click(within(within(list).getAllByRole("listitem")[0]!).getByRole("checkbox", { name: /Pin/ }));
    await waitFor(() => expect(posted).toEqual([{ pinned: true }]));
    expect(await screen.findByRole("status")).toHaveTextContent("next sync");
  });

  it("says each trial outcome in one line", () => {
    expect(trialText(null)).toBe("");
    expect(trialText(trial())).toBe("On trial: 3 → 2 until 2026-11-04 23:00 UTC");
    expect(
      trialText(trial({ outcome: "reverted", ended_at: "2026-11-04T23:00:00+00:00", reason: "no evidence" })),
    ).toBe("Last trial reverted on 2026-11-04: 3 → 2 (no evidence)");
    expect(trialText(trial({ outcome: "ended", ended_at: "2026-11-04T23:00:00+00:00", reason: "pinned" }))).toBe(
      "Last trial ended on 2026-11-04 (pinned): 3 → 2 not kept",
    );
  });

  it("is not shown while crew is off", async () => {
    renderApp(<KnobsCard />, { routes: { "GET /api/knobs": () => json(knobsView({ enabled: false })) } });
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByRole("heading", { name: "Knobs" })).toBeNull();
  });
});
