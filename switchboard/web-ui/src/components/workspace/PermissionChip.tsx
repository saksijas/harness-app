// workspace Task 7 (spec §4): what the session may do without asking, as
// one word: "Asks you", "Skips permissions", "Full access", or Codex's
// "Sandboxed". The two that ask nobody are tinted.
import type { TreeSession } from "../../api/types";
import { PERMISSION_WORD } from "../../lib/workspace";

const HINT: Record<TreeSession["permission_mode"], string> = {
  asks: "The agent asks you before a risky tool call.",
  skips: "The agent runs tools without asking.",
  full_access: "The agent has full access to this machine.",
  sandboxed: "Codex runs in its sandbox.",
};

export function PermissionChip({ mode }: { mode: TreeSession["permission_mode"] }) {
  return (
    <span className="ws-chip" data-mode={mode} title={HINT[mode]}>
      {PERMISSION_WORD[mode]}
    </span>
  );
}
