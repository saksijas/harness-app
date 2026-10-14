// P2e Task 5: "+ New" opens the New task sheet (Deliver first). In the page
// header on desktop; a floating button above the tab bar on a phone.
import { useIsDesktop } from "./AppShell";
import { useNewTask } from "./NewTaskSheet";

export function NewTaskButton() {
  const desktop = useIsDesktop();
  const newTask = useNewTask();
  return (
    <button
      type="button"
      className={desktop ? "button primary new-task-button" : "button primary new-task-fab"}
      onClick={() => newTask.open()}
    >
      <span aria-hidden="true">+</span> New task
    </button>
  );
}
