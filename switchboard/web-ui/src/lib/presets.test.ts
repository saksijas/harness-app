/*
 * repolish Task 23, failure modes written first (permissions are
 * security-sensitive: a preset must never grant more than its sentence says):
 * 1. switching grants first and revokes after (a window with both), or never revokes;
 * 2. a pending proposal gets revoked or answered by a preset (only active grants);
 * 3. a yolo repo shows a working picker, or a preset tries to revoke the config grant;
 * 4. an expired grant still counts toward the preset;
 * 5. the countdown keeps ticking below zero;
 * 6. a preset applied twice leaves two grants;
 * 7. a preset's grant names more kinds or roles than its sentence;
 * 8. a grant covering every repo hides behind "Ask me first".
 * 9. (final fix C-m1) the browser clock re-decides expiry: a browser ahead of
 *    the daemon shows "Ask me first" while the daemon still honours the grant.
 */
import { describe, expect, it } from "vitest";
import type { components } from "../api/schema";
import { PRESET_KINDS, ROLES, isYolo, minutesLeft, planPreset, presetOf, yoloSource } from "./presets";

type Grant = components["schemas"]["GrantOut"];
const g = (id: string, kinds: string[], extra: Partial<Grant> = {}) =>
  ({ id, repo: "app", roles: ROLES, kinds, status: "active", expires_at: null, source: "db", ...extra }) as Grant;
const EDIT = ["read", "edit_in_worktree"];

describe("presets (repolish Task 23)", () => {
  it("reads the preset in force", () => {
    expect(presetOf([], "app")).toBe("ask");
    expect(presetOf([g("1", EDIT)], "app")).toBe("edit");
    expect(presetOf([g("1", [...EDIT, "bash"])], "app")).toBe("edit_run");
    expect(presetOf([g("1", ["bash"])], "app")).toBe("custom");
    expect(presetOf([g("1", EDIT, { status: "proposed" })], "app")).toBe("ask");
    expect(presetOf([g("1", EDIT, { status: "expired" })], "app")).toBe("ask"); // repolish final fix (C-m1)
  });
  it("is custom for anything that is not exactly one preset grant", () => {
    expect(presetOf([g("1", EDIT), g("2", ["bash"])], "app")).toBe("custom");
    expect(presetOf([g("1", EDIT, { roles: ["planner"] })], "app")).toBe("custom");
    expect(presetOf([g("1", ["*"])], "app")).toBe("custom");
    expect(presetOf([g("1", EDIT, { repo: "*" })], "app")).toBe("custom");
    expect(presetOf([g("1", EDIT, { repo: "other" })], "app")).toBe("ask");
  });
  // repolish final fix (C-m1): the server decides what is in force
  it("an active grant counts whatever the browser clock says (the server decides)", () => {
    const grants = [g("1", EDIT, { expires_at: "2000-01-01T00:00:00Z" })];
    expect(presetOf(grants, "app")).toBe("edit");
    expect(presetOf([g("1", EDIT, { status: "revoked" })], "app")).toBe("ask");
  });
  // end repolish final fix
  it("revokes before it grants, and only active stored grants of this repo", () => {
    const grants = [
      g("a", ["bash"]),
      g("b", ["read"], { repo: "other" }),
      g("c", ["read"], { status: "proposed" }),
      g("yolo:app", ["*"], { source: "config" }),
      g("d", ["read"], { repo: "*" }),
    ];
    expect(planPreset(grants, "app", "edit", null)).toEqual({
      revoke: ["a"],
      add: { repo: "app", roles: ROLES, kinds: EDIT, expires_at: null, reason: "preset: edit" },
    });
    expect(planPreset(grants, "app", "ask", null)).toEqual({ revoke: ["a"], add: null });
  });
  it("never names more than the sentence: edit has no bash, edit_run only adds bash", () => {
    expect(PRESET_KINDS.edit).toEqual(EDIT);
    expect(PRESET_KINDS.edit_run).toEqual([...EDIT, "bash"]);
    // "commands still ask": the edit preset has no command kind at all
    for (const k of PRESET_KINDS.edit) expect(k).not.toMatch(/bash/);
    for (const k of [...PRESET_KINDS.edit, ...PRESET_KINDS.edit_run]) expect(k).not.toBe("*");
    expect(ROLES).toEqual(["planner", "builder", "reviewer", "stack_reviewer", "manual"]);
  });
  it("revokes every stored grant of the repo whatever its expiry (skewed clock)", () => {
    const grants = [g("old", EDIT, { expires_at: "2000-01-01T00:00:00Z" }), g("new", EDIT)];
    expect(planPreset(grants, "app", "ask", null).revoke).toEqual(["old", "new"]);
  });
  it("applied twice leaves exactly one grant", () => {
    let store = [g("a", EDIT)];
    for (const n of ["x", "y"]) {
      const plan = planPreset(store, "app", "edit", null);
      store = store.filter((s) => !plan.revoke.includes(s.id));
      if (plan.add) store.push(g(n, plan.add.kinds));
    }
    expect(store.map((s) => s.id)).toEqual(["y"]);
  });
  it("sees yolo only from a config grant on this repo", () => {
    expect(isYolo([g("yolo:app", ["*"], { source: "config" })], "app")).toBe(true);
    expect(isYolo([g("yolo:web", ["*"], { source: "config", repo: "web" })], "app")).toBe(false);
    expect(isYolo([g("1", EDIT)], "app")).toBe(false);
  });
  it("names where yolo comes from: the repo's own entry or the default (Pair Task 24)", () => {
    const own = g("yolo:app", ["*"], { source: "config", reason: "repos.yaml yolo: true" });
    const inherited = g("yolo:app", ["*"], { source: "config", reason: "switchboard.yaml yolo: true (inherited)" });
    expect(yoloSource([own], "app")).toBe("repos.yaml");
    expect(yoloSource([inherited], "app")).toBe("default");
    expect(yoloSource([g("1", EDIT)], "app")).toBeNull();
  });
  it("counts minutes down and stops at zero", () => {
    const at = Date.parse("2026-10-08T12:00:00Z");
    expect(minutesLeft("2026-10-08T12:48:30Z", at)).toBe(48);
    expect(minutesLeft("2026-10-08T12:00:30Z", at)).toBe(0);
    expect(minutesLeft("2026-10-08T11:00:00Z", at)).toBeNull();
    expect(minutesLeft(null, at)).toBeNull();
  });
});
