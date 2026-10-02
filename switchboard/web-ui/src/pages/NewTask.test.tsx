import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { task } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { NewTask } from "./NewTask";

test("creates a task in the chosen mode and opens it", async () => {
  const calls = mockApi({
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
    "POST /api/tasks": () => json(task({ id: "t_new", status: "queued" }), 201),
  });
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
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
    runtime: "claude",
    mode: "code",
    start: false,
    queue: true,
  });
});

test("server validation errors are shown", async () => {
  mockApi({
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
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
  const calls = mockApi({ "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]) });
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
  await screen.findByRole("option", { name: "app (main)" });
  for (const name of ["Start now", "Add to queue", "Save as draft"]) {
    expect(screen.getByRole("button", { name })).toBeDisabled();
  }
  await userEvent.type(screen.getByLabelText("Title"), "   ");
  expect(screen.getByRole("button", { name: "Start now" })).toBeDisabled();
  expect(calls.some((c) => c.method === "POST")).toBe(false);
});

test("the body is bounded and a missing repository list is explained", async () => {
  mockApi({ "GET /api/repos": () => json([]) });
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
  expect(await screen.findByText("No repositories configured.")).toBeInTheDocument();
  expect(screen.getByLabelText("What should the agent do?")).toHaveAttribute("maxLength", "32000");
  await userEvent.type(screen.getByLabelText("Title"), "X");
  expect(screen.getByRole("button", { name: "Start now" })).toBeDisabled();
});
