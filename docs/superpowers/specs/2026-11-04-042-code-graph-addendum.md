# 042 addendum: the code graph on today's Switchboard

Date: 2026-11-04. Amends [2026-10-29-042-code-graph.md](2026-10-29-042-code-graph.md).
Why now: the operator is prioritising productivity. Builders on jo-loans (big,
unfamiliar) spent about 1.15B cache-read tokens since Oct 28, much of it
exploring. A structural graph should make that exploration cheaper. The
operator said "don't wait on me", so the decisions below are defaults taken
in the build, each reversible in config.

## What changed since 2026-10-29

- **049 MCP install** shipped `mcp_installs`, `pin_one` and one loader: a
  run's `installed_mcp` (`Loaded` entries) is verified against its live pins
  at every open (`ClaudeRuntime._installed_servers`). A mismatch skips that
  one server, never the run.
- **057** slim wakes load no connectors or MCP for the orchestrator.
- **052/054** crew knobs: a tunable default can be registered as a knob.
- **056 Spend** records tokens per run; nothing yet says whether a run had
  a graph.

## What is installed here (checked 2026-11-04)

- **Grovekeeper is not installed** (`graphify-worktree-mcp` is not on PATH).
- **Graphify is**, as a uv tool: `graphifyy v0.9.32` (`~/.local/bin/graphify`
  and `~/.local/bin/graphify-mcp`, venv `~/.local/share/uv/tools/graphifyy`,
  Python 3.14). The `~/.claude/skills/graphify` skill is the same version.
- `graphify update <dir>` builds a structural graph with no LLM: 76 files,
  3162 nodes, about 3 s, writing `<dir>/graphify-out/graph.json`.
- `graphify-mcp` (graphify's own MCP server) has a **multi-project mode**:
  started with no graph at its default path, every tool takes a
  `project_path` and serves `<project_path>/graphify-out/graph.json`,
  reloading it when the file changes. It exposes the spec's seven graph
  tools plus `list_prs`, `get_pr_impact`, `triage_prs`.
- **The installed tool lacks the `mcp` extra**: `graphify-mcp` fails with
  "mcp not installed" until the operator runs
  `uv tool install --force 'graphifyy[mcp]==0.9.32'`. This build does not
  install it (no system-wide install); doctor's `code graph` line says so,
  and until then every run degrades to "no graph".

## Decisions (they replace G1, G2, G3, G5, G8, G9 where they differ)

| # | Decision | Why |
|---|---|---|
| A1 | **No Grovekeeper. Graphify itself:** the server is stock `graphify-mcp` in multi-project mode; Core rebuilds the graph. | Grovekeeper is not installed, pins `graphifyy==0.9.93` exactly and uses private upstream APIs. Graphify 0.9.32 already has what the graph needs. |
| A2 | **Config** `switchboard.yaml` `code_graph:` with `enabled` (default true), `server` and `builder` (absolute paths; default `~/.local/bin/graphify-mcp` and `~/.local/bin/graphify`), `build_timeout_s` (120), `rebuild_debounce_s` (30). Per repo `code_graph: true` in `repos.yaml`. | Command paths in Core config, never in a repo (G1). |
| A3 | **Pinned with 049's machinery, per repo.** At daemon start Core pins the server (`mcp_pins.pin_one`) under the scope key `@code_graph:<alias>` for each graph-mode repo, runtime `claude`: command sha256, no arguments, env `GRAPHIFY_BACKEND=none`. `hash_files` refuses a command inside any agent-writable root. A run gets the server as one more `Loaded` entry in `RunSpec.installed_mcp` with the scope's pins merged into `installed_pins`, so the **one loader** (`_installed_servers`) verifies it at every open. No second loader. | The brief: use the existing pin machinery. The definition carries no worktree path (it would change per run and name an agent-writable path), so one pin serves every worktree of the repo. |
| A4 | **Graph mode set by Core:** `add_repo` (chat and `repo add`) writes `code_graph: true` in the new entry while `code_graph.enabled`; existing repos opt in by hand. Core adds `graphify-out/` to the clone's `info/exclude` at add and at daemon start. It does **not** write `harness.knowledgeMode` (no Grovekeeper reads it, and it would touch the guarded `.git/config`). | G3, G7 without the dead key. |
| A5 | **Who gets it:** Claude builders and planners only: a run whose persona role and step are `plan` or `build` (the connectors' rule), not a helper, Scout, jam or Pair run; and composed `build` and `read` agents. Never a reviewer, research agent, validation, stack review or orchestrator wake (057's slim wakes load none). Codex runs: none in this slice (049's installs are Claude-only too). | The operator: "for builders and planners, not orchestrator wakes". |
| A6 | **Only the seven graph tools, only the run's own worktree.** `policy.decide` allows `mcp__code_graph__<tool>` for the seven graph tools when `project_path` is exactly the run's worktree, and denies the PR tools and any other path, before the skip-permissions and full-access allows. | The server runs as the worker, outside the Bash sandbox: without the path check it would read another task's checkout. |
| A7 | **Rebuild under a lock on a fingerprint change, in Core.** Before each allowed graph call the Claude hook awaits `code_graph_fresh(run_id)` (bounded wait, 45 s): Core fingerprints the worktree (HEAD, `git status --porcelain -z`, size and mtime of each listed path, the builder's size and mtime), and when it differs from `graphify-out/.switchboard-fingerprint` and no rebuild of that worktree ran in the last `rebuild_debounce_s`, it takes an `flock` in `<state>/code-graph/` and runs `graphify update --force <worktree>` (env: `PATH=/usr/bin:/bin`, `HOME=<state>/code-graph/home`, `GRAPHIFY_BACKEND=none`; nothing else) with `build_timeout_s`. A failed build keeps the last good graph. The first build starts in the background when the server loads. | Grovekeeper did this inside its server; graphify's server only reloads. Core already runs as the daemon and owns the state dir. |
| A8 | **Knob:** `code_graph.rebuild_debounce_s` [10..300] is registered with crew (054). Nothing else is: the paths are security-relevant, the timeout is a safety cap. | The brief: only real tunables. |
| A9 | **Prompt line** (G8): appended to the system prompt only when the server loaded: "A code graph of this checkout is served by the `code_graph` MCP tools (query_graph, get_node, get_neighbors, get_community, god_nodes, graph_stats, shortest_path). Pass project_path "<worktree>" on every call. Use it before wide greps." | One line; the exact path the policy checks. |
| A10 | **Quiet failure** (G9): a missing or unpinnable server, a refused pin or a failed build never fails a run. The runtime records `run.runtime.code_graph_unavailable` (reason) or `run.runtime.code_graph_loaded`; doctor's `code graph` line says what is missing and the fix. | The graph is a helper, not a gate. |
| A11 | **Measured:** migration **41** adds `runs.code_graph` (NULL: not offered; 0: offered, not loaded; 1: loaded), set from those two events. | So Spend can compare tokens per build with and without it (below). |

## Measurement plan (G10, with 056)

1. After the operator installs the `mcp` extra, run one week as is
   (jo-loans in graph mode via `code_graph: true`).
2. Compare build runs of the same repo grouped by `runs.code_graph`
   (1 vs NULL/0): median cache-read and total tokens per run (056's
   `agent_usage`/run usage), turns, and the rate of runs that end `done`.
   A query: `SELECT r.code_graph, ...` joined with the run usage rows.
3. Keep it on if tokens per build drop by 10 % or more with no drop in
   success; if worse, set `code_graph.enabled: false`. The frozen eval set
   on and off (G10) stays the stronger check, run when the eval quota
   allows; this slice does not run it.

## Rule of Two

Unchanged from the spec: the server reads the checkout the role already
reads, writes only `graphify-out/` (excluded from git), makes no network
call (`GRAPHIFY_BACKEND=none`, the PR tools denied) and gets no secret (its
env holds one key). The rebuild runs as the daemon on repo code: graphify
parses files with tree-sitter and runs no repo code (accepted; noted as a
risk if a graphify upgrade adds introspection that executes a build tool).
The evaluator row for `code_graph` is not added in this slice.

## Not in this slice

Codex, the eval run on and off, Grovekeeper's incremental mode, the evaluator
row, an attention item for `code_graph_unavailable` (it is a run event and a
doctor line).
