# INFRA-394 stage 3: the command surface

Stage 3 of the staged Hermes-to-Harness rename (INFRA-394): *"a `harness`
launcher and `harness-command` intent entry as first-class names, with
`hermes-orchestrator` and `hermes-command` kept as aliases; environment
variables and hook commands likewise."* Stage 1 (the control channel's
display name and the prose) is a sibling change; stages 4 (durable
protocol constants) and 5 (package, distribution, paths) are untouched
here.

> **Corrected by the critique of 16181e8e (F1/F2).** This stage first
> printed `harness ...` and trusted `harness` as the CLI. That was wrong
> before stage 5: on this host and on every seat, bare `harness` resolves
> to `~/.local/bin/harness`, the INFRA-341 bring-up script, which ignores
> its arguments and runs `launchctl kickstart -k` on the orchestrator, so
> an agent following a printed "Clears with: harness ..." RESTARTS THE
> DAEMON. `<state-dir>/bin/harness` is the same bring-up program, and the
> `harness` console script lives only in the runtime venv, which is not on
> any seat's PATH. The operator has decided (INFRA-394 comment) that in
> stage 5 bare `harness` keeps running bring-up and `harness <subcommand>`
> becomes the CLI through one dispatching program. Until then:
>
> * **Printing.** Everything printed for an agent to type says
>   `hermes-orchestrator ...` (`command_names.render` / `argv`, backed by
>   the one constant `command_names.CLI_LAUNCHER`, which stage 5 flips).
>   The argparse `prog` is `hermes-orchestrator` and the alias epilog is
>   gone.
> * **Trusting.** `command_names.is_launcher` accepts only
>   `hermes-orchestrator`; path matchers (the provisional-permit gate's
>   `BashTargets.launchers`, `cmux.managed_route_prefix_length`, the
>   work-guard retirer, `_is_our_hook`) compare exactly against
>   `hook_install.stable_launcher_path` (or byte-exactly, for
>   `_is_our_hook`). `launcher_paths`, `is_launcher_in`,
>   `same_launcher_path`, `canonical_argv` and `same_command` were
>   deleted; `is_command_ref` reads only the legacy reference that
>   `command_ref` writes.
> * **Kept.** The `harness` console script entry (venv-only, harmless),
>   the `harness-command` alias on the intent subparser, the env
>   dual-read/dual-write, and the review gate recognising `harness
>   reviewer-fix` (a pure tightening: recognising the launcher there can
>   only turn "safe" into "gated").
>
> The tables below record what the stage originally did; where they say
> `harness ...` is printed or `bin/harness` is trusted, read the rules
> above instead.

The stage originally rested on one distinction:

* **Printing.** Anything this package prints for a human or an agent to
  TYPE -- a clearing command in a refusal, a runbook line, a
  `next_command` -- said `harness` (now `hermes-orchestrator`, see above).
* **Comparing.** Anything that MATCHES a command somebody else wrote
  accepted BOTH basenames (now the legacy name and exact paths only, see
  above).

## What gained a Harness name

| Surface | Before | After |
| --- | --- | --- |
| Console script (`pyproject.toml`) | `hermes-orchestrator` | `harness` **and** `hermes-orchestrator`, same entry point |
| CLI program name (`argparse prog`) | `hermes-orchestrator` | `harness`, with a one-line epilog naming the alias |
| Strict JSON intent entry | `hermes-command` | `harness-command`, with `hermes-command` as an argparse `aliases=` entry on the same subparser |
| Printed clearing commands, refusal texts, runbook snippets, `next_command` tuples | `hermes-orchestrator ...` | `harness ...` |
| Environment variables the runtime READS | `HERMES_MMDFLUX_BIN`, `HERMES_GRAPH_SELECTED_NODE`, `HERMES_ORCH_SEAT` | `HARNESS_*` first, `HERMES_*` second |
| Environment variables the runtime SETS for a child pane | `HERMES_ORCH_SEAT` | both spellings written |

The printed-command flip covers `cli`, `account_switch`, `reviews`,
`worktree_relocation`, `review_seat_lane`, `migration_gate`,
`administrative_wake_delivery`, `processes`, `seat_packet_wakes`,
`lead_rotation`, `provider_routes` and `hook_relaunch`.

Internal PROSE in `src/` (docstrings and comments that mention
`hermes-command` or `hermes-orchestrator` while explaining a code path)
is deliberately untouched: it is not a command anyone types, and
rewriting it would put a large, conflict-prone diff across files this
stage otherwise does not need to open.

## The one canonicalisation

`src/hermes_orchestrator/command_names.py` is the only module that
spells a launcher basename. It exports the two names, the two intent
subcommand names, the two environment prefixes, and these helpers:

| Helper | Answers |
| --- | --- |
| `is_launcher(token)` | is this `argv[0]` our launcher, under either name (basename only) |
| `is_launcher_in(token, dir)` | ... and does it live exactly in this directory |
| `same_launcher_path(token, launcher)` | the exact configured path, or the same directory under the sibling basename |
| `launcher_paths(dir)` | both spellings inside one `bin/` |
| `canonical_argv(command)` / `same_command(a, b)` | two command strings are the same invocation of ours |
| `command_ref(sub)` / `is_command_ref(ref)` | the DURABLE transition reference (still the Hermes spelling) and how to read one written under either name |
| `render(*words)` / `argv(*words)` | a command to print, always `harness ...` |
| `env(suffix)` / `env_names` / `export` | `HARNESS_*` first then `HERMES_*`; writes both |

### Every matcher it now backs

| Matcher | File | Rule |
| --- | --- | --- |
| `_is_our_hook` | `hook_install.py` | byte equality, else `same_command` -- a `settings.json` hook written with either spelling is recognised as ours, so an install never writes a duplicate beside it |
| `is_review_gate_hook` | `hook_install.py` | already spelling-independent (subcommand suffix / module fragment); now asserted both ways |
| `_is_stable_launcher_work_guard_hook` | `hook_install.py` | `same_launcher_path(tokens[0], launcher)`; a foreign directory is still never retired, under either name |
| `_stable_launcher_from_commands` | `hook_install.py` | shape-only (absolute `argv[0]`), so it already answered for both; asserted both ways |
| `_LAUNCHERS` / `_prove_launcher` | `codex_ponytail_guard.py` | `frozenset(LAUNCHER_BASENAMES)`: `harness reviewer-fix` is gated exactly like `hermes-orchestrator reviewer-fix` |
| `classify_bash_mutation` | `claude.py` | `is_launcher(token)`; the NAME it returns stays `command_ref(...)` (durable) |
| `classify_provisional_bash` | `handoff_permits.py` | `is_launcher(executable)` for the program test, `targets.launchers` for the trust test, `command_ref` for the counted reference |
| `BashTargets.launchers` | `cli.py` | `launcher_paths(<state-dir>/bin)` -- both files, this state dir only |
| counted-transition prefix test | `cli.py` | `is_command_ref(counted_ref)` instead of a literal prefix |
| `managed_route_prefix_length` | `cmux.py` | `is_launcher_in(tokens[0], <state-dir>/bin)` -- a stored `managed_launches.command` parses under either name, from this state dir only |
| `stable_launcher_path` | `hook_install.py` | new: the ONE place the installed launcher's FILE NAME is spelled |

One deliberate exception inside the guard: `harness` is **not** added to
`codex_ponytail_guard._REACHES_GIT`'s trigger word set. "Harness" is an
ordinary English word in this codebase, and the comment above that regex
records a measured regression from exactly this mistake (`fish`). The
guarded act is reached through its own subcommand instead --
`reviewer-fix` is now a trigger word -- so `harness reviewer-fix` is
gated while "the test harness passed" is not. This is the one matcher
that still recognises `harness` after the critique fold, because there it
only gates more.

## What stayed, and why

* **Installed hook commands.** `hooks-install` still binds every hook to
  `<state-dir>/bin/hermes-orchestrator` (`hook_install.stable_launcher_path`).
  Changing the installed command is a re-install that rewrites live
  `settings.json` files for every seat; that is a stage-5 activation with
  its own rollback, not a side effect of this stage. Every matcher above
  now accepts the other spelling, which is exactly what makes that later
  flip safe.
* **`<state-dir>/bin/harness` is NOT the CLI, and stage 3 did not make it
  one.** The brief asked for the stable launcher to be rendered as
  `bin/harness` beside `bin/hermes-orchestrator`. That name is already
  taken by a different program: `deploy/launchd.render_harness` (INFRA-341)
  renders a service-bringup script -- it kickstarts/bootstraps both
  launchd jobs, waits on `/healthz`, then `exec`s
  `orchestrator-workspace focus` -- and `cli._deploy_harness_target`
  installs it at `PurePosixPath(args.binary).parent / "harness"`. With the
  documented production `--binary`
  (`README.md`: `HARNESS_BINARY="$HARNESS_STATE/bin/hermes-orchestrator"`;
  `docs/operations/photon.md:258`) that resolves to
  `<state-dir>/bin/harness`. Writing the CLI shim there would not merely
  add a name: `deploy/lifecycle.plan_install` claims that exact path under
  `mutate_install_harness` with a content identity, and its paired
  `probe_harness_state` refuses when the file exists with different
  content. So the change would either refuse the install or silently
  replace a live, journaled, operator-facing launcher. (This note first
  claimed that the `harness` console script delivers "an operator types
  `harness` and gets the CLI". That is false on the deployment host: the
  console script lives only in the runtime venv, and bare `harness` on
  PATH is the bring-up script -- critique of 16181e8e, F1.) **Operator
  decision (made, INFRA-394 comment):** in stage 5 bare `harness` keeps
  running bring-up and `harness <subcommand>` becomes the CLI through one
  dispatching program; until then nothing prints or trusts `harness` as
  the CLI.
* **Durable protocol constants.** `HERMES_*_READY` packet kinds, the
  `actor="hermes"` event literals, the `HERMES_LEAD_WAKE` envelope and the
  `hermes-orchestrator <sub>` transition reference recorded against a
  permit are stage 4. The transition reference keeps its spelling and is
  READ through `is_command_ref`, so a reference recorded by either side of
  this stage counts once.
* **Package, distribution, paths.** `hermes_orchestrator` the Python
  package, the `hermes-orchestrator` distribution name (including
  `uv sync --reinstall-package hermes-orchestrator`), the
  `~/.local/share/hermes-orchestrator` state directory and the launchd
  labels are stage 5.
* **The keep-list.** `$HERMES_HOME` and `hermes chat` are the Hermes
  Agent's own documented surface (a third-party runtime), and the
  `hermes` runtime adapter value keeps its name. `HERMES_HOME` is
  therefore NOT dual-read.
* **`HERMES_CONTROL_*`.** The control-channel environment is written by
  `channel_hub.ChannelLauncher.generate` and read by `builder_seats` and
  `profiles`. Renaming the readers without the writer is a half-change,
  and the writer is stage 1's file. Left whole for stage 1.
* **`post_merge` and `runtime-activate`.** These spawn
  `uv run --project <artifact> hermes-orchestrator ...` against an
  activation artifact that may predate the `harness` console script, so
  they keep the old name. `channel_restore` likewise constructs a resume
  command naming `<state-dir>/bin/hermes-orchestrator`, the file that
  actually exists.

## Inventory delta

Measured with `python3 tools/harness_rename_inventory.py`. The committed
baseline was captured at `9bdce72`, before this lane merged `origin/main`;
`--check` failed on the merge alone (fourteen classes grew, none of them
by a rename), so the first commit of this change recaptures the counts on
the merged tree. The delta below is stage 3's own, measured against that
recapture.

| class | stage | before | after | delta |
| --- | --- | ---: | ---: | ---: |
| `stage3_hooks_and_launchd` | 3-command | 55 | 52 | -3 |
| `stage3_env_vars_src` | 3-command | 118 | 115 | -3 |
| `stage3_cmux_markers` | 3-command | 2 | 1 | -1 |
| `stage3_hermes_command_surface_src` | 3-command | 37 | 36 | -1 |
| `stage3_env_vars_tests` | 3-command | 399 | 409 | +10 |
| `stage5_package_import_sites_src` | 5-package | 2167 | 2179 | +12 |
| `stage5_package_import_sites_tests` | 5-package | 5121 | 5137 | +16 |
| `stage5_state_dir_path` | 5-package | 52 | 53 | +1 |

Every other class is unchanged, including `stage3_mcp_control_channel`
(stage 1's), every stage-4 class and every keep-list class.

The four classes that GREW are all new code whose job is to keep both
names working, not the footprint moving around:

* `stage3_env_vars_tests` (+10): the compatibility tests must spell the
  `HERMES_*` names they prove are still read. A test that asserts the
  fallback cannot avoid naming it.
* `stage5_package_import_sites_src` (+12) and
  `..._tests` (+16): one `from hermes_orchestrator import command_names`
  per file that now routes a matcher through the canonicalisation, plus
  the new module and the new test file. Stage 5 rewrites every one of
  these mechanically.
* `stage5_state_dir_path` (+1): the new test's stand-in state dir is
  production-shaped on purpose.

`tools/harness_rename_inventory.py` gained one exclusion: files matching
`docs/infra-394-*`. A stage's notes exist to say which names moved and
which stayed, so they necessarily spell both; counting them makes the
footprint appear to grow every time a stage explains itself, exactly the
reason the script already excludes its own inventory and baseline. The
baseline is regenerated in the last commit of this change, so stage 4
inherits the tighter numbers.


## Review contract: `deploy-install`'s launcher rendering

Stage 3 changed no deploy code. The contract below is the one that holds
today and that the stage-5 flip must preserve; it is stated here because
the launcher's name is what stage 3 is about.

* **Entry.** `hermes-orchestrator deploy-install --binary <path> --config-repo <path>
  --service-state-dir <path> --log-dir <path> [--rendered-dir <path>]
  [--launch-agents-dir <path>] [--execute]`. Without `--execute` it plans
  and mutates nothing.
* **Files written.** Exactly two launcher files, both under the operator's
  `--binary` directory: the worktree-independent bootstrap at
  `--binary` itself (`deploy/launchd.render_bootstrap`: reads
  `<state-dir>/runtimes/ACTIVE`, falls back to the durable config clone,
  `exec`s `uv run --project "$PROJECT" hermes-orchestrator "$@"`), and the
  service-bringup launcher at `<--binary dir>/harness`
  (`render_harness`). Plus the rendered plists and the install journal.
* **Identity.** Each launcher is claimed under a content identity: the
  SHA-256 of the rendered script (`_deploy_bootstrap_script`,
  `_deploy_harness_identity`). Ownership is the standard fleet only
  (`args.fleet == "standard" and args.label_suffix == ""`); a non-owning
  fleet emits read-only `probe_bootstrap_shared` / `probe_harness_shared`
  proofs and never claims or removes either file.
* **Replay.** Content-idempotent. Both launcher probes
  (`probe_bootstrap_state`, `probe_harness_state`) run BEFORE either
  mutation, so a conflict is discovered before anything is written; a
  re-run against identical content re-claims without changing bytes. The
  journal (`<rendered-dir>/install-journal.json`) is validated against the
  plan the SAME inputs produce before any evidence exists, so uninstall
  can never remove a resource this plan never emitted.
* **Refusal.** A launcher that exists with foreign content refuses
  (`probe_*_state` conflict) before any mutation; a malformed or foreign
  journal refuses `UnrecoverableJournal` / `ForeignJournal` before a
  dry-run plan is even built; a non-owning fleet with an absent shared
  launcher refuses `missing_code`. Nothing is written on any of these.

## Caveats

`claude.classify_bash_mutation` now recognises the launcher only at
command position -- the segment's first word after `NAME=value`
assignments and `env` / `uv run` wrappers -- and only as
`hermes-orchestrator` (critique of 16181e8e, F4), so `echo harness
candidate-ready` and `ls hermes-orchestrator candidate-ready` are not the
transition. The `git` checkpoint branch still scans every token, as it
did before this issue.

The provisional-Bash permit gate (`handoff_permits`) is unaffected by
that: it only ever reads `tokens[0]`.

### A pre-existing failure on this lane

`tests/test_handoff_permits.py::test_launcher_option_vocabulary_matches_the_real_parser`
fails on this lane **before** any stage-3 edit (reproduced against the
pre-change commit): the `candidate` subparser gained `--correction` and
`candidate-ready` gained options that
`handoff_permits.LAUNCHER_OPTION_VOCABULARY` does not list. That is the
provisional-Bash gate's closed option vocabulary drifting from the real
parser -- a merge-induced defect, not a naming one, and left for its own
change.
