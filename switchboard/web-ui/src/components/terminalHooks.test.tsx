// 048 Task 8 (spec §4): the terminal look's markup hooks. The look is CSS;
// these pin the attributes it reads: data-role on chat rows, transcript
// entries and tool cards, and the prompt glyph in the session composer.
import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { MessageRow } from "./chat/MessageRow";
import { TranscriptEntry } from "./workspace/TranscriptEntry";

const noop = () => {};
const entry = (kind: string, source: string | null = null) => ({
  seq: 1, at: "2026-11-03T10:00:00Z", kind, source, tool: kind.startsWith("tool") ? "Read" : null,
  tool_id: "t", is_error: null, body: kind === "tool_use" ? '{"file_path": "a.py"}' : "hello",
  body_bytes: 5, preview: false, body_url: null,
}) as never; // fmt: the API shape

describe("terminal hooks", () => {
  it("chat rows say whose they are", () => {
    for (const [mine, role] of [[true, "you"], [false, "agent"]] as const) {
      const { container, unmount } = render(
        <ul>
          <MessageRow message={{ key: "k", at: "2026-11-03T10:00:00Z", mine, text: "hi" }} first last foldable={false}
            folded={false} onToggleFold={noop} hit={false} onRetry={noop} onDiscard={noop} />
        </ul>,
      );
      expect(container.querySelector("li.msg")).toHaveAttribute("data-role", role);
      unmount();
    }
  });
  it("transcript entries and tool cards say what they are", () => {
    const cases = [
      [{ kind: "text", key: "a", entry: entry("assistant") }, "agent"],
      [{ kind: "text", key: "b", entry: entry("user", "operator") }, "you"],
      [{ kind: "tool", key: "c", use: entry("tool_use"), result: entry("tool_result") }, "tool"],
    ] as const;
    for (const [item, role] of cases) {
      const { container, unmount } = render(<TranscriptEntry item={item as never} task={null} open={false} onToggle={noop} />);
      expect(container.querySelector(`[data-role="${role}"]`)).not.toBeNull();
      unmount();
    }
  });
});
