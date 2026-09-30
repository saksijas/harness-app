# INFRA-398 — the Ponytail review gate, bound to the Reviewer seat on every runtime

Rebuild of the first candidate (`3bd70c2a`) after the critique in
`artifacts/agent-orchestration/infra398-critique-3bd70c2a.md`, taking
its F2 alternative.

## Contract

One sentence: **every managed profile carries the review gate, and the
seat's launch environment decides whether it gates anything.**

* **The binding.** `hook_install._HOOK_SPECS` gains one entry —
  `("PreToolUse", "Bash", "review_gate", "PreToolUse:Bash")` — so the
  gate is installed by exactly the path every other Hermes hook is
  installed by: `_canonicalize_binding`, the atomic validated write,
  idempotence, the `ProfileHookReport`, `hooks-verify`. No flag selects
  it, no lane is named at install time, and there is no retire.
  A managed `HookInstaller` that is handed no `review_gate` derives it
  from `cmux_hook` — the same bare launcher base every other binding is
  built on — because there is nothing lane-specific to configure. A
  classic install never installs it at all.
* **The decision.** `codex_ponytail_guard.review_lane_hook_command` is
  what gets installed:

      [ "${HARNESS_LANE_ROLE:-}" = review ] || exit 0; exec <launcher>
      --repo-root R --state-dir S review-gate

  Two layers, both deliberate. The shell test is the cost bound and is
  load-bearing, not an optimization: a Builder fires a
  `PreToolUse`-on-`Bash` hook on every Bash tool call, and the
  non-review path is one `/bin/sh` fork (**measured ~6 ms per call** on
  this host). Past the shell test, the launcher-bound `review-gate`
  costs the full `cli` import (0.6–0.8 s measured here, plus `uv run`);
  only a review seat's Bash calls pay that, under a 30 s hook timeout.
  `cli`'s `review-gate` subcommand forwards to
  `main(["hook", "--review-lane-only"])`, which makes the same decision
  again inside the process, before stdin is read or any repository is
  touched, so a command installed without the shell prefix still gates
  only a review seat.

  A broken ACTIVE artifact, or a rollback to a runtime that predates
  `review-gate`, makes the hook exit 2 (`uv`'s own errors and argparse's
  "invalid choice" both exit 2), which BLOCKS every Bash call on a review
  seat — the same exposure `subagent-gate` already has for Agent calls.
  The clearing command is `hermes-orchestrator runtime-activate --apply`
  (`cli.py:1748`, `:1757`; dispatched at `cli.py:19078`), run from a
  checkout that HAS `review-gate`; a genuinely broken artifact is
  reinstalled with `deploy-install --execute`. Re-running `hooks-install`
  writes the same hook command and clears nothing. Builders are shielded
  by the shell prefix.

  The binding names the **stable launcher**, like every other hook this
  installer writes, never the installing daemon's own `sys.executable`:
  the daemon runs `uv run --project "$ACTIVE"` out of a rotating runtime
  artifact (`deploy/launchd.render_bootstrap`), so an interpreter-pinned
  command written into `settings.json` would break on the next runtime
  rotation. `tests/test_cli.py::
  test_hooks_install_binds_every_event_to_the_stable_launcher` already
  guards exactly this and still covers the gate.
* **The variable.** `cmux_surfaces._managed_launch_env` — the one place
  a managed launch environment is composed, and one that already knows
  the lane at its call site — exports `HARNESS_LANE_ROLE=review` for the
  review lane and **nothing at all** for any other lane, so every other
  lane's launch env, stored resume command and recorded launch row are
  byte-identical to before. A `restart-stalled-lead` or `adopt-hooks`
  respawn rebuilds the env prefix from the seat's binding row
  (`lead_restart.production_managed_launch_evidence` reads `lane_role`
  beside `profile_alias`), and `cmux.managed_resume_env_prefix` carries
  the one optional token, so a respawned review seat keeps the lane —
  including one whose stored command predates the token. A hand-launched
  Reviewer exports the same variable; the exact line is in
  `docs/operations/role-runtime-switch.md`.
* **Drift.** `hook_install.is_review_gate_hook` matches our own
  `review-gate` subcommand token, or `REVIEW_GATE_FRAGMENT` (the guard
  module's dotted path — the interpreter-pinned spelling Codex uses per
  session and an early candidate wrote here) — never the exact command
  string. The pre-write sweep in `_install_one` retires a gate under any
  other path or spelling, so an install under an old path followed by
  one under the current path leaves **exactly one** entry. This is the rule `LEGACY_HOOK_FRAGMENTS`,
  `_is_stable_launcher_work_guard_hook` and
  `_cmux_equivalent_command_matches` already use for the same reason.
* **Visibility, not refusal.** `verify_managed_registration` requires
  exactly one gate with the right timeout. A review seat launched from a
  profile whose `settings.json` lacks the gate entry is **ungated**, and
  nothing reports that on its own. It is visible on demand: `hooks-verify`
  prints the diagnostic and names `hooks-install` as the clearing
  command, and `adopt-hooks` and `restart-stalled-lead` on that seat's
  cell answer `SETTINGS_INVALID` (as `lane-intent` does for a development
  or harness seat) — all display-only, none gates work. Rollout step:
  re-run `hermes-orchestrator hooks-install` after this merges, then
  `adopt-hooks --project P --session S` for the running MANAGED
  Reviewer; quit and relaunch a hand-launched one with the variable
  exported; Builders need nothing for this gate. Nothing on any launch
  path can refuse a seat.
* **Codex is untouched.** `session_guard_config` still binds the bare
  `hook` mode, which still gates unconditionally — Codex binds the guard
  per *thread*, so it already knows it is the review thread and the lane
  check is the Claude seat's concern, not the guard's.

## Why the environment and not settings state

The first candidate wrote the entry into an alias's `settings.json` when
it was leased to a Reviewer and stripped it again when the same alias
went back to a Builder. That made the settings **file** carry the role.

This installer had already settled the same question the other way, one
packet earlier, for the managed/unmanaged distinction — `cli.py` around
the `MANAGED_HOOKS_ENV` definition: *"the SAME settings.json now serves
both launch modes of a profile, so this env check — never the settings
file itself — is what tells them apart at run time."* INFRA-398 is the
identical shape, one axis over (role instead of launch mode), and the
critique's F2 named it.

It was also the root cause of two of the critique's findings. **F1**: the
retire half matched a byte-identical command, so the first interpreter
path change (a rebuilt venv, a rotated runtime checkout, an INFRA-406
reseed) left a Builder gated by a Reviewer-only hook that no Harness
command could clear — the exact fail-closed-without-a-clearing-command
state the operator rules forbid. **F3**: a plain post-upgrade
`hooks-install` silently un-gated every profile. Both are gone by
construction: presence is uniform, so there is no asymmetry to get
wrong, and the only thing that varies is one environment variable the
launch already knows.

Deleted: `set_review_lane_guard`, `_strip_command`, `_with_guard_status`,
`review_profiles`, `--review-profile`, the `hooks-install` semantic
change, and the suppressed install/retire call on the launch path.

## Deliberately not built

* **A verdict precondition.** The gate is over the Reviewer's own
  uncommitted edits, not over its verdict. Tying `submit-review` to a
  recorded Ponytail pass is a different mechanism with a different
  failure mode.
* **A plugin declaration.** Nothing checks that `ponytail@ponytail` is
  installed. The prompt says what to do in both cases and says never to
  claim a pass that did not run.
* **A launch refusal.** The ticket's "a missing plugin refuses the
  launch" is not built, on the operator rule: a refused Reviewer launch
  is a fail-closed state whose only clearing action is outside Harness,
  and `ReviewSeatRecovery` would retry it forever. What replaces it is
  the on-demand **visibility** above (`hooks-verify`); nothing reports a
  gate-less review seat automatically.
* **A security boundary.** A seat can `env -u` as easily as it can edit
  its own `settings.json`. This is a guardrail against an honest mistake,
  on both runtimes.
* **A `HARNESS_LANE_ROLE` column in `managed_launches`.** The recorded
  env is verified against the recorded command by
  `hook_adoption._managed_env_applied`, which reads the two existing
  columns. Adding a third would be a migration for no new proof: the
  resume-prefix token is already in the recorded command text.

## Reconcile note for INFRA-406 (seat-private credentials)

**Nothing lane-specific is written to `settings.json` any more**, so
406's seat-private `managed_settings_installer` needs no special case
for INFRA-398: it seeds and re-seeds one uniform managed settings file
per seat store, exactly as it would without this change. The role
travels in the launch environment, which 406 composes anyway. The first
candidate would have needed 406 to know which seat store currently seats
a Reviewer and to rewrite it on every lease change; that requirement is
gone.

## Second critique (`a0fd84e3`)

`artifacts/agent-orchestration/infra398-critique2-a0fd84e3.md`. No
Critical; what changed:

* **A2 — a production respawn stripped the lane.**
  `lead_restart.production_managed_launch_evidence` built the env with no
  `lane_role`, so `restart-stalled-lead` and `adopt-hooks` resent a
  review seat's command without `HARNESS_LANE_ROLE=review`. The builder
  now reads `lane_role` from the same binding row it reads
  `profile_alias` from, as `adopt_prior_seat` already did. Tests:
  `test_production_respawn_keeps_the_binding_rows_lane`,
  `test_adopt_hooks_respawn_keeps_the_binding_rows_lane` (a development
  row's env, command and launch row are asserted unchanged).
* **A1 — the promised visibility did not exist.** No lane finding is
  raised for a gate-less review seat; those sentences are deleted.
  `hooks-verify` now also prints `verify_managed_registration`'s
  diagnostics and names `hooks-install` (display only; its exit code
  still answers the Stop-callback count alone).
* **M1/M2** — the cost and launcher-failure sentences above are
  corrected.
* **M3** — `managed_resume_command_max_length` counts the optional lane
  token; the token comparison is one expression; one test drives
  `cli.main([... "review-gate"])` end to end (block, allow, fail open).
* **T1** — `_hooks_install` no longer passes `review_gate=` (the
  installer derives the identical string), and the guard-binding test
  keeps only its module allowlist. The lane decision is still made in
  exactly two places (shell prefix, `--review-lane-only`).

## Correction 7aab5ce7 packet 1

`artifacts/agent-orchestration/` correction `7aab5ce7`, Critical:
**"The Reviewer seat this hook exists for is not gated after following
the runbook."** `hooks-install` iterates `config/profiles.yaml`
(`max-a`..`max-d`); the live `agent-orchestration` Reviewer runs on
`/Users/josystem/.claude-max-e`, whose `settings.json` has
`.get("hooks") -> None`. Three review rounds, four gated profiles, and
the one seat the gate exists for ungated.

### What the durable state actually records (the design finding)

Checked before choosing a mechanism, against the live state database
(`~/.local/share/hermes-orchestrator/state.db`, read `mode=ro`):

* the profile ALIAS of a review seat **is** durable —
  `worker_bindings` rows `state='active'` on
  `reviewer-seat:agent-orchestration` and `reviewer-seat:pr2-reboot`
  both name `max-e`, and a managed lane also leaves a
  `profile_leases` row at `lane_role='review'`;
* that profile's **config directory is recorded nowhere**.
  `worker_bindings`, `profile_leases`, `project_cells` and
  `managed_launches` (migration 0078: `settings_sha256`, no path) carry
  no directory, and `config/accounts.yaml` deliberately maps the
  *stored login* directories (`~/.claude-accounts/<alias>`), which no
  seat ever launches from and which the write guard protects.
  `config/profiles.yaml` is the one alias -> launch directory map.

So the install set cannot be *completed* from state without inventing a
table, and no table was invented. Both halves of the required
correction are implemented instead:

1. **The seat-bind check (the enforcement).**
   `reviewer_seats.refuse_missing_review_gate` reads the profile's own
   `settings.json` through the ONE existing checker — extracted as
   `hook_install.review_gate_diagnostics`, which
   `verify_managed_registration` now calls for its own gate block, so
   `hooks-verify` and the seat bind can never disagree — and raises
   `ReviewerSeatRefused("review_gate_missing")` with zero writes. It
   runs in `ReviewerSeatRegistry.register_in` before the first write
   (and before the replay return, so an ungated seat is never
   re-confirmed), and again as a pure pre-read in
   `ReviewSeatRecovery._relaunch` right beside `refuse_builder_account`,
   so the managed lane never launches a real Claude it will then refuse
   to register. **Refuse, not journal-as-ungated**: the clearing command
   (`hermes-orchestrator hooks-install`) is runnable by an operator or a
   Builder seat — it is not blocked by the review gate — so a refusal
   has a supported clearing step and needs no new durable state.
2. **The install-set report (the discovery).** `hooks-install` now also
   reads `reviewer_seats.review_seat_profile_aliases` (active worker
   binding of every `reviewer-seat:*` cell, plus every `review`-lane
   lease) and prints one finding per alias it could not cover, naming
   the exact repair (list the alias + `config_dir` in
   `config/profiles.yaml`, re-run, `hooks-verify --profile ALIAS`,
   relaunch); the command still exits 0 for them (critique F7 —
   `hooks-install` is itself the clearing command other fail-closed
   states name, so it must exit clean once everything it manages
   installed, and the seat-bind refusal is the enforcement). Exit 1
   stays for a Stop conflict, a failure of what this command wrote. The read is a
   `mode=ro` sqlite connection guarded by `exists()` — never
   `Database.open`, which would create the file and could refuse a
   live database whose schema is ahead of the running runtime.

No new flag was added: `hooks-verify --settings PATH` already verifies
an arbitrary settings file, and `config/profiles.yaml` is the supported
way to bring a profile under `hooks-install`.

### Review contract

**Operation A — `reviewer-seat register` / the managed review lane's
registration (changed).**

* *Entry point*: `cli._reviewer_seat_register` ->
  `ReviewerSeatRegistry.register` -> `register_in`; and
  `ReviewSeatRecovery._relaunch` -> `_install` -> `register_in`
  (plus the same pure read before its launch).
* *State change*: unchanged on success (one `worker_bindings` row +
  `worker_binding.bound` + `reviewer_seat.registered`). The new check
  adds **no** write of any kind, on any path.
* *Identity checks*: the existing ones (`session_invalid`,
  `profile_invalid`, `profile_unknown`, `builder_session`,
  `session_managed_elsewhere`, `builder_profile_shared`) plus the gate:
  the alias is resolved to its config directory through
  `config/profiles.yaml` only, and `<config_dir>/settings.json` must
  register exactly one review-gate hook under `PreToolUse`/`Bash` at its
  exact timeout. Alias -> directory comes from the same file the alias
  list comes from, so the two can never name different profiles.
* *Retry/recovery*: pure retry. Nothing is written, so re-running after
  `hooks-install` is the whole recovery; the managed lane retries on the
  next tick with zero residue (it refuses **before** the lease row and
  the launch).
* *Refusal*: `ReviewerSeatRefused("review_gate_missing", detail)`, zero
  writes, exit 1; the detail names the settings path, the failing
  diagnostic, `hermes-orchestrator hooks-install`, `hooks-verify
  --profile ALIAS` and the relaunch. On the managed lane the SAME
  condition is a reported OUTCOME instead
  (`ReviewSeatOutcome(project, "review_gate_missing", detail)`, critique
  F3): `start-lane --lane review` exits 1 printing that detail, and the
  daemon tick — which suppresses exceptions — reports it every tick
  instead of swallowing it. With no `config/profiles.yaml` at
  all (or an alias outside it, which `profile_unknown` already refuses
  whenever the file exists) nothing is known and nothing is refused —
  the same fail-open `known_profiles` already has, rather than a second
  refusal no command could clear.
* *Cases*: **normal success** (gated profile registers as before);
  **replay** (identical `(session, alias)` still returns the existing
  seat with zero writes — but only while the profile is still gated:
  `test_a_seat_on_a_de_gated_profile_is_never_re_confirmed`); **stale
  input** (`--expected-generation` unchanged); **competing mutation**
  (unchanged: the check is a read outside the seat's own rows, and the
  write lock still serializes two registrations). **Interrupted
  external action**: the external action here is `hooks-install`, whose
  own atomic replacement is INFRA-195's contract — a half-written
  settings.json is not observable, and a settings file this check cannot
  parse reports the gate MISSING (critique F4: `_settings_document`
  guards `json.loads`, so an unparseable file yields the typed
  `review_gate_missing` refusal that names `hooks-install`, instead of a
  `JSONDecodeError` traceback out of `reviewer-seat register`). **Follow-on transition**: none; a refused
  registration leaves the channel, packages and pair exactly as they
  were.

**Operation B — `hooks-install` (changed).**

* *Entry point*: `cli._hooks_install`.
* *State change*: unchanged — the same idempotent per-profile
  settings.json merge for exactly the `config/profiles.yaml` profiles.
  The new report writes nothing and opens the state database read-only.
* *Identity checks*: an alias is matched to the install set by NAME, the
  same identity `profile_leases`/`worker_bindings` record; no directory
  is ever guessed for an alias the configuration does not map.
* *Retry/recovery*: idempotent; re-running after the named repair
  installs the gate and the finding disappears.
* *Refusal*: none of its own for the seat findings — they print on
  stderr (and as `ungated_review_seats` in `--json`) and the command
  exits 0 (critique F7). Exit 1 is the existing Stop-conflict failure
  only. A missing or too-old state database yields no
  findings rather than failing the install.
* *Cases*: **normal success** (nothing holds a seat outside the file);
  **replay** (idempotent); **stale input** (a `retired` worker binding
  is not read — only `state='active'` rows and live review leases);
  **competing mutation** (a read-only snapshot; a seat registered a
  moment later is reported by the next run, and the seat-bind refusal is
  what actually gates it). **Interrupted external action** and
  **follow-on transition**: not applicable — the report is a pure read
  and triggers no transition.

### Runbook

`docs/operations/role-runtime-switch.md`, INFRA-398 section: the
"nothing here ever refuses a launch" paragraph is corrected (a launch is
not refused; a seat **bind** is, with the typed reason), the rollout step
now spells out the `config/profiles.yaml` -> `hooks-install` ->
`hooks-verify --profile ALIAS` -> relaunch sequence for a hand-launched
Reviewer on an unlisted profile, and a new **"Who runs it: not the
blocked seat"** paragraph states that a review seat whose runtime rolled
back cannot run its own clearing command — every one of its Bash calls,
`runtime-activate` included, hits the same hook and exits 2 — so it is
run from a Builder seat or an operator shell with `HARNESS_LANE_ROLE`
unset. `test_the_runbook_states_the_gate_rollout_and_who_clears_a_blocked_seat`
asserts all three.

### Tests

* `tests/test_hook_install.py`:
  `test_hooks_install_reports_a_review_seat_profile_outside_profiles_yaml`
  (the live shape: four listed profiles installed, the seat's `max-e`
  reported, exit 1, no invented directory) and
  `test_hooks_install_gates_a_review_seat_profile_once_it_is_listed`
  (the named repair works). Both drive `cli.main` against a real
  migrated state database whose `worker_bindings` row is the durable
  seat record.
* `tests/test_reviewer_seat_flip.py`:
  `test_register_refuses_a_profile_whose_settings_lack_the_review_gate`
  (refused `review_gate_missing`, whole-database equality before/after,
  then the real `hooks-install` clears it and the same command
  succeeds), `test_a_seat_on_a_de_gated_profile_is_never_re_confirmed`
  (the replay path is gated too, still zero writes) and the runbook
  assertion above.

### Caveat

A Reviewer on a profile that is not in `config/profiles.yaml` is refused
`profile_unknown` (the pre-existing refusal), not `review_gate_missing`:
the harness cannot read a settings.json it has no path to. Listing the
alias is therefore the first step of the documented repair, and it is
what makes both the gate install and the gate check possible at all —
so that refusal now carries the repair itself (critique F8), composed by
`reviewer_seats.review_gate_listing_repair`: the one place that sentence
is spelled, and the same one `hooks-install`'s finding uses.

## Correction 7aab5ce7 packets 2 and 3

Both packets are Important; packet 3 is the code change and packet 2
rides on it.

**Packet 3 — the gate matches argv, not words in the text.** The
recognizer fired a whole-text `commit|push` trigger and then rejected
any multi-line input, any backquote and any `$(` outright, before
tokenizing. So a Reviewer could not quote its own verdict: on a CLEAN
tree `submit-review ... --correction "$(cat corr.txt)"` exited 2 with
*"git commit is blocked: command substitution cannot be proven safe"*,
the same command split over two lines exited 2 with *"git push is
blocked: multi-line shell input cannot be proven safe"*, and a read-only
`git log --format='%h commit %s' $(git merge-base HEAD main)..HEAD`
exited 2. The phrasing-rule alternative the correction offered was
rejected: a rule that forbids a Reviewer from quoting the gate's own
messages is a workaround for an over-broad matcher, not a contract.

What the recognizer does now (`codex_ponytail_guard`):

* `_scan` splits the input **quote-aware** into logical lines (unquoted
  newlines separate, a trailing `\` joins) and lifts out every command
  substitution and backquote, replacing each with one opaque
  `_SUBSTITUTION_MARK`. A newline or a `$(` inside a single-quoted
  argument is data; `$(` inside double quotes really does open a command
  context, and is recursed into separately.
* Each line is tokenized and split into simple commands exactly as
  before, and `_classify_segment` decides each segment **from its
  command word**. A segment whose command word is an ordinary program
  (`hermes-orchestrator submit-review`, `gh`, `python3`, `grep`) is safe
  no matter what its arguments contain. That is the whole fix.
* The structural blocks that cannot be attributed to any segment — an
  unmodeled operator (subshell, background `&`, a here-STRING `<<<`) and
  untokenizable text — still fail closed, but only when `_reaches_git`
  finds a word that could *be* the command (`git`, a shell,
  `cd`/`pushd`/`popd`, `hermes-orchestrator`). Prose in a quoted argument
  is not.
* A heredoc is no longer one of them (critique F5). The premise that
  "no per-line analysis can tell heredoc data from a command" was wrong:
  the delimiter token that ends the body is right there in the text, so
  `_scan` consumes the body and returns it as DATA. A Reviewer writing
  prose that mentions a commit now passes on a dirty tree and on a clean
  one. What the line itself still proves decides the rest: a heredoc
  feeding a shell (`sh <<EOF`, `bash -s <<EOF`) is a script with no
  provable `-c`, so it is an opaque command gated on the review (see
  below) rather than data; an UNQUOTED delimiter means the body is
  expanded before the command sees it, so a substitution inside it is
  analyzed exactly like any other; a delimiter the gate cannot read
  literally (`<<$DELIM`) leaves the `<<` operator in the line and fails
  closed; and the bodies are unioned into the fast path's text, so a
  body naming a guarded verb is still analyzed.
* A command substitution still blocks when the recursion finds a guarded
  invocation **inside** it (`echo $(git push origin main)`), and a
  substitution mark inside a guarded git invocation's own arguments
  still blocks (`git commit -am $(date)`). An unexpanded command name
  (`$(cat x) commit`, `$CMD commit`) or `-C`/`--git-dir` value always
  blocks. `git log ... $(git merge-base ...)` passes because argv[1] is
  literally `log`, a known-safe builtin — the substitution is proven to
  be an argument.
* `_TRIGGER` is kept, extended with `reviewer-fix`, demoted to a
  permissiveness fast path — never a reason to block — and, after
  critique F2, tested AFTER tokenization, against the tokens (unioned
  with the raw text and the heredoc bodies). Keeping it is still right:
  deleting it would *add* over-blocking, because a text that names no
  guarded verb passes today even when its structure is unprovable. But
  the justification for testing it on the RAW text was false, and the
  critique proved it: `git c'o'mmit -am x`, `git pus\h origin main` and
  `reviewer-'fix'` each named a guarded operation the raw regex could
  not see while `shlex` reassembled it one line later. Two cases keep
  the fast path honest: an input whose scan is structurally unbalanced
  is judged on the raw text (there are no tokens to judge), and a
  command position holding a word that executes text which is NOT in
  the input at all (`eval`, `.`/`source`) turns the fast path off
  entirely — `. ./do.sh` reaches `git commit` with no guarded word
  anywhere in it. Those words are then GATED on the review like a
  commit, never refused on a clean tree. `exec` is the opposite case and
  is CONSUMED: it
  replaces the shell with the very command that follows, so `exec git
  commit` classifies as `git commit` and is gated on the review instead
  of blocked (critique F1). `eval`, `.`, `source` and `find` join the
  unmodeled exec wrappers, and `uv`/`uvx` are consumed like `command`
  so `uv run hermes-orchestrator reviewer-fix` — the invocation
  `README.md` documents — is gated (critique F10).

**Packet 2 — `reviewer-fix` is gated; `gh pr merge` is not.** Evidence
from `reviewer_fix.py`: `ReviewerFix.apply` refuses unless HEAD is the
immutable submitted sha and `git status --porcelain` is non-empty
(`there is no fix in the working tree`), then runs `git add --all`
(reviewer_fix.py:271), `git commit -m <ACCEPT_WITH_REVIEWER_FIX ...>`
(:281) and `git push --force-with-lease=<expected head>` (:348-353) —
i.e. it stages, commits and pushes the Reviewer's OWN uncommitted
worktree, through an in-process `GitRunner` no Bash hook can observe.
That is exactly the effect the Ponytail gate exists for, so the sentence
was right about intent and wrong about mechanism. One matcher was added
(`_prove_launcher`): a segment whose command **basename** is
`hermes-orchestrator` is guarded when its subcommand — the first bare
token after the launcher's only two value-taking globals, `--repo-root`
and `--state-dir` — is `reviewer-fix`. The bare form, the stable
launcher path form and the globals form are all covered. There is no
`python -m hermes_orchestrator` form to match: the package ships no
`__main__` and `pyproject.toml`'s only console script is that name.

`gh pr merge` was deliberately **not** gated: it merges an already-pushed
pull request head, never the worktree snapshot, so a guard there would be
a guard for a case that cannot occur. Both sentences
(`prompts/claude-merger.md`, `docs/operations/role-runtime-switch.md`)
now say exactly what the gate covers — `git commit`, `git push` and
`hermes-orchestrator reviewer-fix` typed into **Bash** — and state
plainly that `gh pr merge` and a git subprocess spawned from python or
any non-Bash path are outside the hook by construction, so the gate is a
guard rail on the supported path and not a proof.

**The two `review_seat_lane.py` docstring citations.** The one at ~:90 is
corrected: it cited `CmuxLeadSeater._launch` as where the lane and the
config dir meet, and `_launch` (cmux_surfaces.py:5095) composes no
environment — `_managed_launch_env` (cmux_surfaces.py:2734) does, and it
is the only caller-visible place `lane_role` becomes
`HARNESS_LANE_ROLE`. The one at ~:904 is a **disagreement with the
correction**: it cites `_launch` for a *staged-replacement ownership
check join*, not for env composition, and that join really is in
`_launch` (`SELECT 1 FROM managed_launches m JOIN cmux_surface_bindings
b ...`, cmux_surfaces.py:5152) and really is the same join
`review_seat_lane.py:911` performs. Redirecting it to
`_managed_launch_env`, which joins nothing, would have made a true
citation false; it was made more specific instead (it now names the
query).

**Behavior change to an existing assertion.** In
`tests/test_codex_ponytail_guard.py::test_shell_syntax_that_could_hide_guarded_verbs_fails_closed`,
`"git status\ngit push origin main"` moved out of the
blocked-even-when-reviewed list into the gated list: a multi-line input
is no longer unprovable, so the `git push` on its own line is gated on
the review itself (blocked while unreviewed, allowed once recorded). A
backslash-continued `git add -A \ && git commit` was added alongside it.
Every other case in that test — subshell, `$( )`, backquote, pipeline,
substitution in a guarded invocation's arguments, background `&`,
heredoc, `sudo`/`xargs`/`timeout`, unknown subcommand, untokenizable —
still fails closed with its existing reason.

**Review contract** (the guard is a hook *decision*, not a durable
mutation): entry point `review-gate` (the CLI command the installed hook
runs) → `codex_ponytail_guard.main(["hook", "--review-lane-only"])` →
`handle_hook_payload`; exit 0 allows, exit 2 blocks with the reason on
stderr. It writes **nothing** — no row, no event, no file, not even on a
block (the only writer in the module is the separate `record` command,
which overwrites one marker in the effective repository's git dir; it
does create loose git objects via `git write-tree` against a scratch
`GIT_INDEX_FILE`, which git prunes, and never touches the real index).
Its identity check is the canonical snapshot hash (worktree tree + index
tree of the command's *effective* repository) against that repository's
recorded reviewed hash — never a timestamp. Replay is idempotent by
construction: a pure read that returns the same decision for the same
payload, and the block names its own clearing command. Skipped contract
cases: *interrupted external action* and *competing mutation* cannot
occur (no external action, no lock; a concurrent worktree change just
yields a different hash on the next call, which is the normal path);
*follow-on lifecycle transition* does not exist for a hook decision; the
marker's own record/invalidate/re-record lifecycle stays covered in
`tests/test_codex_ponytail_guard.py`.

**Caveats.** (a) Superseded by critique F5: a heredoc body is data, so
`cat > f <<'EOF' … EOF` passes on a clean tree and on a dirty one. What
still blocks is a heredoc that feeds a shell, a here-STRING (`<<<`,
unmodeled exactly as before) and a delimiter the gate cannot read. (b) The `reviewer-fix` matcher checks
the snapshot of the **cwd** repository the hook payload reports, not the
repository `--project` resolves to; for a Reviewer seat those are the
same repository, and a mismatch is neither detected nor modeled. (c) An
argument whose whole value is the bare token `reviewer-fix` in the
subcommand position would be read as the subcommand; a quoted value such
as `--message 'reviewer-fix: typo'` is one token and is not.

### Critique (corr 7aab5ce7) disposition

The pre-submission critique of this correction
(`artifacts/agent-orchestration/infra398-critique-corr7aab5ce7-4027cfc4.md`,
findings F1–F11 against `4027cfc4`) is folded in. Every probe case it
reproduced was re-run against this tree before and after.

| id | disposition | what changed |
|---|---|---|
| F1 | fixed | `exec` is CONSUMED in `_classify_segment` (`-a NAME`, `-c`, `-l`, `--`), so `exec git commit` classifies as `git commit` and is gated on the review, not blocked. `eval`, `.`, `source` and `find` join `_EXEC_WRAPPERS`. `.`/`source`/`eval` in a command position also turn the fast path off (`_OPAQUE_COMMANDS`): they execute text that is not in the input, so `. ./do.sh` — which names no guarded verb at all — no longer returns early. They are then GATED on the review (`OPAQUE_COMMAND`), not refused: see the paragraph below. |
| F2 | fixed | `_TRIGGER` is tested after tokenization, against `" ".join(tokens)` per logical line, unioned with the raw text and the heredoc bodies. `git c'o'mmit`, `git p'u'sh`, `git pus\h` and `reviewer-'fix'` are gated. |
| F3 | fixed | `_relaunch` catches `ReviewerSeatRefused` and returns `ReviewSeatOutcome(project, "review_gate_missing", detail)` — the shape `profile_unavailable` already had in the same function. `review_gate_missing` is in `STATUSES` and outside `cli._REVIEW_LANE_SUCCESS_STATUSES`, so `start-lane --lane review` exits 1 with the repair printed, and the daemon tick reports instead of swallowing. A CLI-level test pins it (the first test in this file's suite to put `config/profiles.yaml` in the repo root, which is why the gate was a no-op on every CLI path before). |
| F4 | fixed | `hook_install._settings_document` guards `json.loads` with `except ValueError: return {}`. An unparseable settings.json now reports the gate missing — the typed refusal that names `hooks-install` — instead of a `JSONDecodeError` traceback. The docstring at `review_gate_diagnostics` ("never raises") and the notes above now agree with the code. |
| F5 | fixed | (a) `_scan` consumes heredoc bodies by their delimiter token (`<<`/`<<-`, quoted or bare) and returns them as data; a heredoc feeding a shell is an opaque command, gated on the review (blocked only while the tree is dirty and unreviewed); an unquoted body's substitutions are still analyzed; an unreadable delimiter still fails closed. (b) `prompts/claude-merger.md` and `docs/operations/role-runtime-switch.md` now say "a clean worktree is never blocked **for a provable command**" and name the structural cases that block regardless; the runbook's "never on those words appearing anywhere in the text" is replaced by the honest split — the DECISION is argv-based, the whole-text scan is a permissiveness fast path plus the structural fail-closed cases. |
| F6 | fixed | `reviewer-seat bind` / `rotate` calls `refuse_missing_review_gate(_seat_profile_config_dirs(...).get(alias), alias)` beside `refuse_builder_account`, before the transaction. A de-gated profile cannot be bound or rotated onto; zero writes. |
| F7 | decided (operator decision, recommendation taken) | `hooks-install` exits 0 when the only findings are review-seat profiles outside `config/profiles.yaml`; the stderr findings and the `ungated_review_seats` JSON key stay, and exit 1 stays for Stop conflicts. Why: `hooks-install` is itself the named clearing command for other fail-closed states (`hook_relaunch.py`, `lane_intent.py`'s `next_command`), and a clearing command that exits nonzero after a fully successful repair is the clearing-command-that-cannot-clear pattern the operator rule forbids. The enforcement half — the seat-bind refusal — is what gates, and it is unaffected. |
| F8 | fixed | `reviewer_seats.review_gate_listing_repair` composes the listing repair once; the `profile_unknown` refusal (the one the live `max-e` Reviewer actually hits) carries it, and `hooks-install`'s finding calls the same function. One spelling, two reporters. |
| F9 | fixed | `test_the_prompt_and_runbook_claim_exactly_the_gated_commands` asserts the gated set positively (`git commit`, `git push`, `hermes-orchestrator reviewer-fix`), pins `gh pr merge` inside the "Nothing else is gated" sentence, asserts the corrected clean-worktree sentence and the absence of the false one, and drops the vacuous `"never" in flat`. |
| F10 | fixed | `uv`/`uvx` are consumed like `command` (`uv run`, `--`, value options such as `--directory X`, flags, and `-m`/`--script` which run python and are data), so `uv run hermes-orchestrator reviewer-fix` is gated. An unmodeled `uv` option blocks, exactly as an unmodeled `command`/`env`/`nohup` option does. |
| F11 | noted, no code change | `cli._seat_profile_config_dirs` is a third inline alias→`config_dir` construction in one module, and its fail-open semantics deliberately diverge from `_hooks_install`'s (which errors "hooks-install requires config/profiles.yaml"). The divergence is intended: the seat boundary must answer "nothing is configured, so nothing is proven and nothing is refused" exactly as `known_profiles` does, while the installer must not silently install nothing. Recorded here as a decision on the record; if it is touched again, `ProfileRegistry` should grow a `config_dirs()` accessor and let both call sites pick the strictness. |

**An opaque command is gated, never blocked on a clean tree** (lead
decision on this critique's fold). A command position whose text the gate
cannot read — `eval`, `.`/`source`, and a shell handed a script file or
stdin instead of a readable `-c` string (`bash do.sh`, `sh <<EOF`,
`bash -s <<EOF`) — yields a gated `OPAQUE_COMMAND` invocation instead of
an `unresolvable` refusal. It resolves and snapshots the effective
repository like any guarded git invocation: blocked while that worktree
is dirty and unreviewed, with a reason naming the opaque word and both
ways through (`record`, or run the guarded git command directly);
allowed on a clean tree and after `record`. The gate exists to stop
UNREVIEWED commits, and `source .venv/bin/activate` on a clean tree
commits nothing — an unconditional block there is the refusal that should
have been a wait, which the operator rule forbids. The fast-path bypass
stays: an opaque word in a command position is always analyzed, even when
no guarded verb appears anywhere in the input.

What still fails closed unconditionally is the other class: a wrapper
that runs the verb where this snapshot cannot answer for it — `sudo`
(another user), `xargs` (stdin), `find -exec` (once per found path),
`ssh`, `timeout` — plus the shapes that belong to no command position at
all (a subshell, a background `&`, an unbalanced quote or substitution,
untokenizable text, a here-STRING `<<<`). `_OPAQUE_COMMANDS` is checked
in a COMMAND position only, so `grep -rn source src/` is still just a
grep.

**The docstring dispute (the Reviewer's packet 2) is answered.** The
child was right and the correction was wrong on this one, and the
critique verified it independently: `CmuxLeadSeater._launch`
(`cmux_surfaces.py:5095`) really does hold the staged-replacement
ownership join at `:5152` — `SELECT 1 FROM managed_launches m JOIN
cmux_surface_bindings b ON b.cell_id=m.cell_id AND
b.session_id=m.session_id AND b.generation=m.generation` — and
`review_seat_lane._managed_session` performs that same three-column join,
while `_managed_launch_env` (`cmux_surfaces.py:2734`) joins nothing and
only composes the launch environment. Redirecting the `~:914` citation to
`_managed_launch_env` would have made a true citation false. The
companion correction at `~:90` (env composition → `_managed_launch_env`)
was right and was applied. Both citations are accurate as they stand.
