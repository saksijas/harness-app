import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { event, message } from "../test/fixtures";
import { json, latestSource, mockApi, renderPage } from "../test/utils";
import { Chat } from "./Chat";

const page = {
  messages: [
    message({ id: "m_1", text: "what is running?" }),
    message({ id: "m_2", direction: "orch_to_user", channel: "telegram", text: "Two runs." }),
  ],
  next_before: null,
  orchestrator_on: true,
};

test("history, sending, and replies arriving live", async () => {
  let replies = page.messages;
  const calls = mockApi({
    "GET /api/conversation": () => json({ ...page, messages: replies }),
    "POST /api/chat": () => json({ status: "queued" }, 202),
  });
  renderPage(<Chat />);
  expect(await screen.findByText("Two runs.")).toBeInTheDocument();
  const box = screen.getByLabelText("Message to the orchestrator");
  await userEvent.type(box, "start the changelog task{Control>}{Enter}{/Control}");
  await waitFor(() => expect(box).toHaveValue(""));
  expect(calls.find((c) => c.method === "POST")?.body).toEqual({
    text: "start the changelog task",
  });
  act(() =>
    latestSource().emit(
      event({
        id: 20,
        subject_type: "orchestrator",
        subject_id: "orchestrator",
        kind: "orchestrator.tool",
        data: { tool: "start_run", summary: "task_id=t_2", ok: true },
      }),
    ),
  );
  expect(await screen.findByRole("status")).toHaveTextContent("Working: start_run task_id=t_2");
  replies = [...page.messages, message({ id: "m_3", direction: "orch_to_user", text: "Started." })];
  act(() =>
    latestSource().emit(
      event({
        id: 21,
        subject_type: "message",
        subject_id: "m_3",
        kind: "message.recorded",
        data: { direction: "orch_to_user", channel: "web" },
      }),
    ),
  );
  expect(await screen.findByText("Started.")).toBeInTheDocument();
  expect(screen.queryByText(/Working:/)).toBeNull();
  // The reply tool's own event arrives after the reply: it must not bring
  // back "Working: reply_to_user ..." under the answer.
  act(() =>
    latestSource().emit(
      event({
        id: 22,
        subject_type: "orchestrator",
        subject_id: "orchestrator",
        kind: "orchestrator.tool",
        data: { tool: "reply_to_user", summary: "text=Started.", ok: true },
      }),
    ),
  );
  expect(screen.queryByText(/Working:/)).toBeNull();
});

test("with the orchestrator off the composer is disabled", async () => {
  mockApi({ "GET /api/conversation": () => json({ ...page, orchestrator_on: false }) });
  renderPage(<Chat />);
  expect(await screen.findByText(/The orchestrator is off/)).toBeInTheDocument();
  expect(screen.getByLabelText("Message to the orchestrator")).toBeDisabled();
});

test("messages are shown as text, mine and the orchestrator's apart", async () => {
  mockApi({
    "GET /api/conversation": () =>
      json({
        ...page,
        messages: [
          message({ id: "m_1", text: "<b>bold?</b>" }),
          message({ id: "m_2", direction: "orch_to_user", text: "<img src=x onerror=alert(1)>" }),
        ],
      }),
  });
  renderPage(<Chat />);
  const mine = await screen.findByText("<b>bold?</b>");
  expect(mine.closest("li")).toHaveClass("mine");
  const theirs = screen.getByText("<img src=x onerror=alert(1)>");
  expect(theirs.closest("li")).toHaveClass("theirs");
  expect(document.querySelector("img")).toBeNull();
});

test("Load older prepends the previous page", async () => {
  const calls = mockApi({
    "GET /api/conversation": (_body, url) =>
      url.searchParams.get("before") === "m_2"
        ? json({ ...page, messages: [message({ id: "m_0", text: "much earlier" })], next_before: null })
        : json({ ...page, next_before: "m_2" }),
  });
  renderPage(<Chat />);
  await userEvent.click(await screen.findByRole("button", { name: "Load older" }));
  expect(await screen.findByText("much earlier")).toBeInTheDocument();
  expect(calls.some((c) => c.path.includes("before=m_2"))).toBe(true);
  expect(screen.queryByRole("button", { name: "Load older" })).toBeNull();
});

test("a refused message keeps the text and shows the reason", async () => {
  mockApi({
    "GET /api/conversation": () => json(page),
    "POST /api/chat": () => json({ detail: "the orchestrator is off" }, 409),
  });
  renderPage(<Chat />);
  const box = await screen.findByLabelText("Message to the orchestrator");
  await userEvent.type(box, "hello");
  await userEvent.click(screen.getByRole("button", { name: "Send" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("the orchestrator is off");
  expect(box).toHaveValue("hello");
});
