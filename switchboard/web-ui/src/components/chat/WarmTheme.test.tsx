// Warm theme: the markup the restyle added must not change behaviour.
//
// Failure modes written down first:
// 1. Copy puts anything but the reply's text on the clipboard (the sender
//    label "Orchestrator", the time, the Copy label itself);
// 2. the round icon-only send button loses its name "Send", is enabled for an
//    empty or whitespace message, or is clickable while the chat is off;
// 3. with Deny before Allow, a button answers the wrong question's id (two
//    cards on screen), or the card still offers Always allow from Core.
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test, vi } from "vitest";
import { json, mockApi, renderPage } from "../../test/utils";
import { approvalCard } from "../ApprovalCard.test";
import { ApprovalCard } from "../ApprovalCard";
import { Composer } from "./Composer";
import { CopyButton } from "./MessageRow";

test("Copy copies the reply's text only", async () => {
  const user = userEvent.setup();
  const write = vi.spyOn(navigator.clipboard, "writeText");
  render(<CopyButton text={"Three failures.\n\n- a\n- b"} />);
  await user.click(screen.getByRole("button", { name: "Copy" }));
  expect(write).toHaveBeenCalledTimes(1);
  expect(write).toHaveBeenCalledWith("Three failures.\n\n- a\n- b");
  expect(await screen.findByText("Copied")).toBeInTheDocument();
});

test("the send button is named Send and follows the text and the off switch", async () => {
  const onSend = vi.fn();
  const { rerender } = render(<Composer value="" onChange={() => {}} onSend={onSend} off={false} />);
  expect(screen.getByPlaceholderText("Message the orchestrator…")).toBeInTheDocument();
  const send = screen.getByRole("button", { name: "Send" });
  expect(send).toBeDisabled();
  rerender(<Composer value="   " onChange={() => {}} onSend={onSend} off={false} />);
  expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();
  rerender(<Composer value="hello" onChange={() => {}} onSend={onSend} off={false} />);
  expect(screen.getByRole("button", { name: "Send" })).toBeEnabled();
  await userEvent.click(screen.getByRole("button", { name: "Send" }));
  expect(onSend).toHaveBeenCalledTimes(1);
  rerender(<Composer value="hello" onChange={() => {}} onSend={onSend} off />);
  expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();
});

test("Deny and Allow on two cards answer their own question ids", async () => {
  const calls = mockApi({
    "POST /api/questions/q_a/answer": () => json({}),
    "POST /api/questions/q_b/answer": () => json({}),
  });
  renderPage(
    <>
      <div data-testid="a">
        <ApprovalCard card={approvalCard({ question_id: "q_a", offer: null })} />
      </div>
      <div data-testid="b">
        <ApprovalCard card={approvalCard({ question_id: "q_b" })} />
      </div>
    </>,
  );
  expect(
    within(screen.getByTestId("b")).getAllByRole("button").map((b) => b.textContent),
  ).toEqual(["DenyD", "Allow onceA", "More options"]); // 086 T2: Always behind More options
  await userEvent.click(within(screen.getByTestId("b")).getByRole("button", { name: "Deny" }));
  await waitFor(() => expect(calls).toHaveLength(1));
  await userEvent.click(within(screen.getByTestId("a")).getByRole("button", { name: "Allow once" }) /* 086 T2 */);
  await waitFor(() => expect(calls).toHaveLength(2));
  expect(calls.map((c) => [c.path, (c.body as { answer: { allow: boolean } }).answer.allow])).toEqual([
    ["/api/questions/q_b/answer", false],
    ["/api/questions/q_a/answer", true],
  ]);
});
