import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { expect, test, vi } from "vitest";
import { task } from "../test/fixtures";
import { QueueList, move, moveTo } from "./QueueList"; // repolish Task 16

const tasks = [
  task({ id: "t_a", title: "A" }),
  task({ id: "t_b", title: "B" }),
  task({ id: "t_c", title: "C" }),
];

function renderQueue(onReorder = vi.fn(), busy = false) {
  render(
    <MemoryRouter>
      <QueueList tasks={tasks} onReorder={onReorder} busy={busy} />
    </MemoryRouter>,
  );
  return onReorder;
}

test("move returns a new order and ignores no-op or out-of-range moves", () => {
  const ids = ["a", "b", "c"];
  expect(move(ids, 2, 0)).toEqual(["c", "a", "b"]);
  expect(move(ids, 0, 2)).toEqual(["b", "c", "a"]);
  expect(move(ids, 1, 1)).toBe(ids);
  expect(move(ids, 0, -1)).toBe(ids);
  expect(move(ids, 2, 3)).toBe(ids);
});

test("up and down buttons reorder (phone)", async () => {
  const onReorder = renderQueue();
  await userEvent.click(screen.getByRole("button", { name: "Move C up" }));
  expect(onReorder).toHaveBeenLastCalledWith(["t_a", "t_c", "t_b"]);
  await userEvent.click(screen.getByRole("button", { name: "Move A down" }));
  expect(onReorder).toHaveBeenLastCalledWith(["t_b", "t_a", "t_c"]);
  expect(screen.getByRole("button", { name: "Move A up" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Move C down" })).toBeDisabled();
});

test("drag and drop reorders (laptop)", () => {
  const onReorder = renderQueue();
  const rows = screen.getAllByRole("listitem");
  const dataTransfer = { setData: vi.fn(), effectAllowed: "" };
  fireEvent.dragStart(rows[0]!, { dataTransfer });
  fireEvent.dragOver(rows[2]!, { dataTransfer });
  fireEvent.drop(rows[2]!, { dataTransfer });
  expect(onReorder).toHaveBeenCalledWith(["t_b", "t_c", "t_a"]);
});

test("nothing moves while a reorder is in flight", () => {
  renderQueue(vi.fn(), true);
  for (const button of screen.getAllByRole("button")) expect(button).toBeDisabled();
  expect(screen.getAllByRole("listitem")[0]).toHaveAttribute("draggable", "false");
});

// repolish Task 16
test("moveTo sends one task to an end and ignores a no-op", () => {
  expect(moveTo(["a", "b", "c"], "c", "top")).toEqual(["c", "a", "b"]);
  expect(moveTo(["a", "b", "c"], "a", "bottom")).toEqual(["b", "c", "a"]);
  const same = ["a", "b"];
  expect(moveTo(same, "a", "top")).toBe(same);
  expect(moveTo(same, "b", "bottom")).toBe(same);
  expect(moveTo(same, "zzz", "top")).toBe(same);
});
// end repolish Task 16
