/*
 * yolo mode failure modes for Settings' "Permission grants" card (written first):
 * 1. A grant in force is not listed, or a stored one has no Revoke.
 * 2. A repos.yaml yolo grant offers Revoke (the API refuses it): it must say
 *    to set yolo: false instead.
 * 3. A proposal's three buttons are missing, or send the wrong choice.
 * 4. "+ Grant" sends nothing picked as an empty list (the API refuses): it
 *    must send ["*"].
 * 5. A server without /api/grants shows an error.
 */
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { expect, test } from "vitest";
import { json, mockApi, renderPage } from "../test/utils";
import { PermissionGrants } from "./PermissionGrants";

function grant(over: Record<string, unknown>) {
  return {
    id: "gr_1", repo: "app", roles: ["planner"], kinds: ["bash"], expires_at: null,
    status: "active", reason: "", created_by: "operator", created_at: "2026-10-07T00:00:00+00:00",
    decided_at: null, source: "db", text: "Bash for Planner runs on app", ...over,
  };
}

const LIST = {
  active: [
    grant({ id: "yolo:web", repo: "web", source: "config", text: "every request for all runs on web" }),
    grant({}),
  ],
  proposed: [grant({ id: "gr_2", status: "proposed", reason: "the user asked" })],
  roles: ["planner", "builder", "reviewer", "stack_reviewer", "manual"],
  kinds: ["bash", "edit_in_worktree", "read", "other_tool"],
  repos: ["app", "web"],
};

test("lists grants with Revoke, config grants without, and proposals with three buttons", async () => {
  const calls = mockApi({
    "GET /api/grants": () => json(LIST),
    "DELETE /api/grants/gr_1": () => json(grant({ status: "revoked" })),
    "POST /api/grants/gr_2/answer": () => json({ grant: grant({ id: "gr_2" }), answered_questions: [] }),
  });
  renderPage(<PermissionGrants />);
  const active = await screen.findByRole("list", { name: /active grants/i });
  const [first, second] = within(active).getAllByRole("listitem") as [HTMLElement, HTMLElement];
  expect(first.textContent).toContain("yolo: true");
  expect(within(first).queryByRole("button")).toBeNull();
  fireEvent.click(within(second).getByRole("button", { name: /revoke bash for planner/i }));
  const proposed = screen.getByRole("list", { name: /proposed grants/i });
  expect(proposed.textContent).toContain("Allow Bash for Planner runs on app without asking?");
  const buttons = within(proposed).getAllByRole("button").map((b) => b.textContent);
  expect(buttons).toEqual(["Grant", "Grant for 1 hour", "No"]);
  fireEvent.click(within(proposed).getByRole("button", { name: "Grant for 1 hour" }));
  await waitFor(() => expect(calls.filter((c) => c.method !== "GET")).toHaveLength(2));
  expect(calls).toContainEqual({ method: "DELETE", path: "/api/grants/gr_1", body: undefined });
  expect(calls).toContainEqual({ method: "POST", path: "/api/grants/gr_2/answer", body: { choice: "hour" } });
});

test("an inherited yolo grant says it is the default, not repos.yaml (Pair Task 24)", async () => {
  mockApi({
    "GET /api/grants": () =>
      json({
        ...LIST,
        active: [
          grant({
            id: "yolo:web", repo: "web", source: "config", text: "every request for all runs on web",
            reason: "switchboard.yaml yolo: true (inherited)",
          }),
        ],
        proposed: [],
      }),
  });
  renderPage(<PermissionGrants />);
  const active = await screen.findByRole("list", { name: /active grants/i });
  expect(active.textContent).toContain("on by default");
  expect(active.textContent).not.toContain("repos.yaml yolo: true");
  expect(within(active).queryByRole("button")).toBeNull();
});

test("+ Grant sends * for nothing picked", async () => {
  const calls = mockApi({
    "GET /api/grants": () => json({ ...LIST, active: [], proposed: [] }),
    "POST /api/grants": () => json({ grant: grant({}), answered_questions: [] }, 201),
  });
  renderPage(<PermissionGrants />);
  const form = await screen.findByRole("form", { name: /new grant/i });
  fireEvent.change(within(form).getByRole("combobox"), { target: { value: "app" } });
  fireEvent.click(within(form).getByRole("checkbox", { name: "Run any command" }));
  fireEvent.click(within(form).getByRole("button", { name: /\+ grant/i }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  const post = calls.find((c) => c.method === "POST");
  expect(post?.body).toEqual({ repo: "app", roles: ["*"], kinds: ["bash"], expires_at: null, reason: "" });
});

test("a server without /api/grants shows nothing", async () => {
  const calls = mockApi({});
  renderPage(<PermissionGrants />);
  await waitFor(() => expect(calls).toHaveLength(1));
  await waitFor(() => expect(screen.queryByText(/permission grants/i)).toBeNull());
  expect(screen.queryByRole("alert")).toBeNull();
});

/*
 * fullaccess failure modes (written first):
 * 1. The Full access list is missing, or not above the grants.
 * 2. A repo shows on when it is off (or the reverse), or without where its
 *    value comes from (repos.yaml, inherited from switchboard.yaml, or a
 *    server that ignores it).
 * 3. A daemon without full_access in /api/grants shows an empty or broken
 *    list instead of nothing.
 */
test("the Full access list shows each repo on or off and where it comes from", async () => {
  mockApi({
    "GET /api/grants": () =>
      json({
        ...LIST,
        full_access: [
          { repo: "app", on: true, source: "inherited" },
          { repo: "web", on: false, source: "repo" },
          { repo: "lib", on: true, source: "repo" },
        ],
      }),
  });
  renderPage(<PermissionGrants />);
  const list = await screen.findByRole("list", { name: /full access/i });
  const rows = within(list).getAllByRole("listitem").map((li) => li.textContent);
  expect(rows).toEqual([
    "app: on (inherited from switchboard.yaml)",
    "web: off (set in repos.yaml)",
    "lib: on (set in repos.yaml)",
  ]);
  const active = screen.getByRole("list", { name: /active grants/i });
  expect(list.compareDocumentPosition(active) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

test("a server's full access says it is ignored; an older daemon shows no list", async () => {
  mockApi({
    "GET /api/grants": () =>
      json({ ...LIST, full_access: [{ repo: "app", on: false, source: "server" }] }),
  });
  const { unmount } = renderPage(<PermissionGrants />);
  const list = await screen.findByRole("list", { name: /full access/i });
  expect(list.textContent).toBe("app: off (ignored in server mode)");
  unmount();
  mockApi({ "GET /api/grants": () => json(LIST) });
  renderPage(<PermissionGrants />);
  await screen.findByRole("list", { name: /active grants/i });
  expect(screen.queryByRole("list", { name: /full access/i })).toBeNull();
});

/*
 * skip permissions failure modes (written first):
 * 1. The Skip permissions list is missing, or not below Full access.
 * 2. Rows reordered (the orchestrator must come first, then each repo in
 *    the API's order), a repo shown on when it is off, or without where its
 *    value comes from (switchboard.yaml, repos.yaml, inherited).
 * 3. A daemon without skip_permissions in /api/grants shows a broken list.
 */
test("the Skip permissions list shows the orchestrator, then each repo, below Full access", async () => {
  mockApi({
    "GET /api/grants": () =>
      json({
        ...LIST,
        full_access: [{ repo: "app", on: true, source: "inherited" }],
        skip_permissions: [
          { target: "orchestrator", on: true, source: "global" },
          { target: "app", on: true, source: "inherited" },
          { target: "lib", on: false, source: "repo" },
          { target: "web", on: true, source: "repo" },
        ],
      }),
  });
  renderPage(<PermissionGrants />);
  const list = await screen.findByRole("list", { name: /skip permissions/i });
  const rows = within(list).getAllByRole("listitem").map((li) => li.textContent);
  expect(rows).toEqual([
    "orchestrator: on (switchboard.yaml)",
    "app: on (inherited from switchboard.yaml)",
    "lib: off (set in repos.yaml)",
    "web: on (set in repos.yaml)",
  ]);
  expect(screen.getByText(/--dangerously-skip-permissions/)).toBeTruthy();
  const full = screen.getByRole("list", { name: /full access/i });
  expect(full.compareDocumentPosition(list) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  const active = screen.getByRole("list", { name: /active grants/i });
  expect(list.compareDocumentPosition(active) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

test("an older daemon without skip_permissions shows no Skip permissions list", async () => {
  mockApi({ "GET /api/grants": () => json(LIST) });
  renderPage(<PermissionGrants />);
  await screen.findByRole("list", { name: /active grants/i });
  expect(screen.queryByRole("list", { name: /skip permissions/i })).toBeNull();
});
