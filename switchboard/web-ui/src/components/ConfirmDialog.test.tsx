/*
 * 053: a confirm is answered by its buttons or Escape, nothing else.
 *
 * Ways it can fail, written before the fix:
 * 1. a click outside (on the overlay or the page) closes it, as "Keep it";
 * 2. focus moving outside (a live update, a resize) closes it;
 * 3. Escape or Keep it no longer answer it "no".
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { expect, test } from "vitest";
import { useConfirm } from "./ConfirmDialog";

function Asker() {
  const { confirm, dialog } = useConfirm();
  const [answer, setAnswer] = useState("none");
  return (
    <>
      <button
        type="button"
        onClick={() => void confirm({ title: "Take over?", consequence: "The agent pauses.", confirmLabel: "Take over" }).then((ok) => setAnswer(String(ok)))}
      >
        Ask
      </button>
      <button type="button">Elsewhere</button>
      <p>answer: {answer}</p>
      {dialog}
    </>
  );
}

test("outside clicks and focus leave the confirm open; Escape and Keep it say no", async () => {
  render(<Asker />);
  await userEvent.click(screen.getByRole("button", { name: "Ask" }));
  const dialog = await screen.findByRole("alertdialog");
  await new Promise((r) => setTimeout(r, 20)); // Radix listens from the next tick
  // 1. a click on the overlay, or outside
  const user = userEvent.setup({ pointerEventsCheck: 0 }); // the modal turns pointer events off outside
  await user.click(document.querySelector<HTMLElement>(".confirm-overlay")!);
  await user.click(screen.getByRole("button", { name: "Elsewhere", hidden: true }));
  // 2. focus moving outside
  fireEvent.focusIn(screen.getByRole("button", { name: "Elsewhere", hidden: true }));
  await new Promise((r) => setTimeout(r, 20));
  expect(screen.getByRole("alertdialog")).toBe(dialog);
  expect(screen.getByText("answer: none")).toBeInTheDocument();
  // 3. Keep it answers no
  await userEvent.click(screen.getByRole("button", { name: "Keep it" }));
  await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
  expect(screen.getByText("answer: false")).toBeInTheDocument();
  // 3. Escape answers no
  await userEvent.click(screen.getByRole("button", { name: "Ask" }));
  await screen.findByRole("alertdialog");
  await userEvent.keyboard("{Escape}");
  await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
  expect(screen.getByText("answer: false")).toBeInTheDocument();
});
