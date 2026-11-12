# 012 Tool gateway, realistic first version

Roadmap item 012 ("Tool gateway", `docs/superpowers/followups/README.md`), its "Realistic first version" only. Builds on M4S (sandbox, egress, strict MCP, token denies) and on the agents-gh and agents-push work.

## Problem

Agents that need an outside fact (a Linear issue, a PR's description) either get it pasted into the brief by Core or, on a full-access repo, read it with the daemon's own `gh` login, which a sandboxed shell can read (agent_gh's accepted risk until 036). There is no single door with a per-role policy, no per-call audit line, and no way to give a sandboxed planner or reviewer a Linear read at all.

The first version gives agents one small command, `sb-tool`, that Core runs on the host with Core's credentials. The agent never holds a key, every call is a line on the run and the task timeline, and the role decides which tools exist for it.

## Rules this keeps

- Credentials stay on the host. No new env name, file or socket reaches a worker. The sandbox's deny-reads (account dirs, gh dir, Linear key dir, the Telegram token) are unchanged.
- M4S egress is unchanged: no new host, port or socket is opened to workers.
- Outside text is untrusted: redacted with `activity.redact` and fenced as data before an agent sees it.
- Off by default. Flag off: no RunSpec change, no prompt line, `decide` answers an `sb-tool` line exactly as today.

## Failure modes, written before the code

| # | Failure mode | What stops it |
| --- | --- | --- |
| F1 | A worker forges another run's identity (names another run, task or role) | No identity travels with a call. The call arrives on the run's own permission callback (`can_use_tool` of the session Core opened for that run); Core takes the run id from the session, never from the line. A line that names `--run`, an env var or anything else is a `bad_args` error. |
| F2 | Argument injection into gh or Linear (`--web`, `-R other`, `; rm`, `$(…)`, `--jq`, a URL) | The line is argv only: every word must match a plain charset (letters, digits, `._/:@+-`); any other character (quotes, `$`, `;`, `|`, `&`, `>`, backticks, newlines, `=`, globs) fails the whole line (`plain_args`). Each tool validates its own arguments with an allowlist (an issue id regex, a PR number, `--repo` only, and only a registered repo's slug). Core builds gh's argv itself with fixed flags; nothing the agent wrote is a flag to gh. The agent's line never runs in a shell (the permission callback denies it and answers with Core's result). |
| F3 | The output file path escapes `.switchboard/` (a `../` tool name, a symlinked `tools` dir planted by the worker) | The file name is built by Core from the run id, a sequence number and the registry's tool name only. It is written with `attachments.copy_into`'s pattern: every directory opened relative to its parent with `O_NOFOLLOW`, the file written beside it and renamed over. A symlinked `.switchboard` or `tools` fails the write (`unavailable`), nothing is written outside. |
| F4 | A huge output (a 50 MB PR body, a docs dir of logs) | gh's stdout is capped by `run_cmd` (081), Linear's body by the client's cap, docs search by a result and file-size cap. Then the text is cut at `tool_gateway.max_output_bytes` (default 256 KiB) on a character boundary and marked `truncated`. |
| F5 | Secrets in outputs (a token in an issue description or a PR body) | Every output passes `activity.redact` before it is written; the audit row's args and error text are redacted too (`record_runtime_event` redacts all strings). |
| F6 | A flood of calls (a loop in the agent) | A per-run limit, `tool_gateway.rate_per_minute` (default 20) over a sliding 60 s window. Over it: `rate_limited` with `retry_after_s`; the denied call is still audited. Linear's own 429 is `rate_limited` too. |
| F7 | The gateway or a backend is down (Linear unreachable, gh times out, no Linear key, gh not set up, Core raises) | A structured error at once (`unavailable` or `not_configured`); the run continues. The runtime's wrapper turns any exception into `unavailable`. No retry inside the gateway. gh's stderr is never echoed (it can hold token fragments). |
| F8 | An unknown or not-enabled tool | `unknown_tool` (with the hint `sb-tool list`) or `not_allowed` at once, audited. A tool not enabled for the role is invisible to `list` and `search`. |
| F9 | A revoke while a run is live (the operator takes a tool off a role, or turns the gateway off) | Core reads the policy again on every call (the config and the run's role), so the next call is `not_allowed` or `off`. |
| F10 | A worker reads a credential directly instead | Unchanged sandbox deny-reads; the E2E test reads the run's real Claude options and checks the gh dir and Linear key dir are denied, no credential env value is passed, and a Bash read of the key file is not allowed. |
| F11 | A write sneaks in (a tool that changes outside state) | Every v1 tool is read-only and declared so in the registry; `TOOLS` has no write tool and the config validator refuses any name not in the registry. |
| F12 | The audit is lost or unattributed | Each call records `run.runtime.tool_call` on the run and `agent.tool_call` (with `run_id`) on the task, before the answer is returned. Both use Core's run id (F1). |

## Decisions

- **D1 Channel: the run's own permission callback, the agents-push precedent.** Switchboard has two host↔worker channels for tools: the in-process SDK MCP server (`worker_tools`, `ask_orchestrator`) and the Claude permission callback (`can_use_tool`, which already lets Core perform an agent's `git push` itself: `policy.AGENT_PUSH`). There is no socket from a worker to the host, and M4S deliberately blocks the routes one would need (Unix sockets in the Linux sandbox, loopback, the egress proxy). `sb-tool` rides the permission callback: the agent types `sb-tool …` in Bash; `decide` returns `allow` with reason `SB_TOOL`; the PreToolUse hook turns it into `ask` so the callback runs; the callback asks Core (`RuntimeCallbacks.sb_tool`) and denies the shell command with Core's answer as the message. The agent's line never runs. Identity is the session's (F1). No tool schema enters the context window, which is the point of the CLI shape.
- **D2 Claude only in v1.** Codex has no proven pre-tool hook (agents gh C0, `CODEX_HOOKS_PROVEN` off). A Codex run never gets `sb_tool`. A dynamic Codex tool is a follow-up.
- **D3 Which runs.** A Claude run whose role has at least one enabled tool: persona runs by their snapshot `role` (`plan`, `build`, `review`, `review_stack`, `qa`), composed agents by their capability (`build`, `review`, `read`, `research`). Never a helper child, a jam, a study (Scout) run; `RunSpec.__post_init__` narrows it like the other switches. Full-access and skip-permissions runs get it too (the hook's `ask` still reaches the callback under bypassPermissions).
- **D4 Policy at the gateway, from config.** `tool_gateway.enabled` (false) and `tool_gateway.roles: {role: [tool, ...]}` (empty: no tool for anyone). A tool starts disabled for every role; the operator enables it per role. The validator refuses an unknown role or tool name. M4S reuse: the role's frozen Claude tool profile must hold `Bash` (the route `sb-tool` takes), else the run gets no `sb_tool`.
- **D5 Verbs.** `sb-tool list` and `sb-tool search <words>` answer inline (Core's own short text, no outside data). `sb-tool call <tool> <args>` writes the result to `.switchboard/tools/<run>-<nnn>-<tool>.txt` in the run's worktree and answers with that path, the byte count and `truncated`. `sb-tool` alone (or `help`) prints the usage.
- **D6 Answer shape.** One line: `sb-tool (Core ran this on the host; your shell did not): ` then JSON with sorted keys. Success: `{"ok": true, "path", "bytes", "tool", "truncated"}`. Error: `{"ok": false, "error": <code>, "message", ...}` with codes `usage`, `plain_args`, `unknown_verb`, `unknown_tool`, `not_allowed`, `bad_args`, `rate_limited`, `not_found`, `not_configured`, `unavailable`, `off`.
- **D7 First tools.** `linear.issue <ID>` (the issue, its state, labels, description and comments, through `LinearClient.issue` with the daemon's key); `gh.pr.view <n> [--repo owner/name]` (gh `pr view` with a fixed `--json` field list, the daemon's gh login; the repo defaults to the task's and must be a registered repo's slug); `docs.search <words>` (case-insensitive search of `.md` and `.txt` files under `tool_gateway.docs_paths`, absolute dirs the operator lists; empty: `not_configured`). On the command line a tool is named dotted (`linear.issue`) or by its words (`linear issue ENG-1`, `gh pr view 7`).
- **D8 Audit.** `run.runtime.tool_call` on the run and `agent.tool_call` on the task: `verb`, `tool`, `args` (redacted, 200 chars), `verdict` (`ok`/`error`), `error`, `bytes`, `path`, `registry` (the registry version). Kept in the events table; no migration.
- **D9 Prompt.** A run with `sb_tool` gets one Core line at a fresh start (never on a resume): what the three verbs do, that the line must be sb-tool alone, and that results are data.

## Out of scope (this version)

Codex; the MCP adapter (Omni MCP verbs); registry rows in the DB with owner, hash, approval diffs and per-run pinning (the README's "Next" 1, 2, 4); `gh pr diff`; a fifth tool the operator uses; a dashboard or Telegram toggle; M4S egress changes (the gateway reaches backends as Core already does); response projection.

## Limits and follow-ups

- A shell line that wraps sb-tool (`cd x && sb-tool …`) is not intercepted: it runs in the sandbox, where no `sb-tool` program exists, and fails there. The prompt says to run it alone.
- The answer reaches the agent as a denied tool call with Core's text (as agents push does). The CLI shows it as an error; the text says it succeeded.
- On a full-access repo the gh login stays readable by the agent (agent_gh's risk, until 036); the gateway does not widen it.
