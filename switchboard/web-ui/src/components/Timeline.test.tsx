import { fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ApiEvent } from "../api/types";
import { Timeline } from "./Timeline";

let id = 0;
const ev = (kind: string, group: string | null, text = kind, resets_at: number | null = null): ApiEvent => ({
  id: ++id, at: "2026-10-08T00:00:00Z", subject_type: "run", subject_id: "r_1", kind: "run.tool", data: { summary: "raw-" + text },
  step: { kind, icon: "read", text, group, resets_at },
});

afterEach(() => { localStorage.clear(); vi.restoreAllMocks(); });

describe("Timeline (repolish Task 10)", () => {
  it("shows narration bold, collapses a group, expands it, counts hidden", () => {
    const list = [ev("narration", null, "Audit first."), ev("tool", "read", "Read a.py"), ev("tool", "read", "Read b.py"), ev("hidden", null), ev("hidden", null)];
    const { container } = render(<Timeline events={list} live={false} />);
    expect(container.querySelector("strong")).toHaveTextContent("Audit first.");
    const btn = screen.getByRole("button", { name: /Read 2 files/ });
    expect(btn).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("Read a.py")).toBeNull();
    fireEvent.click(btn);
    expect(btn).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText("Read a.py")).toBeInTheDocument();
    expect(screen.getByText("2 routine events hidden")).toBeInTheDocument();
  });
  // P2e Task 8: failures stand apart in the danger tone, never inside a category
  // 083 T6: only reads group now, so the failure sits inside a run of reads
  it("a group shows '1 failed' as a danger tail and does not count it as a success", () => {
    const bad = { ...ev("tool", "read", "Read c.py"), data: { is_error: true } };
    render(<Timeline events={[ev("tool", "read", "Read a.py"), bad, ev("tool", "read", "Read b.py")]} live={false} />);
    const btn = screen.getByRole("button", { name: /Read 2 files/ });
    const tail = within(btn).getByText(/1 failed/);
    expect(tail).toHaveClass("tone-danger");
    expect(btn.textContent).not.toMatch(/3 files/);
  });
  // repolish final fix (B-M3): the copy rule: no raw event kind in the plain view
  it("an event without a step reads as plain text, its kind only in the raw log", () => {
    const bare: ApiEvent = { ...ev("tool", null), kind: "run.weird_internal", step: null };
    const { container } = render(<Timeline events={[bare]} live={false} />);
    expect(container.textContent).not.toContain("run.weird_internal");
    expect(container.querySelector("code")).toBeNull();
    expect(screen.getByText("An update (details in the raw log)")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("switch", { name: /Show raw log/ }));
    expect(container.textContent).toContain("run.weird_internal");
  });
  // end repolish final fix
  it("raw switch shows raw rows and persists", () => {
    const list = [ev("narration", null, "Hello")];
    const { unmount } = render(<Timeline events={list} live={false} />);
    fireEvent.click(screen.getByRole("switch", { name: /Show raw log/ }));
    expect(screen.getByText(/run\.tool/).tagName).toBe("CODE");
    expect(localStorage.getItem("sb.rawLog")).toBe("1");
    unmount();
    render(<Timeline events={list} live={false} />);
    expect(screen.getByRole("switch")).toBeChecked();
  });
  it("survives localStorage throwing", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("private"); });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("private"); });
    render(<Timeline events={[ev("narration", null, "Hi")]} live={false} />);
    fireEvent.click(screen.getByRole("switch"));
    expect(screen.getByRole("switch")).toBeChecked();
  });
  it("a paused pill shows the local resume time", () => {
    const at = Math.floor(Date.UTC(2026, 9, 8, 15, 30) / 1000);
    render(<Timeline events={[ev("pill", null, "Paused — its account hit its usage limit", at)]} live={false} />);
    const t = new Date(at * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    expect(screen.getByText(`Paused — its account hit its usage limit · Resuming at ${t}`)).toBeInTheDocument();
  });
  it("step text never becomes elements", () => {
    const { container } = render(<Timeline events={[ev("narration", null, "<img src=x onerror=alert(1)>")]} live={false} />);
    expect(container.querySelector("img")).toBeNull();
    expect(within(container).getByText(/<img/)).toBeInTheDocument();
  });
});

// P2e Task 8 fix round 1 (R9): a lone failed tool is danger-toned too
describe("a failed tool on its own (P2e Task 8 fix round 1)", () => {
  it("shows 'failed' in the danger tone, from the row's flag", () => {
    const bad = { ...ev("tool", "run", "Ran a command"), data: { tool_id: "t1", is_error: true } };
    render(<Timeline events={[bad]} live={false} />);
    const row = screen.getByText("Ran a command").closest("li")!;
    expect(row).toHaveClass("tone-danger");
    expect(within(row).getByText(/failed/)).toBeInTheDocument();
  });
  it("shows it from a live result event for the row's tool id", () => {
    const row = { ...ev("tool", "run", "Ran a command"), data: { tool_id: "t1" } };
    const result = { ...ev("hidden", null, "r"), kind: "run.runtime.tool_result", data: { tool_id: "t1", is_error: true } };
    render(<Timeline events={[row, result]} live={false} />);
    expect(screen.getByText("Ran a command").closest("li")).toHaveClass("tone-danger");
  });
  it("a success is not toned", () => {
    render(<Timeline events={[{ ...ev("tool", "run", "Ran a command"), data: { tool_id: "t1" } }]} live={false} />);
    expect(screen.getByText("Ran a command").closest("li")).not.toHaveClass("tone-danger");
  });
});
