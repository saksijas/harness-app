<!-- Draft written by a Switchboard platform run on 2026-10-07 (planner t_d2b61ad130ce, summary only: its full plan file was lost) and recovered from its workspace or run log. Not reviewed: check it against main before building. -->

# Brainstorm + plan followup 012: tool gateway

t_d2b61ad130ce · done · plan

## Longest run message

I've written the design and the implementation plan for follow-up 012 (tool gateway). The main result is a recommendation that goes against what the follow-up asks for. Agents would call one built-in Switchboard tool, `sb_tool`, not an `sb-tool` shell command. You were on your phone, so I didn't stop to ask. I made that call myself and it's open question Q1 below. No product code was changed and nothing is committed.

**Why not a shell command.** The security hardening (M4S) deliberately blocks every route a command running inside an agent's sandbox would need to reach a local gateway:
- The Claude Linux sandbox blocks Unix sockets, and `/run` is hidden from workers.
- Workers can't use loopback, except to the egress proxy.
- The egress proxy refuses anything local.

Making a shell command work means weakening one of those, or adding new root-installed code to the proxy.

**What I recommend instead.**
- **One door, run by Switchboard itself.** Switchboard already passes agents a built-in tool this way (`ask_orchestrator`), so tool calls travel over the agent CLI's own connection to the daemon. No network or egress changes, it works the same on the server and the laptop, keys stay on the host, and each call is tied to its run automatically.
- **It still saves tokens the way you wanted.** The agent sees one small tool whatever the catalogue holds. It finds tools on demand with `list`, `search` and `help`. Results go to `.switchboard/tools/NNN-<tool>.txt`, redacted and marked as untrusted, and the agent greps the file.
- **The gateway core doesn't depend on how agents reach it,** so a shell command can be added later on top of it without redoing anything.
- **Policy works as the follow-up asks:**
  - Tools are defined in code and start disabled. You enable each one per role with `switchboard tool enable`.
  - When a tool's definition changes, its approval goes stale until you approve the new version. `tool show` prints the diff.
  - Each run keeps the tool list it started with. A revoke reaches running runs at once.
  - Unknown tools and bad arguments return a structured error immediately, and the run carries on.
  - Every call is a line on the run's timeline in the dashboard.
- **First tools:** `linear.issue`, `github.pr_view`, `github.pr_diff` and `docs.search`, all read-only.

**The plan.** 13 tasks in 7 waves, end-to-end tests first. It takes database migration 11 and works under the name MG. It also includes five live checks, one of which measures the actual token cost of having the gateway on.

**Other assumptions** (all listed in the design, each cheap to reverse):
- The orchestrator gets no gateway for now.
- Only read-only tools can be enabled.
- The gateway ships turned off.
- Enabling tools is CLI-only for now, with no dashboard or Telegram toggle.
- `docs.search` searches local folders you configure.

**Open questions:**
1. **Q1:** Is the built-in `sb_tool` OK instead of a shell `sb-tool`? If you also want a shell command for your own agents outside Switchboard, it becomes a later add-on.
2. **Q2:** Which fourth tool do you actually use: Sentry, logs, a read-only DB, Vercel or Slack?
3. **Q3:** Should `linear.issue` read any issue in the workspace, or only the task's issue and the ones it links to?
4. **Q4:** What should docs search cover: local folders (my assumption), the repo's own docs, or a hosted service?
5. **Q5:** Is a CLI command enough to enable a tool, or do you want a one-tap toggle now?
6. **Q6:** Should Codex roles (the reviewer by default) get the gateway now? It depends on Codex's experimental tool API, so I planned it behind a setting that is off by default.
7. **Q7:** Should every tool call also go to Telegram, or is the dashboard timeline enough?

For building it, I recommend a fresh agent and a fresh reviewer per task. Several tasks touch security-sensitive shared files, so independent review is worth the extra cost. Once Q1 is settled, the design's first step copies it into `docs/superpowers/specs/`.

Files are in `.switchboard/`:
- 012-tool-gateway-design.md
- 012-tool-gateway-plan.md