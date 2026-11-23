/*
 * Failure modes for mode and persona (written before the code):
 * 1. A persona chosen for one mode survives a mode change and the server
 *    refuses it (422 "role").
 * 2. The form sends runtime "claude" next to a Codex persona (422 "runs on
 *    codex, not claude"): the runtime must follow the persona, so the form
 *    never sends one.
 * 3. A read-only mode whose personas are all archived submits and fails
 *    with a 422 the operator did not expect: say so and disable submit.
 * 4. An older /api/repos payload without `roles` crashes the page.
 * 5. An unavailable persona can be chosen, or is hidden without a reason.
 * 6. Personas fail to load and the page blocks or silently pretends a
 *    choice was made: the mode's default is used and the page says so.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { linearStatus, persona, task } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { MODE_CHOICES, NewTask } from "./NewTask";

// P2e Task 5: the modes are a segmented choice (radios) in plain words.
const LABEL = Object.fromEntries(MODE_CHOICES.map((m) => [m.value, m.label]));
const chooseMode = (value: string) => userEvent.click(screen.getByRole("radio", { name: LABEL[value] }));

test("creates a task in the chosen mode and opens it", async () => {
  const calls = mockApi({
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
    "GET /api/personas": () => json([]),
    "POST /api/tasks": () => json(task({ id: "t_new", status: "queued" }), 201),
  });
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
  await chooseMode("code"); // P2e Task 5: Deliver is the default now
  await screen.findByRole("option", { name: "app (main)" });
  await userEvent.type(screen.getByLabelText("Title"), "Add a changelog");
  await userEvent.type(screen.getByLabelText("What should the agent do?"), "Keep a Changelog");
  await userEvent.click(screen.getByRole("button", { name: "Add to queue" }));
  await waitFor(() =>
    expect(screen.getByTestId("location")).toHaveTextContent("/tasks/t_new"),
  );
  expect(calls.find((c) => c.method === "POST")?.body).toEqual({
    title: "Add a changelog",
    repo: "app",
    body: "Keep a Changelog",
    mode: "code",
    start: false,
    queue: true,
  });
});

test("server validation errors are shown", async () => {
  mockApi({
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
    "GET /api/personas": () => json([]),
    "POST /api/tasks": () => json({ detail: "no account configured for runtime 'claude'" }, 422),
  });
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
  await screen.findByRole("option", { name: "app (main)" });
  await userEvent.type(screen.getByLabelText("Title"), "X");
  await userEvent.click(screen.getByRole("button", { name: "Start now" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("no account configured");
});

test("start and draft send exactly one mode, for the chosen repository", async () => {
  const calls = mockApi({
    "GET /api/repos": () =>
      json([
        { alias: "app", default_branch: "main" },
        { alias: "docs", default_branch: "trunk" },
      ]),
    "GET /api/personas": () => json([]),
    "POST /api/tasks": () => json(task({ id: "t_new" }), 201),
  });
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
  await screen.findByRole("option", { name: "docs (trunk)" });
  await userEvent.type(screen.getByLabelText("Title"), "Later");
  await userEvent.selectOptions(screen.getByLabelText("Repository"), "docs");
  await userEvent.click(screen.getByRole("button", { name: "Save as draft" }));
  await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/tasks/t_new"));
  expect(calls.find((c) => c.method === "POST")?.body).toMatchObject({
    repo: "docs",
    start: false,
    queue: false,
  });
});

test("start now sends start without queue", async () => {
  const calls = mockApi({
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
    "GET /api/personas": () => json([]),
    "POST /api/tasks": () => json(task({ id: "t_new", status: "active" }), 201),
  });
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
  await screen.findByRole("option", { name: "app (main)" });
  await userEvent.type(screen.getByLabelText("Title"), "Now");
  await userEvent.click(screen.getByRole("button", { name: "Start now" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  expect(calls.find((c) => c.method === "POST")?.body).toMatchObject({ start: true, queue: false });
});

test("without a title nothing can be sent", async () => {
  const calls = mockApi({
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
    "GET /api/personas": () => json([]),
  });
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
  await chooseMode("code"); // P2e Task 5: Deliver is the default now
  await screen.findByRole("option", { name: "app (main)" });
  for (const name of ["Start now", "Add to queue", "Save as draft"]) {
    expect(screen.getByRole("button", { name })).toBeDisabled();
  }
  await userEvent.type(screen.getByLabelText("Title"), "   ");
  expect(screen.getByRole("button", { name: "Start now" })).toBeDisabled();
  expect(calls.some((c) => c.method === "POST")).toBe(false);
});

test("the body is bounded and a missing repository list is explained", async () => {
  mockApi({ "GET /api/repos": () => json([]), "GET /api/personas": () => json([]) });
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
  expect(await screen.findByText("No repositories configured.")).toBeInTheDocument();
  expect(screen.getByLabelText("What should the agent do?")).toHaveAttribute("maxLength", "32000");
  await userEvent.type(screen.getByLabelText("Title"), "X");
  expect(screen.getByRole("button", { name: "Start now" })).toBeDisabled();
});

const PERSONAS = [
  persona({ id: "p_plan", name: "Planner", role: "plan" }),
  persona({ id: "p_build", name: "Builder", role: "build", capability: "build" }),
  persona({ id: "p_codex", name: "Codex Builder", role: "build", runtime: "codex", capability: "build" }),
  persona({ id: "p_old", name: "Old Planner", role: "plan", archived: true }),
  persona({ id: "p_rev", name: "Reviewer", role: "review", runtime: "codex", available: false,
    unavailable_reason: "no account configured for runtime 'codex'" }),
];
const REPOS = [{ alias: "app", default_branch: "main", roles: { plan: "platform-spec" }, allow_mcp: false }];

function setup(extra: Parameters<typeof mockApi>[0] = {}) {
  return mockApi({
    "GET /api/repos": () => json(REPOS),
    "GET /api/personas": () => json(PERSONAS),
    "POST /api/tasks": () => json(task({ id: "t_new" }), 201),
    ...extra,
  });
}
const open = () => renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
const posted = (calls: ReturnType<typeof mockApi>) =>
  calls.find((c) => c.method === "POST")?.body as Record<string, unknown>;

test("mode filters the persona choices and plan sends mode and persona_id, never runtime", async () => {
  const calls = setup();
  open();
  await chooseMode("code"); // P2e Task 5: Deliver is the default now
  await screen.findByRole("option", { name: "app (main)" });
  expect(await screen.findByRole("option", { name: "Builder (claude)" })).toBeInTheDocument();
  expect(screen.queryByRole("option", { name: "Planner (claude)" })).not.toBeInTheDocument();
  await chooseMode("plan");
  expect(screen.queryByRole("option", { name: "Builder (claude)" })).not.toBeInTheDocument();
  expect(screen.queryByRole("option", { name: /Old Planner/ })).not.toBeInTheDocument();
  await userEvent.selectOptions(screen.getByLabelText("Persona"), "p_plan");
  await userEvent.type(screen.getByLabelText("Title"), "Plan the export");
  await userEvent.click(screen.getByRole("button", { name: "Save as draft" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  const body = posted(calls);
  expect(body).toMatchObject({ mode: "plan", persona_id: "p_plan", start: false, queue: false });
  expect("runtime" in body).toBe(false);
});

test("a codex persona is sent without a runtime, so the server derives codex", async () => {
  const calls = setup();
  open();
  await chooseMode("code"); // P2e Task 5: Deliver is the default now
  await screen.findByRole("option", { name: "Codex Builder (codex)" });
  await userEvent.selectOptions(screen.getByLabelText("Persona"), "p_codex");
  await userEvent.type(screen.getByLabelText("Title"), "T");
  await userEvent.click(screen.getByRole("button", { name: "Start now" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  const body = posted(calls);
  expect(body).toMatchObject({ mode: "code", persona_id: "p_codex", start: true });
  expect("runtime" in body).toBe(false);
});

test("changing the mode drops a persona that no longer fits", async () => {
  const calls = setup();
  open();
  await chooseMode("code"); // P2e Task 5: Deliver is the default now
  await screen.findByRole("option", { name: "Builder (claude)" });
  await userEvent.selectOptions(screen.getByLabelText("Persona"), "p_build");
  await chooseMode("plan");
  expect(screen.getByLabelText("Persona")).toHaveValue("");
  await userEvent.type(screen.getByLabelText("Title"), "T");
  await userEvent.click(screen.getByRole("button", { name: "Save as draft" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  expect("persona_id" in posted(calls)).toBe(false);
});

test("unavailable personas are disabled with the reason; the repo skill hint is shown", async () => {
  setup();
  open();
  await chooseMode("review");
  const option = await screen.findByRole("option", { name: /Reviewer \(codex\)/ });
  expect(option).toBeDisabled();
  expect(option).toHaveTextContent("unavailable");
  expect(option).toHaveTextContent("no account configured for runtime 'codex'");
  expect(screen.getByText(/Reads a PR and comments/)).toBeInTheDocument();
  await chooseMode("plan");
  expect(await screen.findByText(/maps the plan role to its own skill/)).toHaveTextContent("platform-spec");
});

test("a read-only mode with no persona cannot be submitted", async () => {
  setup({ "GET /api/personas": () => json([persona({ id: "p_build", name: "Builder", role: "build", capability: "build" })]) });
  open();
  await chooseMode("plan");
  await screen.findByRole("option", { name: "app (main)" });
  await userEvent.type(screen.getByLabelText("Title"), "T");
  expect(await screen.findByText(/No persona for this mode/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Start now" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Save as draft" })).toBeDisabled();
});

test("an older repos payload without roles does not break the page", async () => {
  setup({ "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]) });
  open();
  expect(await screen.findByRole("option", { name: "app (main)" })).toBeInTheDocument();
  await chooseMode("plan");
  expect(screen.queryByText(/maps the plan role/)).not.toBeInTheDocument();
});

test("personas that fail to load leave the mode's default and say so", async () => {
  const calls = setup({ "GET /api/personas": () => json({ detail: "boom" }, 500) });
  open();
  await chooseMode("code"); // P2e Task 5: Deliver is the default now
  await screen.findByRole("option", { name: "app (main)" });
  expect(await screen.findByText(/Personas could not be loaded/)).toBeInTheDocument();
  await userEvent.type(screen.getByLabelText("Title"), "T");
  await userEvent.click(screen.getByRole("button", { name: "Add to queue" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  expect(posted(calls)).toEqual({ title: "T", repo: "app", body: "", mode: "code", start: false, queue: true });
});

// Review fixes: the repo skill hint must match what the server will do, a
// picked persona must never fall back silently, and the selects need clean
// accessible names (Playwright's getByLabel("Mode") is a substring match).
const PLAN_CODEX = persona({ id: "p_plan_codex", name: "Codex Planner", role: "plan", runtime: "codex" });
const repoSetup = (foundClaude: boolean, foundCodex: boolean) => () =>
  json({
    alias: "app",
    allow_mcp: false,
    roles: [{ role: "plan", skill: "platform-spec", found_claude: foundClaude, found_codex: foundCodex }],
    setup: {},
  });

test("the repo skill hint says whether the chosen persona's runtime can see the skill", async () => {
  setup({
    "GET /api/personas": () => json([...PERSONAS, PLAN_CODEX]),
    "GET /api/repos/app/setup": repoSetup(true, false),
  });
  open();
  await chooseMode("plan");
  await screen.findByRole("option", { name: "Codex Planner (codex)" });
  // Default: the server picks the persona, so the hint is conditional.
  const hint = () => screen.getByText(/maps the plan role to its own skill/);
  await waitFor(() => expect(hint()).toHaveTextContent(/Claude personas can see it; Codex personas cannot/));
  expect(hint()).not.toHaveTextContent(/is used instead/);
  await userEvent.selectOptions(screen.getByLabelText("Persona"), "p_plan");
  expect(hint()).toHaveTextContent(/it is used instead of the persona's default skills/);
  await userEvent.selectOptions(screen.getByLabelText("Persona"), "p_plan_codex");
  expect(hint()).toHaveTextContent(/Codex cannot see it/);
  expect(hint()).not.toHaveTextContent(/is used instead/);
});

/** Pick Builder, then refetch the personas with Builder archived. */
async function loseThePickedPersona() {
  let personas = [...PERSONAS];
  const calls = setup({ "GET /api/personas": () => json(personas) });
  const { client } = open();
  await chooseMode("code"); // P2e Task 5: Deliver is the default now
  await screen.findByRole("option", { name: "Builder (claude)" });
  await userEvent.selectOptions(screen.getByLabelText("Persona"), "p_build");
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  personas = PERSONAS.map((p) => (p.id === "p_build" ? { ...p, archived: true } : p));
  await client.refetchQueries();
  expect(await screen.findByRole("status")).toHaveTextContent(
    /Builder is no longer available.*default persona for this mode/,
  );
  // The select still shows what was picked, so choosing the default is a change.
  expect(screen.getByLabelText("Persona")).toHaveValue("p_build");
  expect(screen.getByRole("option", { name: "Builder (no longer available)" })).toBeDisabled();
  return calls;
}

test("a picked persona that leaves the list is announced, not dropped silently", async () => {
  const calls = await loseThePickedPersona();
  await userEvent.type(screen.getByLabelText("Title"), "T");
  await userEvent.click(screen.getByRole("button", { name: "Save as draft" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  expect("persona_id" in posted(calls)).toBe(false);
});

test("choosing the default after a persona left clears the notice", async () => {
  await loseThePickedPersona();
  await userEvent.selectOptions(screen.getByLabelText("Persona"), "");
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(screen.getByLabelText("Persona")).toHaveValue("");
});

test("Mode and Persona have exact accessible names, matched by one label each", async () => {
  setup();
  open();
  await chooseMode("code"); // P2e Task 5: Deliver is the default now
  await screen.findByRole("option", { name: "Builder (claude)" });
  expect(screen.getByRole("group", { name: "Mode" })).toBeInTheDocument();
  expect(screen.getByRole("combobox", { name: "Persona" })).toHaveValue("");
  // Each label holds its text only: wrapping the select would pull the option
  // texts ("Default for this mode") into the label Playwright matches against.
  const select = screen.getByRole("combobox", { name: "Persona" }) as HTMLSelectElement;
  expect([...(select.labels ?? [])].map((l) => l.textContent)).toEqual(["Persona"]);
  expect(screen.getAllByLabelText(/persona/i)).toHaveLength(1);
});

// P2e Task 5: Deliver is first and preselected; the modes are a segmented
// choice in plain words.
test("Deliver is first and preselected, and the modes read in plain words", async () => {
  setup();
  open();
  await screen.findByRole("option", { name: "app (main)" });
  const group = screen.getByRole("group", { name: "Mode" });
  const radios = within(group).getAllByRole("radio");
  expect(radios.map((r) => r.closest("label")?.textContent)).toEqual([
    "Plan, build and open a PR", "Just make the change", "Investigate", "Review a PR", "Review a stack",
  ]);
  expect(radios[0]).toBeChecked();
  expect(screen.getByText(/The orchestrator composes it/)).toBeInTheDocument();
  await chooseMode("plan");
  expect(screen.getByRole("radio", { name: "Investigate" })).toBeChecked();
});

// M4 Task 19. Failure modes: (7) Deliver mode sends one persona_id or a
// runtime instead of the three role personas; (8) an unavailable persona is
// preselected; (9) an admission refusal (422 {reason, fix}) shows as
// "Request failed" without its fix; (10) a created-but-not-started delivery
// is reported as a failure, inviting a duplicate create.
const DELIVER_PERSONAS = [
  ...PERSONAS,
  persona({ id: "p_rev2", name: "Claude Reviewer", role: "review", runtime: "claude" }),
];

// 031 Task 14: deliver mode is a composed task: the orchestrator picks its
// agents, so the form names no persona and sends none.
test("deliver mode: no persona picker, and none is sent", async () => {
  const calls = setup({ "GET /api/personas": () => json(DELIVER_PERSONAS) });
  open();
  await chooseMode("deliver");
  await screen.findByRole("option", { name: "app (main)" });
  expect(screen.getByText(/The orchestrator composes it/)).toBeInTheDocument();
  expect(screen.queryByLabelText("Persona")).toBeNull();
  expect(screen.queryByLabelText("Plan persona")).toBeNull();
  expect(screen.queryByRole("button", { name: "Add to queue" })).toBeNull();
  await userEvent.type(screen.getByLabelText("Title"), "Add health");
  await userEvent.click(screen.getByRole("button", { name: "Start now" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  const body = posted(calls);
  expect(body).toMatchObject({ mode: "deliver", start: true, queue: false });
  expect("personas" in body).toBe(false);
  expect("persona_id" in body).toBe(false);
  expect("runtime" in body).toBe(false);
});

test("deliver mode: an admission refusal shows its reason and fix", async () => {
  setup({
    "GET /api/personas": () => json(DELIVER_PERSONAS),
    "POST /api/tasks": () =>
      json(
        {
          detail: {
            reason: "repo app has no github slug",
            fix: "add github: owner/name to repos.yaml",
            message: "repo app has no github slug (fix: add github: owner/name to repos.yaml)",
          },
        },
        422,
      ),
  });
  open();
  await chooseMode("deliver");
  await screen.findByRole("option", { name: "app (main)" });
  await userEvent.type(screen.getByLabelText("Title"), "Add health");
  await userEvent.click(screen.getByRole("button", { name: "Start now" }));
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("repo app has no github slug");
  expect(alert).toHaveTextContent("Fix: add github: owner/name to repos.yaml");
  expect(screen.getByTestId("location")).toHaveTextContent("/tasks/new");
});

test("deliver mode: created but not started says so and links the task", async () => {
  setup({
    "GET /api/personas": () => json(DELIVER_PERSONAS),
    "POST /api/tasks": () =>
      json(
        {
          ...task({ id: "t_new", status: "draft", mode: "deliver" }),
          note: "no capacity",
          refused: { task_id: "t_new", status: "draft", error: "GitHub login check failed", note: "created; do not create it again, use start_run" },
        },
        201,
      ),
  });
  open();
  await chooseMode("deliver");
  await screen.findByRole("option", { name: "app (main)" });
  await userEvent.type(screen.getByLabelText("Title"), "Add health");
  await userEvent.click(screen.getByRole("button", { name: "Start now" }));
  const status = await screen.findByRole("alert");
  expect(status).toHaveTextContent("Created, but not started: GitHub login check failed");
  expect(screen.getByRole("link", { name: "Open the task" })).toHaveAttribute("href", "/tasks/t_new");
});

// P2e final fix: Deliver is the default, so Enter in the title started a delivery.
test("Enter in the title or on a mode choice starts nothing; only the button does", async () => {
  const calls = mockApi({
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
    "GET /api/personas": () => json([]),
    "POST /api/tasks": () => json(task({ id: "t_new", status: "queued" }), 201),
  });
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
  await screen.findByRole("option", { name: "app (main)" });
  await userEvent.type(screen.getByLabelText("Title"), "Add a changelog{Enter}");
  await userEvent.type(screen.getByLabelText("What should the agent do?"), "Keep a Changelog");
  screen.getByLabelText("Title").focus();
  await userEvent.keyboard("{Enter}");
  screen.getAllByRole("radio")[0]!.focus();
  await userEvent.keyboard("{Enter}");
  await new Promise((r) => setTimeout(r, 50));
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
  await userEvent.click(screen.getByRole("button", { name: "Start now" }));
  await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(1));
});

// 082: Check Linear previews the ticket; Start sends that choice, and only
// while the title and text are the ones previewed.
test("Check Linear shows the ticket choice and Start sends it", async () => {
  const calls = mockApi({
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
    "GET /api/personas": () => json([]),
    "GET /api/linear": () => json(linearStatus({ ticket_judge: true })),
    "POST /api/tasks/ticket-preview": () =>
      json({
        state: "judged",
        choice: "ENG-12",
        reason: "the same crash",
        confidence: 0.86,
        ticket: { key: "ENG-12", title: "Login crash", url: "https://linear.app/a/issue/ENG-12" },
        candidates: [],
      }),
    "POST /api/tasks": () => json(task({ id: "t_new" }), 201),
  });
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
  await screen.findByRole("option", { name: "app (main)" });
  await userEvent.type(screen.getByLabelText("Title"), "Fix the login crash");
  await userEvent.click(await screen.findByRole("button", { name: "Check Linear" }));
  expect(await screen.findByRole("status")).toHaveTextContent(
    "Reuses ENG-12 (0.86): the same crash",
  );
  await userEvent.click(screen.getByRole("button", { name: "Start now" }));
  await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/tasks/t_new"));
  const sent = calls.filter((c) => c.method === "POST" && c.path === "/api/tasks");
  expect(sent[0]?.body).toMatchObject({ mode: "deliver", ticket: "ENG-12" });
});

test("an edit after Check Linear drops the previewed choice", async () => {
  const calls = mockApi({
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
    "GET /api/personas": () => json([]),
    "GET /api/linear": () => json(linearStatus({ ticket_judge: true })),
    "POST /api/tasks/ticket-preview": () =>
      json({ state: "no_candidates", choice: "new", reason: "nothing matches", candidates: [] }),
    "POST /api/tasks": () => json(task({ id: "t_new" }), 201),
  });
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
  await screen.findByRole("option", { name: "app (main)" });
  await userEvent.type(screen.getByLabelText("Title"), "Dark mode");
  await userEvent.click(await screen.findByRole("button", { name: "Check Linear" }));
  expect(await screen.findByRole("status")).toHaveTextContent("Creates a new Linear ticket");
  await userEvent.type(screen.getByLabelText("Title"), " toggle");
  expect(screen.queryByRole("status")).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Start now" }));
  await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/tasks/t_new"));
  const sent = calls.filter((c) => c.method === "POST" && c.path === "/api/tasks");
  expect(sent[0]?.body).not.toHaveProperty("ticket");
});

// 082 fix round 1: the judge off (linear.ticket_judge false) adds nothing:
// no button, no preview, no Linear read beyond From Linear's own status
test("with the ticket judge off there is no Check Linear and no extra fetch", async () => {
  const calls = mockApi({
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
    "GET /api/personas": () => json([]),
    "GET /api/linear": () => json(linearStatus({ ticket_judge: false })),
  });
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
  await screen.findByRole("option", { name: "app (main)" });
  await userEvent.type(screen.getByLabelText("Title"), "Fix the login crash");
  await screen.findByRole("heading", { name: "From Linear" }); // the status is in
  expect(screen.queryByRole("button", { name: "Check Linear" })).toBeNull();
  expect(calls.filter((c) => c.path === "/api/linear")).toHaveLength(1);
  expect(calls.some((c) => c.path.startsWith("/api/tasks/ticket-preview"))).toBe(false);
});

// 075d: the check can take a minute, so the button says it is working
test("Check Linear shows it is working until the preview answers", async () => {
  let answer: (r: Response) => void = () => {};
  mockApi({
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
    "GET /api/personas": () => json([]),
    "GET /api/linear": () => json(linearStatus({ ticket_judge: true })),
    "POST /api/tasks/ticket-preview": () => new Promise<Response>((r) => (answer = r)),
  });
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
  await screen.findByRole("option", { name: "app (main)" });
  await userEvent.type(screen.getByLabelText("Title"), "Dark mode");
  const check = await screen.findByRole("button", { name: "Check Linear" });
  await userEvent.click(check);
  await waitFor(() => expect(check).toHaveAttribute("aria-busy", "true"));
  answer(json({ state: "no_candidates", choice: "new", reason: "nothing matches", candidates: [] }));
  expect(await screen.findByRole("status")).toHaveTextContent("Creates a new Linear ticket");
  expect(check).not.toHaveAttribute("aria-busy");
});
// end 082

/*
 * PR form (2026-11-23): "Existing PR" on a Deliver task. Failure modes,
 * written before the code:
 * 1. a PR link pasted in the text is not picked up, so the task plans again;
 * 2. the operator clears the field and the link in the text is sent anyway
 *    (they wanted a new plan that only mentions the PR);
 * 3. an issue link, or a PR link in another mode, is sent as `pr`;
 * 4. the form does not say that no plan is asked.
 */
const PR = "https://github.com/acme/app/pull/42";
const deliverApi = () =>
  mockApi({
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
    "GET /api/personas": () => json([]),
    "GET /api/linear/status": () => json(linearStatus({ on: false })),
    "POST /api/tasks": () => json(task({ id: "t_pr", status: "active" }), 201),
  });
const sent = (calls: ReturnType<typeof mockApi>) => calls.find((c) => c.method === "POST")?.body;

test("a PR link in the text fills Existing PR and is sent, with no plan said", async () => {
  const calls = deliverApi();
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
  await screen.findByRole("option", { name: "app (main)" });
  expect(screen.getByText("Paste a PR's link to continue it instead of planning a new task.")).toBeInTheDocument();
  await userEvent.type(screen.getByLabelText("Title"), "Fix the review");
  await userEvent.type(screen.getByLabelText("What should the agent do?"), `fix comments on ${PR} please`);
  expect(screen.getByLabelText("Existing PR (optional)")).toHaveValue(PR);
  expect(screen.getByLabelText("Existing PR (optional)")).toHaveAccessibleDescription(/No plan step and no new Linear ticket/);
  await userEvent.click(screen.getByRole("button", { name: "Start now" }));
  await waitFor(() => expect(sent(calls)).toMatchObject({ mode: "deliver", pr: PR, start: true }));
});

test("a cleared Existing PR stays empty and the task plans as usual", async () => {
  const calls = deliverApi();
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
  await screen.findByRole("option", { name: "app (main)" });
  await userEvent.type(screen.getByLabelText("Title"), "Plan a follow-up");
  await userEvent.type(screen.getByLabelText("What should the agent do?"), `like ${PR}`);
  await userEvent.clear(screen.getByLabelText("Existing PR (optional)"));
  await userEvent.type(screen.getByLabelText("What should the agent do?"), " but new");
  expect(screen.getByLabelText("Existing PR (optional)")).toHaveValue("");
  await userEvent.click(screen.getByRole("button", { name: "Start now" }));
  await waitFor(() => expect(sent(calls)).toBeDefined());
  expect(sent(calls)).not.toHaveProperty("pr");
});

test("an issue link is not a PR, and another mode has no Existing PR", async () => {
  const calls = deliverApi();
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
  await screen.findByRole("option", { name: "app (main)" });
  await userEvent.type(screen.getByLabelText("Title"), "X");
  await userEvent.type(screen.getByLabelText("What should the agent do?"), "see https://github.com/acme/app/issues/42");
  expect(screen.getByLabelText("Existing PR (optional)")).toHaveValue("");
  await userEvent.type(screen.getByLabelText("What should the agent do?"), ` and ${PR}`);
  await chooseMode("code");
  expect(screen.queryByLabelText("Existing PR (optional)")).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Start now" }));
  await waitFor(() => expect(sent(calls)).toBeDefined());
  expect(sent(calls)).not.toHaveProperty("pr");
});
// end PR form
