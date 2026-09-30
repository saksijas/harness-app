# Harness

Harness is a local orchestration system that turns an operator-admitted Linear issue into
reviewed, merged work. It keeps agents moving in fixed roles across isolated environments,
carries their completed work through independent review and merge, and surfaces to you only the
product and authority decisions that genuinely need a human.

## Architecture

The implementation groups responsibilities into Core, Agents, Environments, Connectors and
Console. The [agent-centered target design](docs/superpowers/specs/2026-09-12-agent-centered-harness-contract.md)
revises how these work together: models choose useful work, a small safety core owns commitments
and effects, and agents use compact context plus resumable operations. This is planned behavior;
see the [migration plan](docs/superpowers/plans/2026-09-12-agent-centered-harness-migration.md) and
[source refactoring audit](docs/superpowers/plans/2026-09-12-harness-implementation-refactoring-audit.md).

- **Core**: owns all durable lifecycle state (the SQLite journal, the private queue, worktree and
  restart leases, runtime activation). Core is the only component that may durably change
  lifecycle state.
- **Agents**: hold Seats and perform product or validation work inside one of four Role
  authority contracts (below).
- **Environments**: manage checkouts, native sessions and supervised process trees. The current
  implementation couples several of their ownership checks; the target design separates their
  lifetimes while preserving exclusive writers and authenticated execution.
- **Connectors**: translate Core's typed commands into calls against one external system, and
  translate that system's state back into Core's vocabulary.
- **Console**: presents one read model to a human and carries an operator decision back into
  Core.

Harness recognizes four durable Roles, independent of runtime, model, or vendor:

- **Coordinator**: admits explicitly assigned work, assigns capacity, resolves scheduling
  ambiguity, and escalates genuine decisions instead of guessing.
- **Builder**: decomposes a Work Item into Slices and integrates them into a Candidate; never
  creates a pull request or merges.
- **Reviewer**: independently reviews a Candidate, makes bounded mechanical fixes, drives CI to
  green, creates the sole pull request, and merges.
- **Validator**: runs harness-lane validation (the project's own test and verification surface),
  independent of product delivery.

### Deployment bindings

The table below is the current concrete binding of each canonical term to a runtime, model, or
mechanism. These names are deployment choices, not architecture, and they can change without
changing the roles or lifecycle above. See
the [historical v1 contract](docs/superpowers/specs/2026-09-08-harness-canonical-contract.md)
for the original terminology mapping, and the
[v2 contract](docs/superpowers/specs/2026-09-12-agent-centered-harness-contract.md) for future
architecture. Existing role authority and operating commands remain in force during migration.

| Canonical term | Current binding |
| --- | --- |
| Coordinator | Hermes Agent session |
| Builder | Claude Code lead on a Fable model |
| Reviewer | Codex merger on a Sol model |
| Validator | harness-lane lead |
| Environments | leased git worktrees plus supervised launchd processes and cmux surfaces |
| Connectors | Linear, GitHub, CircleCI, cmux, Photon |
| Console | the live browser dashboard (`/dashboard`) and the loopback operations console |

## Set up Harness

Harness is intended to be installed by a coding agent with the operator present only for
authentication and trust decisions.

### Give an agent this instruction

> Set up Harness on this Mac from this repository. Follow the supported setup sequence in
> `README.md`. Derive local paths and non-secret configuration where possible. Ask me only for
> account sign-in, missing credentials, Linear routing choices, and the first trust decision for
> the local `harness-control` channel. Keep secrets in macOS Keychain, keep local settings in
> ignored configuration files, and verify the running daemon, Orchestrator workspace, dashboard,
> Fable lead, and Sol connection before reporting that setup is complete.

### Supported setup sequence

1. Install the local prerequisites:

   - macOS
   - Python 3.13 and [uv](https://docs.astral.sh/uv/)
   - [Hermes Agent](https://github.com/NousResearch/hermes-agent)
   - Claude Code with at least one Claude Max profile
   - the Codex desktop app
   - [cmux](https://github.com/manaflow-ai/cmux)
   - Git and the GitHub CLI

2. Install Harness from the repository root:

   ```bash
   uv sync --python 3.13 --group dev
   ```

3. Create the local configuration from the checked-in examples:

   ```bash
   cp config/projects.example.yaml config/projects.yaml
   cp config/profiles.example.yaml config/profiles.yaml
   cp config/linear.example.yaml config/linear.yaml
   cp config/cmux.example.yaml config/cmux.yaml
   cp config/policies.local.example.yaml config/policies.local.yaml
   ```

   Configure the repositories Harness may manage, the available Claude Max profile directories,
   and the Linear teams and workflow states. The profile list is dynamic; it is not limited to
   the aliases in the example file.

   Two more example files are optional, not required for a first setup:

   - `config/hermes.example.yaml` copies to `config/hermes.yaml` only if you want direct Hermes
     wake delivery instead of the default polling fallback.
   - `config/providers.example.yaml` copies to `config/providers.yaml` only if you want to add
     the explicit, opt-in Bedrock provider route alongside first-party Claude Max.

   `config/roles.yaml` (the role topology: which roles exist, per which project) is already
   tracked in this repository; edit it directly rather than copying an example over it. Validate
   any change against your configured projects:

   ```bash
   uv run hermes-orchestrator roles validate --file config/roles.yaml \
     --projects-file config/projects.yaml --json
   ```

4. Complete the human-owned authentication steps:

   - Sign in to Claude Code separately in every configured profile directory.
   - Sign in to the Codex desktop app and GitHub CLI.
   - Store the Linear and GitHub tokens in macOS Keychain under the services
     `hermes-orchestrator-linear` and `hermes-orchestrator-github`, account `default`.
   - If a configured project uses CircleCI, store its token under
     `hermes-orchestrator-circleci`, account `default`.
   - Approve the exact local `harness-control` channel build once when Claude Code requests the
     trust decision.

5. Initialize and activate the local system. Run this block from the repository root so the
   deployment paths remain consistent:

   ```bash
   HARNESS_ROOT="$(pwd)"
   HARNESS_STATE="$HOME/.local/share/hermes-orchestrator"
   HARNESS_LOGS="$HOME/Library/Logs/harness"
   HARNESS_RENDERED="$HARNESS_STATE/rendered"
   HARNESS_BINARY="$HARNESS_STATE/bin/hermes-orchestrator"

   uv run hermes-orchestrator init

   uv run hermes-orchestrator deploy-render \
     --binary "$HARNESS_BINARY" \
     --config-repo "$HARNESS_ROOT" \
     --service-state-dir "$HARNESS_STATE" \
     --log-dir "$HARNESS_LOGS" \
     --output-dir "$HARNESS_RENDERED"

   uv run hermes-orchestrator deploy-install \
     --binary "$HARNESS_BINARY" \
     --config-repo "$HARNESS_ROOT" \
     --service-state-dir "$HARNESS_STATE" \
     --log-dir "$HARNESS_LOGS" \
     --rendered-dir "$HARNESS_RENDERED" \
     --launch-agents-dir "$HOME/Library/LaunchAgents" \
     --uid "$(id -u)" \
     --execute

   uv run hermes-orchestrator hooks-install
   uv run hermes-orchestrator runtime-activate --apply
   uv run hermes-orchestrator orchestrator-workspace ensure
   ```

   The generated launchd configuration keeps the daemon alive independently of cmux and agent
   sessions. `orchestrator-workspace ensure` creates or recovers the two-pane Coordinator
   workspace (the live browser dashboard on the left, the durable Hermes session on the right)
   if it is not already live.
   Display-title drift is repaired in place without restarting Hermes or advancing the
   workspace generation. An unavailable title or unconfirmed rename defers to the next
   maintenance check; the error reports the observed and expected title. Session identity
   and pane process checks still govern recovery.

6. In the same shell, verify the installation:

   ```bash
   uv run hermes-orchestrator deploy-status \
     --binary "$HARNESS_BINARY" \
     --config-repo "$HARNESS_ROOT" \
     --service-state-dir "$HARNESS_STATE" \
     --log-dir "$HARNESS_LOGS" \
     --rendered-dir "$HARNESS_RENDERED" \
     --launch-agents-dir "$HOME/Library/LaunchAgents" \
     --uid "$(id -u)" \
     --execute
   uv run hermes-orchestrator reconcile
   uv run hermes-orchestrator status
   uv run hermes-orchestrator duo-check --project your-project-key
   ```

   Setup is complete when the daemon is running under launchd, the two-pane Orchestrator
   workspace is visible in cmux, configured profiles pass their first-party authentication
   probes, and reconciliation reports no blocking finding. The daemon owns and recovers the cmux
   workspace; do not start a second daemon or workspace owner inside a pane.
   Use the [Builder/Merger duo check](docs/operations/duo-check.md) with an issue and full
   candidate SHA to prove an exact review handoff as well as endpoint health.

## Operating model

Every unit of work moves through seven durable stages, in canonical terms, ending in one of
three Remainders:

```text
Work Item -> Attempt -> Slice -> Candidate -> Verdict -> Delivery -> Completion Check
                                                                          |
                                                                     Remainder
                                                          (continue | follow_up | dismiss)
```

- **Work Item**: one operator-admitted Linear issue. The Coordinator admits it; nothing is
  discovered or claimed on its own.
- **Attempt**: one occupancy of a Work Item by a Builder or Validator Seat.
- **Slice**: one bounded internal unit of work inside an Attempt, settled against a declared
  file boundary before it can advance.
- **Candidate**: one coherent, reviewable unit of committed change at an exact frozen commit,
  emitted by the Builder (or the Validator, for harness-lane work).
- **Verdict**: the Reviewer's structured judgment on exactly one Candidate. A
  `corrections_required` Verdict returns to Attempt; an `approved` Verdict proceeds only through
  the Reviewer's own merge.
- **Delivery**: the merge plus any consequent runtime activation.
- **Completion Check**: reconciliation confirming the Work Item's queue and its Linear
  projection agree with Delivery, always producing a Remainder: continue, follow up with a new
  Work Item, or dismiss.

The Coordinator/Builder/Reviewer/Validator roles are implemented today, along with the queue,
cells, leases, Candidates, Verdicts, merge settlement, the Completion Check's completion barrier,
and channel delivery. The live browser dashboard (`/dashboard`, served by `serve-console` and
opened beside the Coordinator) renders the work graph from the live projection with inline task
editing and per-task delivery evidence; INFRA-357 retired the terminal status frame
(`dashboard --json` still prints the read-only status document).

The **full canonical lifecycle end to end, and the one-read-model rule** (Console and every
operator surface reading lifecycle state from the same durable projection, never a private copy)
are **Planned**, not yet fully delivered: `remote/serve.py` and `dashboard_sources.py` still
derive separate review projections today. That migration is tracked on the open program issues
INFRA-280 (make Core the sole lifecycle authority), INFRA-281 (make Seats and Runs
provider-neutral), INFRA-283 (unify effects and Connectors), INFRA-284 (build one read model and
make the web Console primary), and INFRA-285 (shadow, cut over, prove, and remove). Also
**Planned**:

- A fully operator-facing end-to-end Photon exchange covering deployment health, beyond the
  restricted command grammar already shipped.
- Further live-adoption trials that move remaining scheduling decisions onto the declarative
  role topology as their sole input.

See `docs/README.md` for the current roadmap and the specs this section summarizes.

## Capabilities

- **Explicit work control**: accepts only Linear issues you assign, keeps a private ranked queue,
  and projects only the intended assignee and workflow state back to Linear.
- **Project-level agent orchestration**: one persistent Builder lead per active project, multiple
  admitted issue lanes bounded by memory, disk, dependency, worktree, and account capacity, and
  isolated cells, sessions, and worktrees per project.
- **Independent review and merge**: a persistent Reviewer paired with each project, review
  without requiring the Builder to open a pull request, bounded mechanical fixes, and the sole
  pull request and merge owned by the Reviewer.
- **Durable coordination**: authoritative assignments, corrections, and transitions stored
  outside agent chat history; event-driven wakes instead of polling; recovery after daemon,
  worker, cmux, or machine restarts.
- **Subscription and resource management**: a pooled, configurable set of Claude Max profiles;
  Bedrock and API-backed providers as explicit, opt-in alternatives; admission gated on sampled
  memory, disk, load, and worker usage.
- **Operator visibility and control**: a two-pane cmux command center with a live dashboard, and
  a loopback operations console (optionally reachable over Tailscale) that can only `queue`,
  `reprioritize`, `retry`, `checkpoint`, `approve-stall`, `pause`, `resume`, `cleanup`, and read
  `status`, every mutation audited and confirmation-gated, with no shell, credential, or spending
  capability by construction.
- **Restricted messaging intake**: `photon-gateway` is a thin caller into that same policy and
  confirmation path over a closed grammar, for a single Keychain-allow-listed operator number.
  See [docs/operations/photon.md](docs/operations/photon.md) for its setup, grammar, and trust
  boundary.

## Documentation

The full documentation index, including the operator runbooks, the current roadmap, and
historical delivery evidence, is at [`docs/README.md`](docs/README.md).
