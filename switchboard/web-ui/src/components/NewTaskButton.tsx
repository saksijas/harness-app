// P2e Task 5: "+ New" opens the New task sheet (Deliver first), in the page header.
// 086 T4: nothing on a phone, where New is a tab in the bar (R28).
import { useIsDesktop } from "./AppShell";
import { useNewTask } from "./NewTaskSheet";

export function NewTaskButton() {
  const desktop = useIsDesktop();
  const newTask = useNewTask();
  if (!desktop) return null; // 086 T4
  return (
    <button type="button" className="button primary new-task-button" onClick={() => newTask.open()}>
      <span aria-hidden="true">+</span> New task
    </button>
  );
}
