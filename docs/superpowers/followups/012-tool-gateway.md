# 012 — Tool gateway: one host-side door for every external tool (CLI first)

**Status:** idea. It builds on M4S (005).
**Added:** 2026-10-05, by the operator. Inspired by Uber's MCP Gateway post (their numbers: 800+ MCP servers, 5000+ tools, a central gateway, AutoCrawler, and "Omni MCP" discovery) and by the "I replaced all my MCPs with a CLI, much faster, far fewer tokens" thread. These are third-party claims and have not been verified here.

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
