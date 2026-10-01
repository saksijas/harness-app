/*
 * Failure modes: j/k selection and a/d answering target different cards;
 * a/d answer an unselected question; the single-question page (the
 * notification link) does not load its question; after a 409 the single
 * question page keeps showing stale buttons instead of refetching.
 */
import { screen, waitFor } from "@testing-library/react";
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
  expect(await screen.findByText("Nothing waiting.")).toBeInTheDocument();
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
