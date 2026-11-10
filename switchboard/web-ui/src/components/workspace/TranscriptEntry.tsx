// workspace Task 6 (spec §4): one row of the transcript. An agent's message
// as Markdown (whole, headings at their real levels, file:line links into
// its worktree); what it was told with who said it (a step's prompt folded,
// it is long); Core's notes as a quiet line; a tool call as its card.
// 048 Task 8: `data-role` (agent | you | tool) is the terminal look's hook.
import type { TranscriptEntry as Entry } from "../../api/types";
import { Markdown } from "../../lib/markdown";
import type { Item } from "../../lib/transcript";
import { ToolCard } from "./ToolCard";

const SOURCE: Record<string, string> = {
  operator: "You",
  orchestrator: "Orchestrator",
  core: "Switchboard",
  step: "Step prompt",
};

function Text({ entry, task }: { entry: Entry; task: string | null }) {
  const links = task ? { task } : undefined;
  if (entry.kind === "assistant")
    return (
      <div className="ws-entry ws-assistant" data-kind="assistant" data-role="agent">
        <Markdown text={entry.body} headings="real" fileLinks={links} />
      </div>
    );
  if (entry.kind === "system")
    return (
      <p className="ws-entry ws-system muted small" data-kind="system">
        {entry.body}
      </p>
    );
  const who = SOURCE[entry.source ?? ""] ?? "Message";
  if (entry.source === "step")
    return (
      <details className="ws-entry ws-user" data-kind="user" data-role="you">
        <summary>{who}</summary>
        <Markdown text={entry.body} headings="real" fileLinks={links} />
      </details>
    );
  return (
    <div className="ws-entry ws-user" data-kind="user" data-role="you">
      <p className="ws-who small">{who}</p>
      <Markdown text={entry.body} headings="real" fileLinks={links} />
    </div>
  );
}

export function TranscriptEntry({
  item,
  task,
  open,
  onToggle,
}: {
  item: Item;
  task: string | null;
  open: boolean;
  onToggle: () => void;
}) {
  if (item.kind === "tool") return <ToolCard use={item.use} result={item.result} open={open} onToggle={onToggle} />;
  return <Text entry={item.entry} task={task} />;
}
