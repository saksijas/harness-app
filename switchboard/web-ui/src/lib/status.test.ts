// @vitest-environment node
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { ringFor, statusLabel, statusOf, statusOfTask, type Status } from "./status";

const artifact = JSON.parse(
  readFileSync(new URL("../../../tests/e2e/artifacts/rp_status.e2e.json", import.meta.url), "utf8"),
) as { labels: [string, string][] };

const rows = (key: string) => artifact.labels.filter(([s]) => s === key);
const PLAIN: Status[] = ["up_next", "starting", "working", "waiting", "needs_you", "stuck", "ready", "done", "quiet"];

describe("status vocabulary (repolish Task 2)", () => {
  it("matches the Python table word for word", () => {
    for (const s of PLAIN) expect(statusLabel(s)).toBe(rows(s)[0]![1]);
    expect(statusLabel("quiet", 12)).toBe(rows("quiet")[1]![1]);
    expect(statusLabel("quiet", 0)).toBe(rows("quiet")[2]![1]);
    expect(statusLabel("unknown-kind" as Status)).toBe(rows("unknown-kind")[0]![1]);
  });
  it("needs_you wins over run state", () => {
    expect(statusOf({ status: "running", pending_question_id: "q_1" })).toBe("needs_you");
  });
  it("maps run states", () => {
    expect(statusOf({ status: "starting" })).toBe("starting");
    expect(statusOf({ status: "running" })).toBe("working");
    expect(statusOf({ status: "running", heartbeat: { minutes_since_output: 2 } })).toBe("working");
    expect(statusOf({ status: "running", heartbeat: { minutes_since_output: 12 } })).toBe("quiet");
    expect(statusOf({ status: "waiting" })).toBe("needs_you");
    expect(statusOf({ status: "idle" })).toBe("waiting");
    expect(statusOf({ status: "failed" })).toBe("stuck");
    expect(statusOf({ status: "done" })).toBe("done");
    expect(statusOf({ status: "stopped" })).toBe("done");
    expect(statusOf({ status: "brand-new" })).toBe("waiting");
  });
  it("maps task states", () => {
    expect(statusOfTask({ status: "queued" })).toBe("up_next");
    expect(statusOfTask({ status: "active" })).toBe("working");
    expect(statusOfTask({ status: "delivered" })).toBe("ready");
  });
  it("every status has a ring with an icon", () => {
    for (const s of PLAIN) expect(ringFor(s).icon).toBeTruthy();
  });
});
