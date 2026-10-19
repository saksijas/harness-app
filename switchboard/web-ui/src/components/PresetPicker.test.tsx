/*
 * repolish Task 23 failure modes for the preset picker (written first):
 * 1. a switch grants before it revokes, or the DELETEs run in parallel with the POST;
 * 2. a pending proposal gets a DELETE or an answer from a preset change;
 * 3. a yolo repo shows a working picker;
 * 4. a grant that expires mid-view still shows as the preset and as a chip;
 * 5. the countdown goes below zero;
 * 6. a second click while a change is running applies the preset twice;
 * 7. a DELETE or POST error is hidden, or the POST still goes after a failed DELETE.
 */
import { act, cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { json, mockApi, renderPage } from "../test/utils";
import { PresetPicker } from "./PresetPicker";

const ROLES = ["planner", "builder", "reviewer", "stack_reviewer", "manual"];
const EDIT = ["read", "edit_in_worktree"];
function grant(over: Record<string, unknown>) {
  return {
    id: "gr_1", repo: "app", roles: ROLES, kinds: ["bash"], expires_at: null, status: "active",
    reason: "", created_by: "operator", created_at: "2026-10-08T00:00:00+00:00", decided_at: null,
    source: "db", text: "Bash for every role on app", ...over,
  };
}
const list = (active: unknown[], proposed: unknown[] = []) => ({
  active, proposed, roles: ROLES, kinds: [], repos: ["app"],
});
const created = json({ grant: grant({ id: "gr_new" }), answered_questions: [] }, 201);

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

test("switching revokes every active grant first, in order, then creates the preset; a proposal is untouched", async () => {
  const order: string[] = [];
  const calls = mockApi({
    "GET /api/grants": () =>
      json(list([grant({ id: "a" }), grant({ id: "b", kinds: ["read"] })], [grant({ id: "p", status: "proposed" })])),
    "DELETE /api/grants/a": async () => {
      await new Promise((r) => setTimeout(r, 20));
      order.push("del a");
      return json(grant({ id: "a", status: "revoked" }));
    },
    "DELETE /api/grants/b": () => {
      order.push("del b");
      return json(grant({ id: "b", status: "revoked" }));
    },
    "POST /api/grants": () => {
      order.push("post");
      return created;
    },
  });
  renderPage(<PresetPicker repo="app" />);
  fireEvent.click(await screen.findByRole("radio", { name: /Edit freely in their own copy/ }));
  await waitFor(() => expect(order).toEqual(["del a", "del b", "post"]));
  const writes = calls.filter((c) => c.method !== "GET");
  expect(writes.map((c) => `${c.method} ${c.path}`)).toEqual([
    "DELETE /api/grants/a", "DELETE /api/grants/b", "POST /api/grants",
  ]);
  expect(writes[2]?.body).toMatchObject({
    repo: "app", roles: ROLES, kinds: EDIT, reason: "preset: edit",
  });
  // the default duration is one hour
  const exp = Date.parse((writes[2]?.body as { expires_at: string }).expires_at);
  expect(Math.abs(exp - (Date.now() + 3600_000))).toBeLessThan(60_000);
  expect(calls.some((c) => c.path.includes("/p"))).toBe(false);
});

test("Ask me first only revokes", async () => {
  const calls = mockApi({
    "GET /api/grants": () => json(list([grant({ id: "a", kinds: EDIT })])),
    "DELETE /api/grants/a": () => json(grant({ id: "a", status: "revoked" })),
  });
  renderPage(<PresetPicker repo="app" />);
  const edit = await screen.findByRole("radio", { name: /Edit freely/ });
  await waitFor(() => expect(edit).toBeChecked());
  fireEvent.click(screen.getByRole("radio", { name: /Ask me first/ }));
  await waitFor(() => expect(calls.some((c) => c.method === "DELETE")).toBe(true));
  expect(calls.filter((c) => c.method !== "GET").map((c) => c.method)).toEqual(["DELETE"]);
});

test("on Custom the duration select is disabled and says to pick a preset", async () => {
  mockApi({ "GET /api/grants": () => json(list([grant({ id: "a", kinds: ["bash"] })])) });
  renderPage(<PresetPicker repo="app" />);
  expect(await screen.findByLabelText(/How long for app/)).toBeDisabled();
  expect(screen.getByText("Pick a preset to set a duration")).toBeInTheDocument();
});

// Pair Task 24: the label names where yolo comes from. yolo is on by default
// and repos inherit it, so "set in repos.yaml" was wrong for most repos.
const INHERITED = "switchboard.yaml yolo: true (inherited)";
const OWN = "repos.yaml yolo: true";

test.each([
  [OWN, "Auto (repos.yaml)"],
  [INHERITED, "Auto (default)"],
])("a yolo repo (%s) has a disabled picker that says %s", async (reason, label) => {
  const calls = mockApi({
    "GET /api/grants": () =>
      json(list([grant({ id: "yolo:app", source: "config", kinds: ["*"], roles: ["*"], reason })])),
  });
  renderPage(<PresetPicker repo="app" />);
  expect(await screen.findByText(label)).toBeInTheDocument();
  expect(screen.queryByText(/set in repos\.yaml/)).toBeNull();
  for (const r of screen.getAllByRole("radio")) expect(r).toBeDisabled();
  fireEvent.click(screen.getAllByRole("radio")[1] as HTMLElement);
  expect(calls.filter((c) => c.method !== "GET")).toEqual([]);
});


test("the radio shows what the server holds, and Custom is not selectable", async () => {
  mockApi({ "GET /api/grants": () => json(list([grant({ id: "a", kinds: ["bash"] })])) });
  renderPage(<PresetPicker repo="app" />);
  expect(await screen.findByText("Custom")).toBeInTheDocument();
  for (const r of screen.getAllByRole("radio")) expect(r).not.toBeChecked();
});

test("a second click while a change runs does not apply twice", async () => {
  const calls = mockApi({
    "GET /api/grants": () => json(list([])),
    "POST /api/grants": async () => {
      await new Promise((r) => setTimeout(r, 50));
      return created;
    },
  });
  renderPage(<PresetPicker repo="app" />);
  const run = await screen.findByRole("radio", { name: /Edit and run commands/ });
  fireEvent.click(run);
  fireEvent.click(screen.getByRole("radio", { name: /Edit freely/ }));
  fireEvent.click(run);
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  await new Promise((r) => setTimeout(r, 120));
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(1);
});

test("a failed DELETE stops before the POST and says so", async () => {
  const calls = mockApi({
    "GET /api/grants": () => json(list([grant({ id: "a" })])),
    "DELETE /api/grants/a": () => json({ detail: "boom" }, 409),
    "POST /api/grants": () => created,
  });
  renderPage(<PresetPicker repo="app" />);
  fireEvent.click(await screen.findByRole("radio", { name: /Edit freely/ }));
  expect(await screen.findByRole("alert")).toHaveTextContent(/boom/);
  expect(calls.some((c) => c.method === "POST")).toBe(false);
});

test("a failed POST after the revokes says so and re-reads the grants", async () => {
  const calls = mockApi({
    "GET /api/grants": () => json(list([grant({ id: "a" })])),
    "DELETE /api/grants/a": () => json(grant({ id: "a", status: "revoked" })),
    "POST /api/grants": () => json({ detail: "nope" }, 422),
  });
  renderPage(<PresetPicker repo="app" />);
  fireEvent.click(await screen.findByRole("radio", { name: /Edit freely/ }));
  expect(await screen.findByRole("alert")).toHaveTextContent(/nope/);
  await waitFor(() => expect(calls.filter((c) => c.method === "GET").length).toBeGreaterThan(2));
});

test("a grant that expires mid-view falls back to Ask me first and its chip goes", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval", "Date"] });
  vi.setSystemTime(new Date("2026-10-08T12:00:00Z"));
  // repolish final fix (C-m1): the server drops the grant at its expiry; the
  // picker refetches and follows the server, never its own clock
  const ends = Date.parse("2026-10-08T12:01:30Z");
  mockApi({
    "GET /api/grants": () =>
      json(list(Date.now() < ends ? [grant({ id: "a", kinds: EDIT, expires_at: "2026-10-08T12:01:30Z" })] : [])),
  });
  // end repolish final fix
  renderPage(<PresetPicker repo="app" />);
  expect(await screen.findByText(/1 min left/)).toBeInTheDocument();
  expect(screen.getByRole("radio", { name: /Edit freely/ })).toBeChecked();
  await act(async () => {
    vi.advanceTimersByTime(60_000);
  });
  expect(screen.getByText(/expiring/)).toBeInTheDocument();
  await act(async () => {
    vi.advanceTimersByTime(60_000);
  });
  await waitFor(() => expect(screen.queryByText(/expiring|min left/)).toBeNull()); // repolish final fix (C-m1)
  expect(screen.getByRole("radio", { name: /Ask me first/ })).toBeChecked();
});

test("the chip names the kinds in words and Revoke deletes the grant", async () => {
  const calls = mockApi({
    "GET /api/grants": () => json(list([grant({ id: "a", kinds: EDIT, expires_at: "2099-01-01T00:00:00Z" })])),
    "DELETE /api/grants/a": () => json(grant({ id: "a", status: "revoked" })),
  });
  renderPage(<PresetPicker repo="app" />);
  const revoke = await screen.findByRole("button", { name: /^Revoke/ });
  expect(screen.getByText(/Read files, edit files/)).toBeInTheDocument();
  fireEvent.click(revoke);
  await waitFor(() => expect(calls).toContainEqual({ method: "DELETE", path: "/api/grants/a", body: undefined }));
});
