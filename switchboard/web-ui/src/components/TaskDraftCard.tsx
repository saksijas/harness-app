import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api, unwrap } from "../api/client";
import { keys } from "../api/queries";
import type { Task } from "../api/types";
import { MODES, type Mode, modeRole } from "../lib/modes";
import { roleName } from "../lib/status";
import { ActionCard } from "./ActionCard";
import { useNewTask } from "./NewTaskSheet";

// repolish Task 24: the chat's card for a draft the orchestrator made (spec
// §15.3, R11). Start queues it (the API's 409 shows inline); Edit opens the
// New task sheet prefilled (there is no update endpoint, so saving closes this
// draft as cancelled and creates the edited one, and the card says so); Later
// collapses the card and keeps the draft.

const LATER_KEY = "sb.draftLater";

/** Task id -> when Later was pressed. */
function readLater(): Record<string, string> {
  try {
    const raw = JSON.parse(window.localStorage.getItem(LATER_KEY) ?? "{}") as unknown;
    return raw && typeof raw === "object" && !Array.isArray(raw) ? (raw as Record<string, string>) : {};
  } catch {
    return {};
  }
}

function writeLater(left: Record<string, string>): void {
  try {
    const keep = Object.entries(left).slice(-200);
    window.localStorage.setItem(LATER_KEY, JSON.stringify(Object.fromEntries(keep)));
  } catch {
    // storage can be blocked; Later then lasts until the page reloads
  }
}

const asMode = (m: string): Mode | undefined =>
  MODES.find((x) => x.value === m)?.value;

export function TaskDraftCard({ task }: { task: Task }) {
  const client = useQueryClient();
  const { open } = useNewTask();
  const [later, setLater] = useState<string | null>(() => readLater()[task.id] ?? null);
  const mode = asMode(task.mode);
  const role = roleName(modeRole(mode ?? "code"));
  const start = useMutation({
    mutationFn: () =>
      unwrap(api.POST("/api/tasks/{task_id}/queue", { params: { path: { task_id: task.id } } })),
    onSettled: () => {
      void client.invalidateQueries({ queryKey: keys.overview });
      void client.invalidateQueries({ queryKey: keys.task(task.id) });
    },
  });
  const shortTitle = task.short_title || task.title;
  if (later) {
    return (
      <ActionCard
        kind="task_draft"
        avatar={{ role: modeRole(mode ?? "code"), status: "waiting" }}
        title={`Draft: ${shortTitle}`}
        choices={[]}
        resolved={{ text: "Left as a draft", at: later }}
      />
    );
  }
  return (
    <ActionCard
      kind="task_draft"
      avatar={{ role: modeRole(mode ?? "code"), status: "waiting" }}
      title={`Draft: ${shortTitle}`}
      body={
        <>
          <p className="muted small">
            {task.repo} · {role}
          </p>
          <p className="muted small">Edit saves a new task and cancels this draft.</p>
          {start.error && (
            <p role="alert" className="action-error">
              {start.error.message}
            </p>
          )}
        </>
      }
      choices={[
        {
          label: "Start",
          tone: "primary",
          onChoose: () => {
            if (!start.isPending) start.mutate();
          },
        },
        {
          label: "Edit",
          onChoose: () =>
            open({
              title: task.title,
              body: task.body,
              repo: task.repo,
              mode,
              personaId: task.persona_id ?? "",
              draftId: task.id,
            }),
        },
        {
          label: "Later",
          onChoose: () => {
            const at = new Date().toISOString();
            writeLater({ ...readLater(), [task.id]: at });
            setLater(at);
          },
        },
      ]}
    />
  );
}
// end repolish Task 24
