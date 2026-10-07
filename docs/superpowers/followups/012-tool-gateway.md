# 012 — Tool gateway: one host-side door for every external tool (CLI first)

**Status:** ready. It builds on M4S (005). Research-checked 2026-10-06; the new items are under "Next".
**Added:** 2026-10-05, by the operator. Sources:
- Uber Engineering, "Designing MCP Gateway: Uber's MCP Management Platform", https://www.uber.com/us/en/blog/designing-mcp-gateway/ . The operator pasted the full text. Uber reports "over 800 MCP servers and over 5000 tools".
- An X thread: "I've changed all the MCPs for a CLI, much faster" and "one CLI replaces 10 MCPs… token usage is much lower".

**Verified 2026-10-06** ([radar report](../research/reports/2026-10-06-symphony-and-uber-gateway.md)):
- The Uber article exists at that URL and is dated **2026-10-01** on the page (this file first said 2026-10-02, probably the date of the @UberEng post, which was not re-checked). Eight named authors.
- The 800 and 5,000 figures are Uber's own, from one post; other outlets repeat them. They are a vendor claim.
- Every Uber design point used below was found in the page text: tools disabled by default, owner-approved description diffs with rollback, Access Control System charter policies per caller actor type with per-tool overrides, PII redaction, rate limiting, user-token relay and third-party token exchange, Omni MCP's four tools, Response Projection, and `aifx` Code Mode as "the company default for MCP tool use in coding agents".
- **Two differences from how this file reads.** (1) The article has no audit log: it says only "built-in observability and security". The audit line per call below is Switchboard's own requirement, not Uber's. (2) Uber's policy is per caller actor type (human, service, agent), set per server with per-tool overrides. It never says "role"; per-role is Switchboard's refinement.
- The article does not mention prompt injection or sandboxing. It trusts tool responses apart from PII redaction. Switchboard keeps its own rule below: responses from outside are untrusted and fenced.

Still unverified: the X thread's claims ("much faster", "token usage is much lower"), and the "1,000 tools / 40% fewer tokens" figures that some third-party pages quote (not on Uber's page).

## The idea in Switchboard terms

Switchboard is already a small version of Uber's gateway:
- **Credentials stay on the host.** Agents never hold the GitHub or Linear tokens. Core makes those calls (push, PR, Linear write-back) with credentials that stay on the host.
- **No MCP from repos by default.** Workers run strict MCP and load only Switchboard's own in-process tool.

This follow-up makes the pattern general and explicit:
- **One gateway, run by Core on the host.** Every external tool an agent may use goes through it: Linear read, GitHub read, docs search, internal APIs later.
- **CLI first.** Agents call a small `sb-tool <tool> <args>` command over a local socket, the way they already use `git` and `gh`. That puts no tool schemas in the context window and costs fewer tokens than MCP. MCP remains an adapter where a client needs it.
- **Per-role policy at the gateway, not in the prompt.** Which role may call which tool with which arguments (the M4S tool allowlists), plus rate limits, an audit log per call, and secrets that stay on the host. The agent never sees credentials or routing.
- **Discovery on demand (the "Omni MCP" idea).** `sb-tool list` and `sb-tool help <tool>` load only the tool needed, so the context doesn't grow with the catalogue. Skills already work this way.
- **One place to pin and review.** A registry of tools with owner, version and hash replaces per-repo MCP servers. That fits M4S's hash pinning and makes the egress proxy simpler: agents reach the gateway, and the gateway reaches the world.

## Trade-offs to decide

- **CLI vs MCP.** CLIs are cheaper in tokens and agents know shells well. But a raw CLI bypasses tool-level permission prompts, so the gateway must be the enforcement point.
- **Scale.** Uber needed AutoCrawler because they have thousands of APIs. Switchboard has a handful, so a hand-written registry is enough for now.

## Done looks like

- **Gateway.** A Core-owned gateway with a CLI shim in every worker sandbox. It is the only route to external tools, enforced by M4S egress.
- **First tools.** `linear issue`, `gh pr view` (read-only) and a docs-search tool, each with per-role policy and an audit trail in the task timeline.
- **No secrets in workers.** Tests show no credential is readable inside a worker and every call is logged and attributed to a run.

## What Uber's article adds (and what Switchboard takes from it)

| Uber's design | Take for Switchboard |
| --- | --- |
| **Code Mode is their default for coding agents.** The `aifx` CLI has three commands: `mcp list`, `mcp search` and `mcp call`. Calls go through the gateway with no MCP server installed, and agents write output to files and grep only what they need. | **Yes, this is the core of 012.** `sb-tool list | search | call` writes results to the run's `.switchboard/` scratch, and the agent greps the file. Tool schemas never enter the context. |
| **Omni MCP:** `discover_server`, `discover_tools`, `get_tool_schema`, `invoke_tool`. Discovery is incremental. | **Yes, as the MCP adapter,** for clients that only speak MCP. Same four verbs, same policy behind them. |
| **"Discovery doesn't imply exposure."** Every tool starts disabled. The owner reviews and enables it, every description change is a config diff the owner approves, and there is rollback. | **Yes.** Tools in the registry start disabled. The operator enables a tool for a role. Description and policy changes are diffs behind the operator's approval, the same as the agent-config gate, with a recorded version to roll back to. |
| **Tool-level authorisation per caller actor** (human, service, agent), with server-level policy and per-tool overrides. | **Yes:** per *role* (planner, builder, reviewer, stack reviewer, orchestrator) and per tool, recorded in the persona snapshot (M4S's tool allowlists). |
| **Redaction of PII and sensitive data in tool responses.** | **Yes:** reuse `activity` redaction on every gateway response before the agent sees it. Responses from outside systems are treated as untrusted and fenced. |
| **Response Projection:** the agent asks for only the fields it needs, and the gateway trims the response. | **Later.** Cheap token savings once tools return large objects. Start with file output plus grep. |
| **Third-party servers:** the gateway relays the user token and exchanges it for the third-party token. The agent never holds either. | **Already our rule.** GitHub and Linear tokens stay with Core. The gateway generalises it: every credential lives on the host. |
| **Hot config reload:** the data plane refreshes from the registry with no restarts. | **Yes:** the registry is Core data, read per call. A running session should still keep the version it started with (see "Next", item 1). |
| **AutoCrawler:** IDL scanning plus LLM-written descriptions. | **No.** Switchboard has a handful of tools, so a hand-written registry is enough. |

## Revised first slice

1. **Registry and gateway.** A Core-owned tool registry (owner, version, hash, disabled by default, per-role enablement, diff and approve) and a gateway on a local socket that only workers can reach.
2. **The `sb-tool` CLI** in worker sandboxes, with `list`, `search` and `call`. Output goes to a file under `.switchboard/` and the command prints the file's path.
3. **First tools:** Linear issue read, `gh pr view` (read-only), and docs search, each with redaction and an audit line in the task timeline.
4. **M4S egress.** Workers reach the gateway and the model APIs only. The gateway is the one process that reaches tool backends.

## How it fits the operator (solo, one server, a few repos, phone-first)

Take the idea, not Uber's platform. Uber built theirs for hundreds of teams and thousands of APIs.

**What it gives the operator:**
1. **Agents never hold keys.** Every new tool works the way GitHub and Linear already do: Sentry, a read-only DB, docs, deploy status. A tricked agent can't leak a key it never had.
2. **Cheaper, faster agents.** Look a tool up only when needed, and grep results from a file instead of loading every MCP tool list into every run. That saves quota across accounts.
3. **One place to add a tool.** One registry entry, enabled per role ("the reviewer may read Sentry, the builder may not"). Every repo and agent gets it. There are no per-repo MCP configs to keep in sync, pin or audit.
4. **Visibility.** Each external call is a line in the task timeline on the phone.
5. **Simple egress.** Workers reach only the model APIs and the gateway, so the M4S allowlist stays tiny.

**Not needed at this scale:**
- AutoCrawler (5–15 hand-written tools are fine)
- owner workflows (the operator is the owner; "disabled until enabled" is a single tap)
- response projection (file output plus grep is enough)

**Realistic first version** (one small milestone after M4S):
- `sb-tool` in the worker sandbox, with `list`, `search` and `call`; output goes to a file
- tools:
  - `linear issue <id>`
  - `gh pr view` and `gh pr diff` (read-only)
  - `docs search`
  - one tool the operator actually uses: Sentry, logs, a DB, Vercel or Slack (to choose)

**Usable today, outside Switchboard,** for the operator's own Claude Code and side agents:
- **Prefer CLIs over MCP servers** where a CLI exists: `gh`, the Linear CLI, and `psql` with a read-only user.
- **One short skill per CLI**, covering how to call it, and to write large output to a file and grep it.
- **Keep credentials out of project config:** use the shell environment or the keychain.

This is Uber's "Code Mode" at a personal scale.

**Open:** which external tools does the operator actually use? Those become the first registry entries.

## Next

From the 2026-10-06 radar check, which compared 012 with Uber's article and with the host-side tool model in OpenAI's Symphony (`SPEC.md` §10.5, at commit `be10a1b`; [report](../research/reports/2026-10-06-symphony-and-uber-gateway.md)). Symphony runs tracker tools in the host and hides the token from the agent, as 012 does. In what I read it has no per-role policy, no per-call audit and no discovery step (not searched exhaustively), and its tools are broad passthroughs such as raw GraphQL (`linear_graphql`). Gaps worth adopting, each small:

1. **Pin the registry per run (S).** Symphony binds tool specs and settings "to one session snapshot"; a reload applies only to future sessions (`SPEC.md:1096-1098`). Uber puts every description change behind an approved diff. Record the registry version and hash in the persona snapshot when a run starts and use that version for the whole run. This replaces "read per call" above for running sessions. A policy edit then never changes what a running agent may call, and each audit line can name the version.
2. **Tool metadata (S).** Each registry entry states whether the tool can change external state, its scope, and its error behaviour (`SPEC.md:1115-1120`). The first tools are all read-only, so start with that flag; it gives the operator and the reviewer a one-glance view.
3. **Fail fast on an unknown tool (S).** `sb-tool call <unknown>` returns a structured error at once and the run continues, so a typo cannot stall a run (`SPEC.md:1083-1089`, `1113-1114`). Cheap.
4. **Server-level default with per-tool overrides (S, optional).** Uber sets policy per server, with per-tool overrides. A "linear: read" group enabled for a role in one setting keeps the config short as tools grow. Skip until the registry has more than a handful of entries.

Not adopted: Uber's AutoCrawler (already ruled out above), and its trust in tool responses (Switchboard fences them). Response Projection stays "Later". Uber describes it as the model adding a field of nested paths that the gateway uses to trim the response, which probably adds schema tokens to every call (my inference, not Uber's figure); file output plus grep avoids that.

**Draft plans (agent-written, not reviewed):** [plans/followups/README.md](../plans/followups/README.md)
