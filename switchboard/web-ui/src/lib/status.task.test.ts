// @vitest-environment node
// P2e Task 3: the task-level resolver (UI review U1, U4) over the backend's
// own worlds: tests/e2e/test_p2e_stage.py writes p2e_stage.e2e.json, one
// world per task state of the plan's Review Focus 2 (plus a manual task and
// a stack review); each row here is what that task must read.
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { rollUp, sentenceOfTask, statusOfTask, type TaskLike } from "./status";

const worlds = JSON.parse(
  readFileSync(new URL("../../../tests/e2e/artifacts/p2e_stage.e2e.json", import.meta.url), "utf8"),
) as { worlds: Record<string, [TaskLike][]> };

const task = (world: string): TaskLike => {
  const steps = worlds.worlds[world] as unknown as TaskLike[] | undefined;
  if (!steps?.[0]) throw new Error(`no world ${world}`);
  return steps[0];
};

// world -> [word, tone, icon, pulse, sentence]
const TABLE: Record<string, [string, string, string, boolean, string]> = {
  draft: ["Draft", "neutral", "edit", false, "Not started yet."],
  plan_gate: ["Needs you", "attention", "hand", false, "Waiting for you to approve the plan."],
  build_round_2: ["Working", "working", "spinner", true, "Builder is fixing review notes (round 2 of 3)."],
  checks_failed: ["Working", "working", "spinner", true, "Builder is fixing failed checks (round 1 of 3)."],
  review_changes: ["Working", "working", "spinner", true, "Builder is fixing review notes (round 1 of 3)."],
  pr_failing_checks: ["Failed", "danger", "x", false, "PR #1 is open, but its checks are failing."],
  merged: ["Done", "success", "check", false, "PR #1 was merged."],
  cancelled: ["Cancelled", "neutral", "x", false, "This task was cancelled."],
  stuck: ["Stuck", "danger", "alert", false, "Builder stopped making progress. Retry it or take over."],
  capacity_blocked: ["Waiting", "neutral", "pause", false, "Waiting for a free account to plan."],
  manual_running: ["Working", "working", "spinner", true, "Builder is working on it."],
  stack_reviewing: ["Working", "working", "spinner", true, "Reviewing PR #11."],
};

describe("statusOfTask and sentenceOfTask (P2e Task 3)", () => {
  it("covers every world the backend wrote", () => {
    expect(Object.keys(worlds.worlds).sort()).toEqual(Object.keys(TABLE).sort());
  });
  for (const [world, [word, tone, icon, pulse, sentence]] of Object.entries(TABLE)) {
    it(world, () => {
      const t = task(world);
      const s = statusOfTask(t);
      expect([s.word, s.tone, s.icon, s.pulse]).toEqual([word, tone, icon, pulse]);
      expect(sentenceOfTask(t)).toBe(sentence);
    });
  }

  it("strict priority: a question beats a running step", () => {
    const t = task("build_round_2");
    const asked: TaskLike = { ...t, stage: { ...t.stage!, reason: "question" } };
    expect(statusOfTask(asked).key).toBe("needs_you");
    expect(sentenceOfTask(asked)).toBe("Waiting for you to answer a question.");
  });

  it("an unknown reason falls back to the task's own status", () => {
    const t = task("draft");
    const odd: TaskLike = { ...t, status: "queued", stage: { ...t.stage!, reason: "brand-new" as never } };
    expect(statusOfTask(odd).key).toBe("up_next");
    expect(sentenceOfTask({ status: "done" })).toBe("Done.");
    expect(statusOfTask({ status: "cancelled" }).key).toBe("cancelled");
  });
});

describe("rollUp (P2e Task 3)", () => {
  it("picks the worst status", () => {
    const all = Object.keys(TABLE).map((w) => statusOfTask(task(w)));
    expect(rollUp(all)?.key).toBe("needs_you");
    expect(rollUp(all.filter((s) => s.key !== "needs_you"))?.key).toBe("stuck");
    expect(rollUp([statusOfTask(task("merged")), statusOfTask(task("capacity_blocked"))])?.key).toBe("waiting");
    expect(rollUp([statusOfTask(task("merged")), statusOfTask(task("cancelled"))])?.key).toBe("done");
    expect(rollUp([])).toBeNull();
  });
  it("the order is needs you > stuck > failed > working > waiting > ready > done > cancelled", () => {
    const order = ["needs_you", "stuck", "failed", "working", "waiting", "up_next", "draft", "ready", "done", "cancelled"] as const;
    for (let i = 0; i < order.length - 1; i++) {
      const worse = { key: order[i] } as never;
      const better = { key: order[i + 1] } as never;
      expect(rollUp([better, worse])).toBe(worse);
    }
  });
});
