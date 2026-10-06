# 005 — Security hardening (M4S): the Rule of Two

**Status:** shipped (M4S, PR #20). Next milestone after M4b, before M5.
**Added:** 2026-10-05, by the operator ("ship before more features").

## Asked for

- The builder never gets push credentials; it only edits the worktree.
- A small deterministic step opens the one PR, using gh with fixed args and no LLM.
- The reviewer is read-only forever.
- MCP servers are pinned by hash, tools are allowlisted, and network access from the sandbox is blocked except for named hosts.
- Linear, issue and PR text is untrusted: raw bodies are never interpolated into prompts that can run tools.

## Where Switchboard stands (2026-10-05, verified by the read-only audit `scratchpad/ro2-audit.md`; the spec will cite file:line)

| Point | Status |
| --- | --- |
| Builder has no push credentials | Built (M3c/M4): the GitHub token never reaches workers, and Core pushes the reviewed SHA. |
| Deterministic PR step | Built (M4 publication): Core plus `gh` with fixed args, journaled, and reconciled before any retry. |
| Reviewer read-only | Built (M3b roles, M4 detached checkouts, M4b stack reviewers): no `ask_orchestrator` for any review step. |
| MCP pinning and tool allowlist | Partial: MCP is strict (only the in-process Switchboard tool loads). Nothing is pinned by hash. Repo `.mcp.json` / Codex config coverage by the agent-config gate needs checking. Builders have no per-role tool allowlist. |
| Network egress allowlist | Gap: only the validation sandbox is offline by default. Agent runs, including the builder's shell, have open egress. |
| Untrusted text out of tool-capable prompts | Partial: the text is fenced and agents see a Switchboard-made title. But the builder reads the brief **and** has tools **and** network, which breaks the Rule of Two. Cutting egress fixes it. |

## Done looks like

1. **Egress allowlist per agent run.** Each role's network is limited to its model API endpoints plus the hosts a repo names (package registries). On the server this is enforced in the worker wrapper or namespace, never by a prompt. Laptop mode is best effort and doctor says so.
2. **MCP pinned.** Every MCP server a run may load is listed with its command and a content hash, and a mismatch refuses the start. Repo `.mcp.json` and `.codex/` config files fall under the agent-config gate.
3. **Per-role tool allowlists** for the planner, builder, reviewer and stack reviewer, recorded in the persona snapshot.
4. **Rule-of-Two check.** For each role, a test asserts it never holds all three of: untrusted input, sensitive access, and external communication or state change.
5. **Tracker tokens stay on the host** (already true for GitHub and Linear). Add a test so it stays true for every intake source.

## Egress design (outside reviewer's answer, 2026-10-05; binding for M4S)

- **One network namespace plus an allowlisting proxy per role**, not a single host firewall. The allowlist is by destination host, per role.
- **Reviewer:** almost no egress (model APIs only).
- **Builder:** pinned package and git hosts only.
- **Validation:** stays offline (it already does; builder egress is the gap).
- **Avoid:**
  - DNS that bypasses the proxy
  - wildcard registries
  - secrets in a proxy path the agent can read
  - trusting the model to "only call safe URLs"
