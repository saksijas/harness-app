// P2e Task 9
import { ExecutorSettings } from "../../components/ExecutorSettings"; // M5 Task 11
import { KnobsCard } from "../../components/protocol/KnobsCard"; // 054 Task 6

export function Advanced() {
  return (
    <>
      <KnobsCard /> {/* 054 Task 6: crew's knobs, while crew is on */}
      <details className="advanced-fold">
        <summary>You probably don't need this</summary>
        <ExecutorSettings />
      </details>
    </>
  );
}
