/*
 * Failure modes (the list's tests went with the unrouted list, repolish
 * final fix): the single-question page (the
 * notification link) does not load its question; after a 409 the single
 * question page keeps showing stale buttons instead of refetching.
 */
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { question } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { QuestionPage } from "./Questions"; // repolish final fix: the unrouted list is gone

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
  expect(calls.filter((c) => c.method === "GET" && c.path.startsWith("/api/questions"))).toHaveLength(2); // 086 T2: not the card read
});

// Fix round 1: the selection follows the question, not the position.
