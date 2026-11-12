// 083 T3: a left-to-right progress line. done = success check, current = working
// dot (pulses; static under reduced motion), blocked = attention hand, todo =
// hollow dot. Every state is also spoken: a visually hidden word follows the label.
import { NamedIcon } from "../icons";

export type StepState = "done" | "current" | "blocked" | "todo" | "stopped"; // 083 T6: stopped = where a cancelled task halted
export interface Step {
  key: string;
  label: string;
  state: StepState;
}

const WORD: Record<StepState, string> = { done: "done", current: "in progress", blocked: "blocked", todo: "not started", stopped: "stopped" /* 083 T6 */ };

export function Stepper({ steps, label = "Progress" }: { steps: Step[]; label?: string }) {
  return (
    <ol className="ui-steps" aria-label={label}>
      {steps.map((s) => (
        <li key={s.key} className="ui-step" data-stage={s.key /* 083 T6 */} data-state={s.state} aria-current={s.state === "current" ? "step" : undefined}>
          <span className="ui-step-mark" aria-hidden="true">
            {s.state === "done" && <NamedIcon name="check" size={14} />}
            {s.state === "blocked" && <NamedIcon name="hand" size={14} />}
            {s.state === "stopped" && <NamedIcon name="x" size={14} /* 083 T6 */ />}
          </span>
          <span className="ui-step-label">{s.label}</span>
          <span className="sr-only">: {WORD[s.state]}</span>
        </li>
      ))}
    </ol>
  );
}
