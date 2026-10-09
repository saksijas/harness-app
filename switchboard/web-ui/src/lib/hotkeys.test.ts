import { describe, expect, it, vi } from "vitest";
import { listHotkeys, registerHotkey } from "./hotkeys";

describe("hotkey registry (repolish Task 25)", () => {
  it("lists registrations and forgets them on unregister", () => {
    const before = listHotkeys().length;
    const off = registerHotkey({ keys: "x", label: "Do x", scope: "chat", handler: () => {} });
    expect(listHotkeys()).toContainEqual({ keys: "x", label: "Do x", scope: "chat" });
    expect(listHotkeys()).toHaveLength(before + 1);
    off();
    expect(listHotkeys()).toHaveLength(before);
  });
  it("global bindings fire on their key, not while typing", () => {
    const handler = vi.fn();
    const off = registerHotkey({ keys: "?", label: "Help", scope: "global", handler });
    const area = document.createElement("textarea");
    document.body.append(area);
    area.dispatchEvent(new KeyboardEvent("keydown", { key: "?", bubbles: true }));
    expect(handler).not.toHaveBeenCalled();
    document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "?", bubbles: true }));
    expect(handler).toHaveBeenCalledTimes(1);
    off();
    area.remove();
  });
  it("mod+k fires even while typing; bare k never does", () => {
    const handler = vi.fn();
    const off = registerHotkey({ keys: "mod+k", label: "Palette", scope: "global", handler });
    const area = document.createElement("textarea");
    document.body.append(area);
    area.dispatchEvent(new KeyboardEvent("keydown", { key: "k", metaKey: true, bubbles: true }));
    area.dispatchEvent(new KeyboardEvent("keydown", { key: "k", ctrlKey: true, bubbles: true }));
    expect(handler).toHaveBeenCalledTimes(2);
    document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "k", bubbles: true }));
    expect(handler).toHaveBeenCalledTimes(2);
    off();
    area.remove();
  });
  it("g then c is a two-key binding", () => {
    const handler = vi.fn();
    const off = registerHotkey({ keys: "g c", label: "Chat", scope: "global", handler });
    document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "g", bubbles: true }));
    document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "c", bubbles: true }));
    expect(handler).toHaveBeenCalledTimes(1);
    document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "c", bubbles: true }));
    expect(handler).toHaveBeenCalledTimes(1);
    off();
  });
});
