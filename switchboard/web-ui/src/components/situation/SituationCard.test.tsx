// 050 Task 3 (spec 2026-11-03-048-050 §5): the card on the task page.
//
// Ways it can fail, written first:
// 1. the card shows a model's words as Core's, or Explain's answer unmarked;
// 2. the failing command or its exit code is missing;
// 3. a stop with no recorded `by` claims someone;
// 4. Explain asks about another run than the card's.
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { SituationCard } from "./SituationCard";
import { json, renderApp } from "../../test/utils";

const card = (over: Record<string, unknown> = {}) => ({
  task_id: "t_1",
  title: "Fix login",
  status: "active",
  kind: "manual",
  doing_now: "Waiting for your answer: what to do about it (failed)",
  done_so_far: ["Run r_0 done on sb/t_1"],
  why_stopped: {
    kind: "failed",
    text: "Failed: the agent process crashed",
    command: "uv run pytest -q",
    exit_code: 1,
    by: null,
    at: "2026-11-03T10:00:00Z",
  },
  subject_run_id: "r_1",
  restarted_as: null,
  restarted_from: null,
  actions: [],
  ...over,
});

const answerPage = {
  entries: [
    { seq: 1, at: "2026-11-03T10:00:00Z", kind: "user", source: "operator", tool: null, tool_id: null, is_error: null, body: "In five lines", body_bytes: 1, preview: false, body_url: null },
    { seq: 2, at: "2026-11-03T10:00:01Z", kind: "assistant", source: null, tool: null, tool_id: null, is_error: null, body: "pytest failed on test_ok.", body_bytes: 1, preview: false, body_url: null },
  ],
  next_before: null,
  legacy: false,
};

describe("SituationCard", () => {
  it("shows what is going on, why it stopped and the failing command", async () => {
    renderApp(<SituationCard taskId="t_1" />, { routes: { "GET /api/tasks/t_1/situation": () => json(card()) } });
    const region = await screen.findByRole("region", { name: "What is going on" });
    expect(within(region).getByText("Waiting for your answer: what to do about it (failed)")).toBeInTheDocument();
    expect(within(region).getByText("Failed")).toBeInTheDocument();
    expect(within(region).getByText("Failed: the agent process crashed")).toBeInTheDocument();
    expect(within(region).getByText("$ uv run pytest -q")).toBeInTheDocument();
    expect(within(region).getByText(/exit 1/)).toBeInTheDocument();
    expect(within(region).getByRole("list", { name: "Done so far" })).toHaveTextContent("Run r_0 done on sb/t_1");
  });

  it("says who stopped it was not recorded", async () => {
    const why = { kind: "stopped", text: "stopped (who stopped it was not recorded)", command: null, exit_code: null, by: null, at: null };
    renderApp(<SituationCard taskId="t_1" />, { routes: { "GET /api/tasks/t_1/situation": () => json(card({ why_stopped: why })) } });
    expect(await screen.findByText("stopped (who stopped it was not recorded)")).toBeInTheDocument();
    expect(screen.getByText("Stopped")).toBeInTheDocument();
  });

  it("Explain asks about the card's run and marks the answer as a model summary", async () => {
    const { calls } = renderApp(<SituationCard taskId="t_1" />, {
      routes: {
        "GET /api/tasks/t_1/situation": () => json(card()),
        "POST /api/agents/r_1/explain": () => json({ ask_id: "ag_e" }, 202),
        "GET /api/agents/ag_e": () => json({ state: "ended" }),
        "GET /api/agents/ag_e/transcript": () => json(answerPage),
      },
    });
    await userEvent.click(await screen.findByRole("button", { name: "Explain" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === "/api/agents/r_1/explain")).toBe(true));
    expect(await screen.findByText("pytest failed on test_ok.")).toBeInTheDocument();
    expect(screen.getByText("model summary")).toBeInTheDocument();
  });

  it("links a restarted task both ways", async () => {
    renderApp(<SituationCard taskId="t_1" />, {
      routes: {
        "GET /api/tasks/t_1/situation": () =>
          json(card({ why_stopped: null, restarted_as: { task_id: "t_2", title: "Fix login (attempt 2)" } })),
      },
    });
    expect(await screen.findByRole("link", { name: "Fix login (attempt 2)" })).toHaveAttribute("href", "/tasks/t_2");
  });
});

// 050 Task 7: Retry and Resume
describe("SituationCard buttons", () => {
  const acts = [
    { name: "retry", enabled: true, why_not: null },
    { name: "resume", enabled: false, why_not: "nothing is stopped or paused" },
  ];

  it("shows Retry and Resume, a disabled one with its reason", async () => {
    renderApp(<SituationCard taskId="t_1" />, { routes: { "GET /api/tasks/t_1/situation": () => json(card({ actions: acts })) } });
    const retry = await screen.findByRole("button", { name: "Retry" });
    expect(retry).toBeEnabled();
    const resume = screen.getByRole("button", { name: "Resume" });
    expect(resume).toBeDisabled();
    expect(screen.getByText("Resume: nothing is stopped or paused")).toBeInTheDocument();
  });

  it("asks before it posts, then posts the action", async () => {
    const { calls } = renderApp(<SituationCard taskId="t_1" />, {
      routes: {
        "GET /api/tasks/t_1/situation": () => json(card({ actions: acts })),
        "POST /api/tasks/t_1/retry": () => json({ how: "answered" }),
      },
    });
    await userEvent.click(await screen.findByRole("button", { name: "Retry" }));
    const dialog = await screen.findByRole("alertdialog");
    expect(dialog).toHaveTextContent("The failed part runs again on the same branch");
    expect(calls.some((c) => c.path === "/api/tasks/t_1/retry")).toBe(false);
    await userEvent.click(within(dialog).getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === "/api/tasks/t_1/retry")).toBe(true));
  });

  it("shows Core's refusal", async () => {
    renderApp(<SituationCard taskId="t_1" />, {
      routes: {
        "GET /api/tasks/t_1/situation": () => json(card({ actions: acts })),
        "POST /api/tasks/t_1/retry": () => json({ detail: "3 retries used: start over or ask in Chat" }, 409),
      },
    });
    await userEvent.click(await screen.findByRole("button", { name: "Retry" }));
    await userEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("3 retries used: start over or ask in Chat")).toBeInTheDocument();
  });
});

// 050 Task 10: Start over (D9: keep the approved plan by default)
describe("SituationCard Start over", () => {
  const acts = [
    { name: "retry", enabled: false, why_not: "nothing failed that a retry can run again" },
    { name: "resume", enabled: false, why_not: "nothing is stopped or paused" },
    { name: "start_over", enabled: true, why_not: null },
  ];
  const routes = (kind: string) => ({
    "GET /api/tasks/t_1/situation": () => json(card({ kind, actions: acts })),
    "POST /api/tasks/t_1/start-over": () =>
      json({ task_id: "t_2", title: "Fix login (attempt 2)", plan_kept: true, closed_prs: [], warnings: ["https://github.com/o/a/pull/3 was not closed: gh failed"] }),
  });

  it("keeps the approved plan by default, or plans again", async () => {
    const { calls } = renderApp(<SituationCard taskId="t_1" />, { routes: routes("composed") });
    await userEvent.click(await screen.findByRole("button", { name: "Start over" }));
    const dialog = await screen.findByRole("alertdialog");
    const keep = within(dialog).getByRole("checkbox", { name: /Keep the approved plan/ });
    expect(keep).toBeChecked();
    await userEvent.click(keep);
    await userEvent.click(within(dialog).getByRole("button", { name: "Start over" }));
    await waitFor(() => expect(calls.some((c) => c.path === "/api/tasks/t_1/start-over")).toBe(true));
    expect(calls.find((c) => c.path === "/api/tasks/t_1/start-over")!.body).toEqual({ keep_plan: false });
    expect(await screen.findByText("https://github.com/o/a/pull/3 was not closed: gh failed")).toBeInTheDocument();
  });

  it("offers no plan choice on a manual task", async () => {
    const { calls } = renderApp(<SituationCard taskId="t_1" />, { routes: routes("manual") });
    await userEvent.click(await screen.findByRole("button", { name: "Start over" }));
    const dialog = await screen.findByRole("alertdialog");
    expect(within(dialog).queryByRole("checkbox")).toBeNull();
    await userEvent.click(within(dialog).getByRole("button", { name: "Start over" }));
    await waitFor(() => expect(calls.some((c) => c.path === "/api/tasks/t_1/start-over")).toBe(true));
    expect(calls.find((c) => c.path === "/api/tasks/t_1/start-over")!.body).toEqual({ keep_plan: null });
  });
});
