// repolish Task 20 fix (ruling C19)
import { describe, expect, it } from "vitest";
import { toolLine } from "./orchestratorTools";

describe("toolLine", () => {
  it("maps known tools to fixed sentences", () => {
    expect(toolLine("start_run")).toBe("Started a task");
    expect(toolLine("send_to_run")).toBe("Messaged an agent");
    expect(toolLine("mcp__switchboard__start_run")).toBe("Started a task");
  });
  it("read_/list_ tools check on the agents", () => {
    expect(toolLine("read_runs")).toBe("Checked on the agents");
    expect(toolLine("list_tasks")).toBe("Checked on the agents");
  });
  it("unknown or malformed tools are 'Used a tool', never the raw name", () => {
    expect(toolLine("brand_new_tool")).toBe("Used a tool");
    expect(toolLine(undefined)).toBe("Used a tool");
    expect(toolLine("constructor")).toBe("Used a tool");
  });
  it("no line carries an id or an argument dump", () => {
    for (const t of ["start_run", "create_task", "x_task_id=t_2", "status"]) {
      expect(toolLine(t)).not.toMatch(/t_\d|=|_/);
    }
  });
});
