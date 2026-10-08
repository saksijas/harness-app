/*
 * Failure modes: j/k selection and a/d answering target different cards;
 * a/d answer an unselected question; the single-question page (the
 * notification link) does not load its question; after a 409 the single
 * question page keeps showing stale buttons instead of refetching.
 */
import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { question, run } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { QuestionPage, Questions } from "./Questions";

const inbox = {
  questions: [
    question({ id: "q_1" }),
    question({ id: "q_2", body: { tool: "Write", input: { file_path: "x.py" } } }),
  ],
  runs: [run()],
};

test("j/k move the selection and a/d answer the selected question", async () => {
  const calls = mockApi({
    "GET /api/inbox": () => json(inbox),
    "POST /api/questions/q_2/answer": () => json(question({ id: "q_2" })),
  });
  renderPage(<Questions />);
  const cards = await screen.findAllByRole("article");
  // Nothing is selected until the user picks a card.
  expect(cards[0]).not.toHaveClass("focused");
  await userEvent.keyboard("d");
  await userEvent.keyboard("j");
  expect(cards[0]).toHaveClass("focused");
  await userEvent.keyboard("j");
  expect(cards[1]).toHaveClass("focused");
  expect(cards[0]).not.toHaveClass("focused");
  await userEvent.keyboard("d");
  await waitFor(() =>
    expect(calls.find((c) => c.method === "POST")).toMatchObject({
      path: "/api/questions/q_2/answer",
      body: { answer: { allow: false } },
    }),
  );
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(1);
});

test("an empty inbox says so", async () => {
  mockApi({ "GET /api/inbox": () => json({ questions: [], runs: [] }) });
  renderPage(<Questions />);
  expect(await screen.findByText("You're all caught up.")).toBeInTheDocument();
});

test("a single question page (the notification link)", async () => {
  mockApi({ "GET /api/questions/q_7": () => json(question({ id: "q_7" })) });
  renderPage(<QuestionPage />, { path: "/questions/q_7", route: "/questions/:questionId" });
  expect(await screen.findByText("Claude wants to push")).toBeInTheDocument();
  expect(screen.getByRole("article")).toHaveClass("focused");
});

test("a missing question shows the server's error", async () => {
  mockApi({});
  renderPage(<QuestionPage />, { path: "/questions/q_x", route: "/questions/:questionId" });
  expect(await screen.findByRole("alert")).toHaveTextContent("not found");
});

test("answered elsewhere first: the page says who and refreshes the card", async () => {
  let gets = 0;
  const calls = mockApi({
    "GET /api/questions/q_7": () =>
      json(
        ++gets === 1
          ? question({ id: "q_7" })
          : question({
              id: "q_7",
              status: "answered",
              answered_by: "user",
              answered_via: "telegram",
            }),
      ),
    "POST /api/questions/q_7/answer": () =>
      json({ detail: { answered_by: "user", answered_via: "telegram", status: "answered" } }, 409),
  });
  renderPage(<QuestionPage />, { path: "/questions/q_7", route: "/questions/:questionId" });
  await userEvent.click(await screen.findByRole("button", { name: /Allow/ }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Already answered by user via telegram.",
  );
  expect(await screen.findByText("Answered by user via telegram.")).toBeInTheDocument();
  expect(screen.queryByRole("button")).toBeNull();
  expect(calls.filter((c) => c.method === "GET")).toHaveLength(2);
});

// Fix round 1: the selection follows the question, not the position.
test("a card above the selection disappearing never re-targets a/d", async () => {
  let current = inbox;
  const calls = mockApi({
    "GET /api/inbox": () => json(current),
    "POST /api/questions/q_2/answer": () => json(question({ id: "q_2" })),
  });
  const { client } = renderPage(<Questions />);
  await screen.findAllByRole("article");
  await userEvent.keyboard("jj");
  // q_1 is answered on Telegram; a live update refetches the inbox.
  current = {
    ...inbox,
    questions: [inbox.questions[1]!, question({ id: "q_3", body: { tool: "Edit", input: {} } })],
  };
  await act(() => client.invalidateQueries({ queryKey: ["inbox"] }));
  await waitFor(() => expect(screen.getAllByRole("article")[0]).toHaveAttribute("data-question-id", "q_2"));
  expect(screen.getAllByRole("article")[0]).toHaveClass("focused");
  // Now the selected one goes away: nothing is selected, a/d do nothing.
  current = { ...inbox, questions: [question({ id: "q_3", body: { tool: "Edit", input: {} } })] };
  await act(() => client.invalidateQueries({ queryKey: ["inbox"] }));
  await waitFor(() => expect(screen.getAllByRole("article")).toHaveLength(1));
  expect(screen.getByRole("article")).not.toHaveClass("focused");
  await userEvent.keyboard("ad");
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
  // j re-selects; a click selects too.
  await userEvent.keyboard("j");
  expect(screen.getByRole("article")).toHaveClass("focused");
});

test("removing the selected card from below does not select its neighbour", async () => {
  let current = inbox;
  const calls = mockApi({
    "GET /api/inbox": () => json(current),
    "POST /api/questions/q_1/answer": () => json(question()),
  });
  const { client } = renderPage(<Questions />);
  await screen.findAllByRole("article");
  await userEvent.keyboard("jj");
  current = { ...inbox, questions: [inbox.questions[0]!] };
  await act(() => client.invalidateQueries({ queryKey: ["inbox"] }));
  await waitFor(() => expect(screen.getAllByRole("article")).toHaveLength(1));
  await userEvent.keyboard("a");
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
  await userEvent.click(screen.getByText("Claude wants to push"));
  expect(screen.getByRole("article")).toHaveClass("focused");
});

test("a 409 on /questions stays visible after the card is gone, until dismissed", async () => {
  let current = inbox;
  mockApi({
    "GET /api/inbox": () => json(current),
    "POST /api/questions/q_1/answer": () => {
      current = { ...inbox, questions: [inbox.questions[1]!] };
      return json({ detail: { answered_by: "user", answered_via: "telegram", status: "answered" } }, 409);
    },
  });
  renderPage(<Questions />);
  await screen.findAllByRole("article");
  await userEvent.keyboard("ja");
  await waitFor(() => expect(screen.getAllByRole("article")).toHaveLength(1));
  const notice = screen.getByRole("region", { name: "Not answered" });
  expect(notice).toHaveTextContent("Claude wants to push");
  expect(notice).toHaveTextContent("Already answered by user via telegram.");
  await userEvent.click(screen.getByRole("button", { name: "Dismiss" }));
  expect(screen.queryByRole("region", { name: "Not answered" })).toBeNull();
});

test("a cancelled question's 409 names the tool when there is no title", async () => {
  let current = { ...inbox, questions: [inbox.questions[1]!] };
  mockApi({
    "GET /api/inbox": () => json(current),
    "POST /api/questions/q_2/answer": () => {
      current = { ...inbox, questions: [] };
      return json({ detail: { answered_by: null, answered_via: null, status: "cancelled" } }, 409);
    },
  });
  renderPage(<Questions />);
  await userEvent.click(await screen.findByRole("button", { name: /Deny/ }));
  await screen.findByText("You're all caught up.");
  const notice = screen.getByRole("region", { name: "Not answered" });
  expect(notice).toHaveTextContent("Write");
  expect(notice).toHaveTextContent("This question was cancelled.");
});

// Fix round 2: nothing is selected until j/k or a click.
test("a question arriving into an empty inbox is not selected; a does nothing", async () => {
  let current: typeof inbox = { ...inbox, questions: [] };
  const calls = mockApi({
    "GET /api/inbox": () => json(current),
    "POST /api/questions/q_1/answer": () => json(question()),
  });
  const { client } = renderPage(<Questions />);
  await screen.findByText("You're all caught up.");
  current = { ...inbox, questions: [inbox.questions[0]!] };
  await act(() => client.invalidateQueries({ queryKey: ["inbox"] }));
  const card = await screen.findByRole("article");
  expect(card).not.toHaveClass("focused");
  await userEvent.keyboard("a");
  await userEvent.keyboard("d");
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
});

test("the 409 notice survives the card being removed while the answer is in flight", async () => {
  let current = inbox;
  let reply: (response: Response) => void = () => {};
  mockApi({
    "GET /api/inbox": () => json(current),
    "POST /api/questions/q_1/answer": () => new Promise<Response>((resolve) => (reply = resolve)),
  });
  const { client } = renderPage(<Questions />);
  await screen.findAllByRole("article");
  await userEvent.keyboard("ja");
  // A live update (answered on Telegram) removes the card before the POST returns.
  current = { ...inbox, questions: [inbox.questions[1]!] };
  await act(() => client.invalidateQueries({ queryKey: ["inbox"] }));
  await waitFor(() => expect(screen.getAllByRole("article")).toHaveLength(1));
  await act(async () =>
    reply(json({ detail: { answered_by: "user", answered_via: "telegram", status: "answered" } }, 409)),
  );
  const notice = await screen.findByRole("region", { name: "Not answered" });
  expect(notice).toHaveTextContent("Claude wants to push");
  expect(notice).toHaveTextContent("Already answered by user via telegram.");
});

test("notice ids stay unique after a dismissal (no Date.now collisions)", async () => {
  const current = {
    ...inbox,
    questions: [
      question({ id: "q_1", body: { title: "First", tool: "Bash", input: {} } }),
      question({ id: "q_2", body: { title: "Second", tool: "Bash", input: {} } }),
      question({ id: "q_3", body: { title: "Third", tool: "Bash", input: {} } }),
    ],
  };
  const conflict = () =>
    json({ detail: { answered_by: "user", answered_via: "telegram", status: "answered" } }, 409);
  mockApi({
    "GET /api/inbox": () => json(current),
    "POST /api/questions/q_1/answer": conflict,
    "POST /api/questions/q_2/answer": conflict,
    "POST /api/questions/q_3/answer": conflict,
  });
  const realNow = Date.now;
  Date.now = () => 1000; // the same millisecond for every notice
  try {
    renderPage(<Questions />);
    const allow = await screen.findAllByRole("button", { name: /Allow/ });
    const region = () => screen.getByRole("region", { name: "Not answered" });
    await userEvent.click(allow[0]!);
    await userEvent.click(allow[1]!);
    await waitFor(() => expect(region().querySelectorAll("[role=alert]")).toHaveLength(2));
    await userEvent.click(screen.getAllByRole("button", { name: "Dismiss" })[0]!); // First
    await userEvent.click(allow[2]!);
    await waitFor(() => expect(region()).toHaveTextContent("Third"));
    expect(region()).toHaveTextContent("Second");
    // Dismissing Third must leave Second.
    await userEvent.click(screen.getAllByRole("button", { name: "Dismiss" })[1]!);
    expect(region()).toHaveTextContent("Second");
    expect(region()).not.toHaveTextContent("Third");
  } finally {
    Date.now = realNow;
  }
});
