# 014 — Prompt-injection hardening beyond M4S

**Status:** idea (three items moved into M4S; the rest wait here)
**Added:** 2026-10-05, from the operator's research radar report
[`2026-10-05-prompt-injection-mcp-security`](../research/reports/2026-10-05-prompt-injection-mcp-security.md).

The report confirms that M4S matches where the field has converged: Rule of Two, a builder with no credentials, a deterministic publisher, egress allowlists, MCP pins. It also names the gaps that real 2026 attacks used. These are Comment and Control, Clinejection and GitInject (report findings 2–4 and 9).

## Moved into M4S (controller ruling, 2026-10-05)

1. **Agent setting sources are pinned per role.**
   - Today Claude runs with `setting_sources=["project"]`, so repo `CLAUDE.md`, `.claude` settings and hooks load. GitInject found config-file injection beats 7 of 9 models.
   - Instead: no project settings sources, auto-memory off, Codex project config untrusted.
   - Repo instructions come only from the **base-branch** copy, read by Core and put into the prompt as fenced data.
2. **A pre-PR exfiltration scan of the diff,** run before the deterministic `gh` step.
   - It looks for secret patterns after decoding base64 and hex, high-entropy blobs, new URLs and domains, and env or `ps`-shaped dumps.
   - A hit escalates to the operator and never publishes silently.
3. **Credential isolation, proven by a canary.**
   - The builder's shell must not read its own agent CLI's credentials, or any other process's `/proc/*/environ`.
   - Where the sandbox can't guarantee that, the gap goes on the live checklist with the fix.

## Still open (report "Candidate follow-ups")

| Idea | Size | Report |
| --- | --- | --- |
| Reviewer narrative isolation: judge the diff first with no builder summary, then check the builder's claims against the diff | S–M | #9 (Sevra-Bench) |
| Strip and flag hidden content in Linear/PR text (HTML comments, zero-width, bidi, tag chars, collapsed `<details>`), and show the operator an "agent view" | S | #10 |
| Approvals bound to the hash of the plan, diff or command, with expiry; no blanket "always allow" for state-changing steps | S | #12 |
| Append-only, hash-chained tool-call audit log per run (OWASP MCP08) | S–M | #11 |
| MCP pin drift: re-hash on `tools/list_changed`, show the operator a readable diff, one-tap rollback | S | #6, #15 |
| Install-script quarantine (`--ignore-scripts` by default) and vetting of new dependencies against advisory and malware DBs | M | #5 |
| Per-PR short-lived GitHub App tokens on Core | M | #2 |
| An end-to-end injection replay suite: seeded malicious issues, PR stacks, `CLAUDE.md` and tool descriptions run against the real pipeline | M | #13 |
| Size caps on untrusted input (denial-of-wallet). Partly built already: M4L briefs are capped at 32k characters | S | GitInject |

Tool gateway items (Code Mode CLI, response projection and redaction) are in [012](012-tool-gateway.md).

**Draft plans (agent-written, not reviewed):** [plans/followups/README.md](../plans/followups/README.md)
