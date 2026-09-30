# INFRA-341: `harness` opens the coordinator + browser console workspace

## Outcome

Running `harness` opens or restores exactly one cmux startup workspace
with the coordinator terminal beside the browser operations console,
proves both Hermes services are available, and never silently undoes an
explicit system-off/wind-down (INFRA-330) or an explicit project pause
(`project_pauses`). Today's hand-written, 382-byte
`~/.local/bin/harness` only kickstarts or bootstraps the daemon's
launchd job; it never touches the operations console, never proves
anything is actually healthy, and is not rendered or installed by
`deploy-render`/`deploy-install` at all. This change replaces it with a
generated, deploy-owned launcher and gives the operator (and the
console itself) a clear, truthful picture of held/paused state.

## INFRA-603: `harness <subcommand>` is the CLI

With any argument the rendered launcher's first command is
`exec "<--binary>" "$@"`: `harness --help`, `harness credential list` and
every other `harness <subcommand>` run the CLI through the bootstrap and
never call `launchctl`, `curl` or `id`. Only a bare `harness` runs the
bring-up below (byte-for-byte the INFRA-341 body).

`deploy-install --harness-only` installs or upgrades ONLY the launcher
(target: `--harness-target`, default beside `--binary`), with no
launchctl, plist or serve step, so it never restarts the daemon. It may
replace an absent file, the plan's own bytes (replay: zero writes), the
hand-written 2026-09-14 kickstart shim (`LEGACY_KICKSTART_HARNESS_SHA256`),
the INFRA-341 rendering of the same deployment, or the identity the
install journal records for that exact claim; anything else refuses
`harness_conflict`, a symlink refuses `harness_not_regular_file`. The
new bytes land via a temp file and `os.replace` after the live digest is
re-checked; the journal's `mutate_install_harness` entry is written
`claimed` before and `installed` after, every other journal entry is
preserved, so a crash between the replace and the journal converges on
the next run. Pass the same `--harness-target` to `deploy-uninstall` and any
full `deploy-install` afterwards, or their journal validation refuses
`journal_foreign_entries`. `deploy-status` does not validate the
journal at all: without the flag it quietly probes the default
`--binary`-relative path instead of the one actually installed.

## What `harness` does, step by step

`harness` is a POSIX `sh` script rendered by
`hermes_orchestrator.deploy.launchd.render_harness` and installed at
`~/.local/bin/harness` by `deploy-install`, exactly like the existing
`hermes-bootstrap` entry script (`render_bootstrap`). Running it:

1. Sets the same operator `PATH` the bootstrap uses (`claude`, `uv`,
   `codex`, `git` all resolve).
2. For the orchestrator daemon (`com.josystem.hermes-orchestrator`),
   then the operations console (`com.josystem.hermes-operations`), in
   that dependency order:
   - Runs `launchctl print gui/$uid/<label>`.
   - If the job is already loaded, runs `launchctl kickstart` **without**
     `-k`. A `kickstart` with no `-k` against an already-running job is a
     no-op — it never kills a healthy daemon — and against a loaded but
     stopped job it starts it.
   - If the job is not loaded, runs
     `launchctl bootstrap gui/$uid <installed-plist-path>`.
   - Either call fails fast: a non-zero `launchctl` exit is propagated
     verbatim as `harness`'s own exit status, with a clear stderr line
     naming the label and the step (kickstart or bootstrap), before any
     further command runs — never silently overwritten by the next
     command's own status.
3. Waits, bounded (20 attempts at 0.5s apart — 10 seconds total), for
   `http://127.0.0.1:8787/healthz` to answer exactly HTTP 200. If it
   never does, `harness` prints a clear message naming the URL to
   standard error and exits non-zero rather than proceeding into a
   workspace whose console pane cannot possibly work.
4. Once the console is healthy, proves both launchd jobs are actually
   operable — not just that something answered the health port — by
   running `launchctl print gui/$uid/<label>` again for each label and
   requiring both that the command succeeds and that its output shows
   the job actually running (`state = running` with a `pid = <n>`, the
   exact fields real `launchctl print` output carries on this macOS).
   This is read-only: it never kills or restarts a job. A label that
   fails this check (loaded but not running, e.g. a stale or unrelated
   process still answering the health port while the real job failed to
   start) exits `harness` non-zero before the next step.
5. Only once both jobs are proven operable, hands off via `exec` to the
   durable bootstrap: `hermes-bootstrap orchestrator-workspace focus
   --wait 90 --json`. This is the same worktree-independent bootstrap
   the daemon's own launchd job execs through, so `harness` never
   depends on which checkout happens to be on disk. `focus` is
   NON-MUTATING: unlike `ensure`, which takes the workspace lifecycle
   fence and fails with "workspace lifecycle fence is held" against the
   fence the running daemon's own `daemon.lock` holds, `focus` reads the
   daemon-committed workspace binding without taking that fence, waits
   up to 90 seconds for the daemon's own reconciliation to commit one,
   focuses it exactly once, and exits non-zero otherwise. `harness`
   never calls `orchestrator-workspace ensure`. Because this hand-off is
   an `exec`, `harness`'s own exit status and printed output are exactly
   `focus`'s: its JSON is the last thing `harness` prints, and its exit
   code is `harness`'s exit code.

`harness` never runs `system-resume` and never touches project pauses.
It has no code path that can turn a deliberately-off system back on or
un-pause a project — see "How system-off and pauses are surfaced and
resumed" below. No token, cookie, or secret ever appears in the
rendered script, its arguments, or anything it prints; this is checked
by tests that scan the rendered bytes for the same forbidden-term list
`deploy/launchd.py` already enforces on every service argument
(`token`, `password`, `api_key`, `secret`, `keychain`, `signing`).

`harness` is installed and removed through the exact same
probe-before-mutate, journaled-ownership pattern as `hermes-bootstrap`
(see "Install and ownership semantics" below) — it is a second owned
launcher of the standard fleet, not a special case.

## Workspace layout

One cmux workspace holds two panes side by side:

- **Coordinator terminal** — the interactive session an operator (or an
  agent) drives Hermes from.
- **Browser operations console** — a browser pane open to
  `http://127.0.0.1:8787/`, the canonical Console component
  (`com.josystem.hermes-operations`'s `serve-console`, bound to
  loopback only). This is the same console the phone/tailnet remote
  path (`docs/operations/remote-access.md`) reaches over Tailscale
  Serve; `harness` simply gives the coordinator's own machine a local
  window onto it without any tunnel.

`orchestrator-workspace ensure --focus` is idempotent and safe to run
any number of times: a live workspace with both panes proven is adopted
unchanged; a dead or wrong pane is respawned into the exact same
surface (never duplicated); a dead or partial workspace is closed and
rebuilt under the binding's successor generation. `--focus` additionally
brings the resulting workspace to the foreground. This manual mutating
path exists for operator/no-daemon use; against a healthy running
production daemon it deterministically refuses (see "Focusing the
workspace without the fence" below) — the daemon's own
`OrchestratorWorkspaceOwner` is what actually runs `ensure()`, from its
startup and its bounded maintenance tick.

## Focusing the workspace without the fence (`orchestrator-workspace focus`)

Sol correction a2dcdd61 packet 1 (Critical): the production daemon
(`hermes-orchestrator daemon`) holds the single exclusive workspace
ownership fence (`acquire_workspace_fence`, the `<state-dir>/daemon.lock`
flock) for its entire lifetime. `orchestrator-workspace ensure --focus`
takes that SAME fence before it does anything else, so running it against
a healthy running daemon deterministically fails closed with exit 1 and
`{"error": "workspace lifecycle fence is held"}` — it can never be the
call a launcher execs on every "come back to Hermes" invocation.

`orchestrator-workspace focus [--wait SECONDS] [--json]` is the
non-mutating replacement: it NEVER takes the workspace fence and its
only cmux mutation is the final `focus_workspace` call. It:

1. Reads the daemon's own durably committed `cmux_surface_bindings`
   orchestrator row (`CmuxSurfaceBindings.active_orchestrator()` — the
   exact read `ensure()` itself starts from).
2. Verifies that binding's workspace is actually live
   (`live_workspace_uuids`) before ever focusing it — a stale/closed
   binding is never focused.
3. Proves the LAYOUT itself is complete (`_console_layout_ready`,
   Sol correction 5f9650ac packet 1): the binding's own bound surface
   is still live in that workspace as a `"browser"` surface whose URL
   origin matches the configured console origin (scheme+host+port —
   never the full URL, since the console's own login flow redirects to
   `/login`), AND a distinct coordinator surface exists. A partial or
   stale layout — the console closed, navigated to another origin, or
   no other surface left to be the coordinator — is never focused and
   never reported ready, no matter how live the workspace/binding
   otherwise are.
4. When no committed live binding exists yet, or its layout is not yet
   complete (a fresh daemon startup, a rebuild mid-flight, or the
   daemon's own reconciliation has not yet repaired a partial layout),
   polls that same durable read every 0.5s, waiting for the daemon's
   OWN reconciliation to commit/repair one, until `--wait` (default
   60s) elapses, then exits non-zero with `{"error": "<reason> after
   <n>s"}` — `<reason>` is `"no live orchestrator workspace binding"`
   when no binding is live at all, or the specific layout defect
   (missing console, wrong surface kind, wrong origin, or no distinct
   coordinator) when a binding is live but its layout is incomplete.
   `focus` never repairs the layout itself — repair is always the
   daemon's own `OrchestratorWorkspaceOwner` job.
5. On success, focuses the workspace exactly once and prints
   `{"workspace_uuid", "console_surface_uuid", "coordinator_surface_uuid",
   "generation", "focused": true}`.

Repeated or concurrent `focus` calls create nothing: every call is a
pure read (plus the final focus) of whatever the daemon has already
committed, so `harness` can exec this on every invocation without ever
risking a duplicate workspace, console, or coordinator pane.
`orchestrator-workspace ensure --focus` is kept unchanged for manual,
no-daemon operator use (e.g. a temp `--state-dir` smoke) — it is simply
never the call a launcher exec's into against production.

## Login flow

The browser console pane authenticates exactly like the phone/tailnet
path: opening `http://127.0.0.1:8787/` with no session cookie redirects
to `/login`, which accepts the operator passcode (`remote-auth-init`'s
one-time-displayed credential) and, on success, sets an `HttpOnly`,
`Secure`, `SameSite=Strict` session cookie and redirects to `/console`.
Every subsequent request is authenticated by that cookie; there is no
token, session id, or credential ever carried in a URL, a query string,
or a query parameter `harness` or the workspace lifecycle constructs —
the browser pane is simply pointed at `http://127.0.0.1:8787/` and the
existing cookie-session flow takes it from there. Logging out
(`POST /logout`) clears the cookie and returns to `/login`.

## Recovery when the console pane is closed or the layout is legacy

`orchestrator-workspace ensure` (extended with `--focus` for this
issue) is the single recovery contract for the whole workspace,
including the browser console pane:

- **Adopt**: both panes are live and prove their expected role (the
  coordinator's process lineage on one surface, the console pane's
  proven state on the other) — the workspace is left exactly as it is
  and focused.
- **Restore**: one pane is dead, wrong, or the console pane was simply
  closed by the operator — that surface alone is respawned into the
  same position in the same workspace. The coordinator pane is never
  torn down or duplicated to fix the other pane; role proof is always
  per-surface.
- **Migrate a legacy layout**: a workspace bound by an older recovery
  identity (predating the browser console pane) is recognized from its
  durable binding and brought forward to the current two-pane shape
  rather than abandoned or duplicated — the same durable
  `cmux_surface_bindings` row and title marker used since INFRA-191/209
  carries identity across the change.
- **Dead or partial workspace**: if neither pane is salvageable, the
  workspace is closed and rebuilt fresh under the binding's successor
  generation. Exactly one workspace and one coordinator pane exist
  afterward either way.

Recovering the console pane (missing, wrong-origin, or a legacy
terminal being migrated) never opens a browser pane blind (Sol
correction a2dcdd61 packet 3). Every path first scans the bound
workspace, fresh, for an already-live browser surface at the
configured console origin the binding does not already name — exactly
what a crash between a prior open and its durable rebind leaves
behind:

- **exactly one** such surface is adopted (rebound in place, no cmux
  mutation at all);
- **more than one** refuses deterministically, naming every candidate
  surface, and opens or closes nothing — the ambiguity is never
  guessed away;
- **none** found only then journals a durable open-intent
  (`external_effects`, adapter `orchestrator_console`) BEFORE the cmux
  open, and completes that same effect in the SAME transaction as the
  durable rebind — so a crash between the open and the rebind is
  exactly the "exactly one" case above on the next attempt, never a
  second, orphaned pane. Whatever the OLD bound surface was (a
  wrong-origin browser, or a legacy terminal being migrated) is closed
  only AFTER the new console pane is durably bound, never before —
  a refusal or crash mid-recovery therefore never leaves the workspace
  with no console pane at all.

The exact per-surface role proof (process lineage for the coordinator,
the equivalent live-state proof for the browser console pane) lives in
`orchestrator_workspace.py`; this document describes the contract
`harness` depends on, not its internals.

## How system-off and pauses are surfaced and resumed

**System off / wind-down (INFRA-330).** The operations console reads the
durable `system_operating_state` row
(`system_winddown.current_system_state`) on every status render and
`GET /api/status` call, and exposes `intent`, `phase`, `reason`, and
`execution_allowed`. Whenever `execution_allowed` is false (`intent` is
`off`, or the system is `winding_down`/`blocked`/`resuming`), the status
page renders a clearly visible held banner naming the exact phase,
intent, and operator-supplied reason. The banner text names the
supported resume path in plain language: the operator CLI action
`hermes-orchestrator system-resume`. INFRA-330 deliberately made
wind-down/resume an **operator CLI action, not a console intent** — the
console has, and must never grow, a button or form that resumes the
system; it only ever reports the state truthfully. `harness` itself
never calls `system-resume`: bringing the daemon's launchd job back to
a *running process* (kickstart/bootstrap) is not the same as bringing
the *system* back to the `on` intent, and `harness` never conflates the
two. A daemon revived by `harness` (or by launchd's own `KeepAlive`)
while the durable intent is `off` runs inspection-only, exactly as
`system_winddown.execution_allowed` already guarantees for every other
automatic start/restart path.

**Project pauses.** The status page and `GET /api/status` also list
every durable `project_pauses` row (`project_alias`, `reason`, `actor`,
`paused_at`). A paused project's entry links directly to the existing
`Resume project` console action (`RemoteIntent.RESUME`) — the same
allowlisted, CSRF-protected, typed-phrase-confirmed mutation path every
other console action already uses. Unlike system wind-down, resuming a
paused project already had a real console-native intent before this
change; INFRA-341 only makes a pause visible where it previously was
not, and points directly at the action that lifts it. No new mutation
path, intent, or policy grant was added.

## Acceptance checklist

Verify each item on the deployed candidate:

1. **`harness` opens or restores exactly one cmux startup workspace,
   never a duplicate.**
   ```
   harness
   cmux tree --all
   ```
   Confirm exactly one workspace matches the orchestrator's title
   marker, both before and after running `harness` a second time.

2. **The workspace has the coordinator terminal beside the browser
   operations console.**
   ```
   cmux tree --all
   ```
   Confirm two panes side by side: the coordinator's interactive
   session, and a browser pane open to `http://127.0.0.1:8787/`.

3. **Both Hermes services are available after `harness` returns.**
   ```
   hermes-orchestrator deploy-status ... --execute
   ```
   Confirm `probe_service_status` reports both
   `com.josystem.hermes-orchestrator` and
   `com.josystem.hermes-operations` loaded.

4. **The operations console answers healthy.**
   ```
   curl http://127.0.0.1:8787/healthz
   ```
   Confirm HTTP 200 with `{"code": "ok"}`.

5. **`harness` never kills a healthy running daemon and never
   silently undoes an explicit system-off/wind-down.** With the system
   deliberately wound down (`hermes-orchestrator system-wind-down`,
   advanced to `off` or left `blocked`/`winding_down`):
   ```
   harness
   hermes-orchestrator deploy-status ... --execute
   ```
   Confirm the daemon process is unchanged (no new PID from a needless
   kill-and-restart) and the console's status banner still reports
   `execution_allowed: false` with the same intent/phase/reason —
   `harness` must never have run `system-resume`.

6. **An explicit project pause is surfaced and resumable only through
   the existing console action.** With a project paused:
   - Open `http://127.0.0.1:8787/console` and confirm the pause (project,
     reason, actor, paused-at) renders with a `Resume project` link.
   - `curl` the authenticated JSON surface and confirm the same fields
     appear under `project_pauses` in the response body.

7. **The workspace lifecycle recovers without duplication and without
   secrets.**
   ```
   hermes-orchestrator orchestrator-workspace ensure --json
   ```
   Run once with the console pane closed by hand, and once against a
   pre-existing legacy-layout workspace; confirm the JSON result
   reports adoption/restoration (never a second workspace or a second
   coordinator pane), and confirm neither `harness`'s rendered script,
   its output, nor the `orchestrator-workspace ensure --json` output
   contains a token, cookie, or credential.

## Install and ownership semantics

`harness` is installed as a second owned launcher of the standard
fleet, mirroring `hermes-bootstrap` exactly:

- `deploy-install` probes the target path (`~/.local/bin/harness`)
  before ever writing to it: absent, or present with exactly the
  content this install would render, proceeds; any other content
  refuses `harness_conflict` and touches nothing.
- The install journals its claim over the harness path the same way it
  journals the bootstrap and every plist, so `deploy-uninstall` only
  ever removes a `harness` file this exact installation owns —
  presence at the expected path is never itself ownership evidence.
- A non-owning fleet (Photon, or a suffixed proof fleet) never installs
  or removes `harness`; it only proves the standard fleet's `harness`
  already exists with the expected content (`probe_harness_shared`),
  refusing `harness_missing` if it does not and `harness_conflict` if
  it disagrees.
- `deploy-render` writes the rendered `harness` file into its output
  directory alongside `hermes-bootstrap`; `deploy-status` probes its
  presence/absence the same way it already probes the bootstrap
  (`probe_harness_absent` for an owning fleet, `probe_harness_shared_absent`
  for a non-owning one).
- Leaving the harness target unconfigured reproduces every existing
  plan byte-for-byte — this is a strictly additive capability.
- **Preflight ordering.** Every potentially refusing probe — both
  launchers' own identity probes included — runs before either
  launcher's own `cp` (or any other mutation) in the plan. A harness
  conflict discovered on an install that also (re)installs the
  bootstrap can therefore never happen only after the bootstrap has
  already been reinstalled: the conflict refuses in preflight with zero
  `cp`/`rm`/`launchctl` commands run, and a preexisting bootstrap is
  left byte-for-byte untouched. (Prior to this correction, the bootstrap
  probe-then-mutate pair ran to completion before the harness was ever
  probed, so a late harness conflict's compensation could `rm` a
  bootstrap it had just finished reinstalling.)
- **Content-idempotent compensation.** Either launcher's install probe
  may proceed from a preexisting file whose content already matches
  exactly what this install would render (a content-idempotent
  reinstall), not only from absence. If a *later* step in the same
  install refuses — after that reinstall already ran — compensation
  never deletes the launcher path in this case: doing so would strand a
  launcher that predates this installation entirely. The write-ahead
  journal entry for that mutation records whether the file was already
  present before this attempt's own copy ran, so both an in-process
  rollback and a crash-and-restart recovery make the same decision:
  leave the (already-correct) bytes in place rather than removing them.

## Launcher recovery: crash before the copy itself (Sol correction 5f9650ac)

The write-ahead journal entry for either launcher's own `cp` is recorded
`claimed` *before* that `cp` runs, so a crash can land in the narrow
window between the write-ahead claim and the copy it describes — the
copy never executed at all. When that claimed entry also carries the
`pre_existing=true` write-ahead marker (an exact pre-existing launcher
found by the paired probe before the claim), a bare restart previously
refused `journal_claim_uncertain` forever, even though the untouched
pre-existing launcher was sitting there the whole time: the marker alone
was never trusted to prove anything, but recovery also never went on to
check what *would* prove it.

Recovery now reconciles presence first (the existing `test -e` probe),
then — only for a `claimed` row carrying `pre_existing=true` — proves the
CURRENT on-disk digest against the plan's own identity for that exact
step before deciding anything, exactly the same identity check an
`applied` entry's compensation already required. An exact match
terminalizes the claim without a single `cp`/`rm` against the launcher —
it is neither reinstalled nor removed — and the install continues.
Anything else (content that no longer matches, or an identity that
cannot be read) leaves the claim and the file exactly as found and
refuses `journal_identity_uncertain`, the same fail-closed outcome as
every other unverifiable identity in recovery. A claimed row *without*
the `pre_existing=true` marker (an initially absent launcher) is
unaffected: it keeps the unconditional `journal_claim_uncertain` refusal,
since presence alone still proves nothing about a mutation that was
never even attempted before.
