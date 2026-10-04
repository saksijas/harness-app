/*
 * Personas page: list (active, and archived on request), create, edit,
 * archive and restore. The server is the authority on validity; the form
 * only refuses to offer combinations the server would reject.
 *
 * Failure modes:
 * 1. A server-rejected value (422) closes the form or loses the input, or
 *    its message is shown far away from the field it is about (or with
 *    pydantic's "Value error, " noise).
 * 2. A name clash (409) is shown as a generic failure instead of on Name.
 * 3. A runtime switch leaves a stale plugin, account or `max` effort in the
 *    payload (the server answers 422 for each).
 * 4. A role switch leaves a capability the role does not allow (plan with
 *    build, build with read_only).
 * 5. Archiving a persona and still seeing it in the active list; restoring
 *    is impossible because archived personas are never shown.
 * 6. "Show archived" is ignored (the list is not refetched with
 *    include_archived=true).
 * 7. A persona lists a plugin the operator no longer provides, or an
 *    account that is gone or belongs to the other provider: it is invisible
 *    in the form and so can never be unticked (every save then fails).
 * 8. The account list offers accounts of the wrong provider.
 * 9. Instructions (long, private role text) leak into the list.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import type { Persona } from "../api/types";
import { persona } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { Personas } from "./Personas";

const ACCOUNTS = {
  max_concurrent_runs: 2,
  active_runs: 0,
  accounts: [
    { alias: "claude-a", provider: "claude", max_runs: 1, cooldown_until: null, usable: true, active_runs: 0 },
    { alias: "codex-a", provider: "codex", max_runs: 1, cooldown_until: null, usable: true, active_runs: 0 },
  ],
};

function routes(extra: Parameters<typeof mockApi>[0] = {}) {
  return mockApi({
    "GET /api/personas": () =>
      json([
        persona(),
        persona({
          id: "p_2", name: "Reviewer", role: "review", runtime: "codex", effort: null,
          preset: false, available: false,
          unavailable_reason: "no account configured for runtime 'codex'",
          warnings: ["plugin 'old' is not available"],
        }),
      ]),
    "GET /api/plugins": () => json([{ name: "superpowers", usable: true, problems: [] }]),
    "GET /api/accounts": () => json(ACCOUNTS),
    ...extra,
  });
}

const open = () => renderPage(<Personas />, { path: "/personas", route: "/personas" });

function card(name: string): HTMLElement {
  const item = screen.getByRole("heading", { name: new RegExp(`^${name}`) }).closest("li");
  if (!item) throw new Error(`no card for ${name}`);
  return item;
}

test("lists personas with role, runtime, capability and why one is unavailable", async () => {
  routes();
  open();
  await screen.findByRole("heading", { name: /^Planner/ });
  const planner = card("Planner");
  expect(within(planner).getByText("preset")).toBeInTheDocument();
  expect(within(planner).getByText("read_only")).toBeInTheDocument();
  expect(within(planner).getByText("runtime default")).toBeInTheDocument();
  expect(within(planner).getByText("available")).toBeInTheDocument();
  const reviewer = card("Reviewer");
  expect(within(reviewer).queryByText("preset")).not.toBeInTheDocument();
  expect(within(reviewer).getByText("no account configured for runtime 'codex'")).toBeInTheDocument();
  expect(within(reviewer).getByText("plugin 'old' is not available")).toBeInTheDocument();
  // Instructions stay in the form.
  expect(screen.queryByText("You are the Planner.")).not.toBeInTheDocument();
});

test("creating a persona sends the strict payload and closes the form", async () => {
  const calls = routes({ "POST /api/personas": () => json(persona({ id: "p_9", name: "Spiker" }), 201) });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "New persona" }));
  await userEvent.type(screen.getByLabelText("Name"), "  Spiker ");
  await userEvent.selectOptions(screen.getByLabelText("Role"), "plan");
  expect(screen.getByLabelText("Capability")).toHaveValue("read_only");
  expect(screen.getByLabelText("Capability")).toBeDisabled();
  await userEvent.type(screen.getByLabelText("Instructions"), "Be careful.");
  await userEvent.type(screen.getByLabelText("Skills (one per line)"), "a:b{Enter}{Enter} c ");
  await userEvent.click(await screen.findByLabelText("superpowers"));
  await userEvent.click(screen.getByRole("button", { name: "Save persona" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  expect(calls.find((c) => c.method === "POST")?.body).toEqual({
    name: "Spiker", description: "", role: "plan", runtime: "claude", model: null, effort: null,
    instructions: "Be careful.", skills: ["a:b", "c"], plugins: ["superpowers"],
    capability: "read_only", preferred_accounts: [],
  });
  await waitFor(() => expect(screen.queryByRole("button", { name: "Save persona" })).not.toBeInTheDocument());
  expect(screen.getByRole("button", { name: "New persona" })).toBeInTheDocument();
});

test("a field rejection is shown next to its field and the form stays open", async () => {
  routes({
    "POST /api/personas": () =>
      json({
        detail: [
          { loc: ["body", "skills"], msg: "Value error, skill 'all' must be one exact skill name", type: "value_error" },
          { loc: ["body"], msg: "account 'gone' is not configured", type: "value_error" },
        ],
      }, 422),
  });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "New persona" }));
  await userEvent.type(screen.getByLabelText("Name"), "X");
  await userEvent.type(screen.getByLabelText("Skills (one per line)"), "all");
  await userEvent.click(screen.getByRole("button", { name: "Save persona" }));
  const skills = screen.getByLabelText("Skills (one per line)");
  await waitFor(() =>
    expect(skills).toHaveAccessibleDescription("skill 'all' must be one exact skill name"),
  );
  expect(skills).toHaveAttribute("aria-invalid", "true");
  expect(screen.getByLabelText("Name")).not.toHaveAttribute("aria-invalid", "true");
  // Errors without a field go in the summary next to the button.
  const alert = screen.getByRole("alert");
  expect(alert).toHaveTextContent("account 'gone' is not configured");
  expect(alert).not.toHaveTextContent("Value error");
  // Nothing was lost.
  expect(screen.getByLabelText("Name")).toHaveValue("X");
  expect(skills).toHaveValue("all");
  expect(screen.getByRole("button", { name: "Save persona" })).toBeInTheDocument();
});

test("a name clash is shown on the name field", async () => {
  routes({ "POST /api/personas": () => json({ detail: "a persona named 'Planner' exists" }, 409) });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "New persona" }));
  await userEvent.type(screen.getByLabelText("Name"), "Planner");
  await userEvent.click(screen.getByRole("button", { name: "Save persona" }));
  await waitFor(() =>
    expect(screen.getByLabelText("Name")).toHaveAccessibleDescription("a persona named 'Planner' exists"),
  );
  expect(screen.getByRole("alert")).toHaveTextContent("Fix the highlighted fields");
});

test("build forces build capability, qa lets the operator choose", async () => {
  const calls = routes({ "POST /api/personas": () => json(persona(), 201) });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "New persona" }));
  await userEvent.type(screen.getByLabelText("Name"), "Q");
  expect(screen.getByLabelText("Capability")).toHaveValue("build");
  expect(screen.getByLabelText("Capability")).toBeDisabled();
  await userEvent.selectOptions(screen.getByLabelText("Role"), "qa");
  expect(screen.getByLabelText("Capability")).toBeEnabled();
  await userEvent.selectOptions(screen.getByLabelText("Capability"), "read_only");
  await userEvent.selectOptions(screen.getByLabelText("Role"), "build");
  expect(screen.getByLabelText("Capability")).toHaveValue("build");
  await userEvent.click(screen.getByRole("button", { name: "Save persona" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  expect(calls.find((c) => c.method === "POST")?.body).toMatchObject({ role: "build", capability: "build" });
});

test("switching to codex hides plugins, drops max effort and lists only codex accounts", async () => {
  const calls = routes({ "POST /api/personas": () => json(persona(), 201) });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "New persona" }));
  await userEvent.type(screen.getByLabelText("Name"), "C");
  await userEvent.click(await screen.findByLabelText("superpowers"));
  await userEvent.click(await screen.findByLabelText("claude-a"));
  expect(screen.queryByLabelText("codex-a")).not.toBeInTheDocument();
  await userEvent.selectOptions(screen.getByLabelText("Effort"), "max");
  await userEvent.selectOptions(screen.getByLabelText("Runtime"), "codex");
  expect(screen.queryByLabelText("superpowers")).not.toBeInTheDocument();
  expect(screen.queryByLabelText("claude-a")).not.toBeInTheDocument();
  expect(screen.getByLabelText("codex-a")).not.toBeChecked();
  expect(screen.queryByRole("option", { name: "max" })).not.toBeInTheDocument();
  expect(screen.getByLabelText("Effort")).toHaveValue("");
  await userEvent.click(screen.getByRole("button", { name: "Save persona" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  expect(calls.find((c) => c.method === "POST")?.body).toMatchObject({
    runtime: "codex", plugins: [], preferred_accounts: [], effort: null,
  });
});

test("editing prefills the form and patches; cancel keeps the list", async () => {
  const calls = routes({
    "PATCH /api/personas/p_1": () => json(persona({ name: "Planner 2" })),
  });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "Edit Planner" }));
  expect(screen.getByLabelText("Name")).toHaveValue("Planner");
  expect(screen.getByLabelText("Instructions")).toHaveValue("You are the Planner.");
  expect(screen.getByLabelText("Effort")).toHaveValue("high");
  expect(screen.getByLabelText("Model")).toHaveValue("");
  await userEvent.clear(screen.getByLabelText("Name"));
  await userEvent.type(screen.getByLabelText("Name"), "Planner 2");
  await userEvent.click(screen.getByRole("button", { name: "Save persona" }));
  await waitFor(() => expect(calls.some((c) => c.method === "PATCH")).toBe(true));
  expect(calls.find((c) => c.method === "PATCH")?.body).toEqual({
    name: "Planner 2", description: "Plans", role: "plan", runtime: "claude", model: null,
    effort: "high", instructions: "You are the Planner.", skills: [], plugins: [],
    capability: "read_only", preferred_accounts: [],
  });
  await waitFor(() => expect(screen.queryByRole("button", { name: "Save persona" })).not.toBeInTheDocument());
  await userEvent.click(await screen.findByRole("button", { name: "Edit Reviewer" }));
  await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(await screen.findByRole("button", { name: "Edit Reviewer" })).toBeInTheDocument();
  expect(calls.filter((c) => c.method === "PATCH")).toHaveLength(1);
});

test("archive hides the persona; show archived lists it with Restore", async () => {
  let rows: Persona[] = [persona(), persona({ id: "p_2", name: "Builder", role: "build", capability: "build" })];
  const calls = routes({
    "GET /api/personas": (_body, url) =>
      json(url.searchParams.get("include_archived") === "true" ? rows : rows.filter((p) => !p.archived)),
    "PATCH /api/personas/p_1": (body) => {
      rows = rows.map((p) => (p.id === "p_1" ? { ...p, ...(body as Partial<Persona>) } : p));
      return json(rows[0]);
    },
  });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "Archive Planner" }));
  await waitFor(() => expect(screen.queryByRole("heading", { name: /^Planner/ })).not.toBeInTheDocument());
  expect(calls.find((c) => c.method === "PATCH")?.body).toEqual({ archived: true });
  expect(screen.getByRole("heading", { name: /^Builder/ })).toBeInTheDocument();
  await userEvent.click(screen.getByLabelText("Show archived"));
  await waitFor(() => expect(calls.some((c) => c.path.includes("include_archived=true"))).toBe(true));
  await screen.findByRole("heading", { name: /^Planner/ });
  expect(within(card("Planner")).getByText("archived")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Restore Planner" }));
  await waitFor(() => expect(calls.filter((c) => c.method === "PATCH")).toHaveLength(2));
  expect(calls.filter((c) => c.method === "PATCH")[1]?.body).toEqual({ archived: false });
  expect(await screen.findByRole("button", { name: "Archive Planner" })).toBeInTheDocument();
});

test("a plugin or account the persona lists but the operator no longer has can be unticked", async () => {
  const calls = routes({
    "GET /api/personas": () =>
      json([persona({ plugins: ["ghost"], preferred_accounts: ["codex-a", "gone"] })]),
    "GET /api/plugins": () =>
      json([
        { name: "superpowers", usable: true, problems: [] },
        { name: "hooked", usable: false, problems: ["contains hooks/"] },
      ]),
    "PATCH /api/personas/p_1": () => json(persona()),
  });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "Edit Planner" }));
  await screen.findByLabelText("superpowers");
  // An unusable plugin is never offered.
  expect(screen.queryByLabelText(/hooked/)).not.toBeInTheDocument();
  const ghost = screen.getByLabelText(/ghost/);
  expect(ghost).toBeChecked();
  await userEvent.click(ghost);
  expect(ghost).not.toBeChecked();
  // codex-a is a codex account on a claude persona; gone is not configured.
  await userEvent.click(screen.getByLabelText(/codex-a/));
  await userEvent.click(screen.getByLabelText(/gone/));
  expect(screen.getByLabelText("claude-a")).not.toBeChecked();
  await userEvent.click(screen.getByRole("button", { name: "Save persona" }));
  await waitFor(() => expect(calls.some((c) => c.method === "PATCH")).toBe(true));
  expect(calls.find((c) => c.method === "PATCH")?.body).toMatchObject({
    plugins: [], preferred_accounts: [],
  });
});

test("a failing list is an alert, not a blank page", async () => {
  routes({ "GET /api/personas": () => json({ detail: "database is locked" }, 500) });
  open();
  expect(await screen.findByRole("alert")).toHaveTextContent("database is locked");
  expect(screen.getByRole("button", { name: "New persona" })).toBeInTheDocument();
});

test("a plugin or account rejection marks the checkboxes invalid, not the fieldset", async () => {
  routes({
    "POST /api/personas": () =>
      json({
        detail: [
          { loc: ["body", "plugins"], msg: "Value error, plugin 'superpowers' is broken", type: "value_error" },
          { loc: ["body", "preferred_accounts"], msg: "Value error, account 'claude-a' is busy", type: "value_error" },
        ],
      }, 422),
  });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "New persona" }));
  await userEvent.type(screen.getByLabelText("Name"), "X");
  await userEvent.click(await screen.findByLabelText("superpowers"));
  await userEvent.click(await screen.findByLabelText("claude-a"));
  await userEvent.click(screen.getByRole("button", { name: "Save persona" }));
  for (const [legend, message] of [
    ["Plugins", "plugin 'superpowers' is broken"],
    ["Preferred accounts", "account 'claude-a' is busy"],
  ]) {
    const group = screen.getByRole("group", { name: legend });
    await waitFor(() => expect(group).toHaveAccessibleDescription(message));
    // aria-invalid is not allowed on a fieldset (role group); it goes on the controls.
    expect(group).not.toHaveAttribute("aria-invalid");
    const boxes = within(group).getAllByRole("checkbox");
    expect(boxes.length).toBeGreaterThan(0);
    for (const box of boxes) expect(box).toHaveAttribute("aria-invalid", "true");
  }
  expect(screen.getByLabelText("Name")).not.toHaveAttribute("aria-invalid", "true");
});
