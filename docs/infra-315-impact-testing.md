# INFRA-315: impact-driven test selection and SHA-bound evidence reuse

`src/hermes_orchestrator/impact_testing.py` (CLI: `hermes-impact`, or
`python -m hermes_orchestrator.impact_testing`) shrinks Harness
test-feedback time by selecting only the tests a change could
plausibly affect, while keeping exactly ONE authoritative full-suite
gate per final Candidate SHA. The selector is
[pytest-testmon](https://testmon.org) (an established, small
coverage-based tool now a dev dependency, `pytest-testmon==2.2.0`) --
this module adds no custom dependency graph. Selection is expanded by
a small, hand-maintained "mandatory safety map" and bound to a
SHA-chained baseline whose seed evidence, coverage provenance,
environment identity and change set are all re-proved on every
decision; any gap falls back to the full suite.

## Subcommands

All take `--repo-root` (default: cwd), `--state-dir` (default:
`~/.local/share/hermes-orchestrator`), `--session`, `--permit-timeout`,
and `--json`.

| Subcommand | What it does |
| --- | --- |
| `identity` | Prints the current environment identity. |
| `seed` | Seeds/validates the baseline from ONE green full run (reuses a still-valid baseline for the same commit instead of rerunning). |
| `focused --test <file>` | Builder loop step 1: one named test file first. |
| `impact --changed <paths>...` | Builder loop step 2: impact-selected tests plus the mandatory safety map, or a fail-closed fallback to the full suite. |
| `full` | The final gate: reuse evidence that provably applies to this candidate state, or run the authorized command exactly once under the host-wide permit -- collecting the selection baseline as it goes. |
| `plan --changed <paths>...` | Dry run: prints the decision and every fail-closed reason. Never runs a test (it may collect once, see *Proving the effective collection*). |

`seed`, `focused`, `impact` and `full` exit `2` when the gate refuses
(`GateRefused`) or the `pytest-full` permit times out; neither ever
starts a run of its own in that case.

## Identity binding

Every decision is bound to an `Identity`, computed in
`build_identity()`:

- `candidate_sha` -- `git rev-parse HEAD`.
- `tree_hash`, `dirty_patch_hash`, `dependency_hash`,
  `runner_fingerprint` -- reused verbatim from
  `Verifier._measured_bindings()`, the exact same measurement the
  candidate-full-gate receipt itself binds to. Never recomputed
  independently.
- `runtime_generation` -- the active `runtime_activations.generation`
  read from the given state database, or `None` when no database is
  given ("unbound"). The CLI always supplies a state database
  (defaulting to the standard Harness state directory), so in
  practice this is `None` only when that database has no `active` row.
- `migrations_digest` -- sha256 over sorted
  `src/hermes_orchestrator/migrations/*.sql` names + bytes.
- `config_digest` -- sha256 over sorted `config/*.yaml`,
  `prompts/**` (recursive), **every `src/**/templates/*` file** (the
  remote console's HTML templates are as much a behavioral input as a
  policy yaml, and were missing from this digest), `pyproject.toml`,
  and every tracked pytest configuration file (`pytest.ini`,
  `setup.cfg`, `tox.ini`) -- those carry `addopts`/`testpaths`, so a
  change to them changes what the suite even is.
- `test_files` -- sorted `tests/**/test_*.py` relative paths, exactly
  as collected on disk (not from git, so an untracked new test file
  still counts as a collection change).
- `collection_digest` -- the **collected test identity**, not file
  bytes: for every test file, the qualified names of its collected
  tests together with the source of their decorators (so a new
  `@pytest.mark.parametrize` case counts), plus the full bytes of every
  `conftest.py`. A file that does not parse is recorded as
  `<unparseable>`, which is itself a change. Testmon's stored coverage
  is keyed by test node, so a node the baseline never saw cannot be
  selected against it -- any movement here is collection uncertainty.
  An edit *inside* an existing test body is not.
- `collected_nodes_digest` -- the **effective collected-node
  identity**: the sha256 of the sorted node ids pytest actually
  collects, measured by a collection probe and cached by state (see
  below). Unlike the AST digest this contains the *parametrized node
  ids themselves*, so a case added through a module constant, an
  import or a generator changes it even though the decorator source
  did not. A state nobody has measured reads as `unmeasured`, which is
  a fail-closed reason, never a pass.
- `untracked_digest` -- names + bytes of every relevant untracked,
  non-ignored working-tree file (`.py`, `.pyi`, `.sql`, `.yaml`,
  `.yml`, `.toml`, `.html`, `.j2`, `.ini`, `.cfg`, anything under
  `prompts/`). `pyproject.toml`/`uv.lock` are excluded because
  `dependency_hash` already binds their bytes whether tracked or not;
  this module's own sidecars and `.testmondata` are excluded because
  they are outputs, not inputs. **Nothing in a receipt binds an
  untracked file** -- it is in neither `tree_hash` nor
  `dirty_patch_hash` -- which is why it gets its own binding here and
  its own refusal in `full()`.

## Baseline ledger

`seed` runs the full suite through
`Verifier.run_verified(cwd, gate_id="candidate-full-gate", command="uv run pytest -q", env=…)`
-- the authorized command stays byte-identical; `AUTHORIZED_GATES` is
never touched. `PYTEST_ADDOPTS=--testmon-noselect` is supplied as an
**explicit environment for that one subprocess** (not exported into
`os.environ`, so a concurrent caller in this process can neither
observe nor inherit it), so testmon collects coverage for every test
without deselecting anything.

`seed` is evidence-aware and fail-closed in this order:

1. Refuse outright if this process's environment already sets
   `PYTEST_ADDOPTS` / `PYTEST_PLUGINS` /
   `PYTEST_DISABLE_PLUGIN_AUTOLOAD`.
2. Take the shared `pytest-full` permit (see *Execution custody*).
3. If a baseline seeded at **exactly this commit** still validates in
   full, reuse it. Failing that, if a *fresh, applicable full-gate
   receipt* already exists for this identity, adopt its coverage as
   the baseline instead of running again -- `full()` collects the
   coverage as it runs, so the same final SHA never needs two
   authoritative suites whichever entry point was called first.
4. Otherwise **delete the old sidecar first**. The run overwrites the
   `.testmondata` the old sidecar describes, so from the moment it
   starts that sidecar is a lie; a failed, crashed or interrupted
   reseed therefore leaves no baseline at all rather than an apparently
   valid one.
5. Run once. A non-green run does not seed. Re-measure the identity
   afterwards: if anything moved underneath the run, the coverage just
   collected describes no single state and does not seed.
6. Require complete coverage: testmon's database must be readable,
   record exactly one environment, and hold at least as many test
   executions as the run reported passing. (A green run whose plugin
   never loaded collects nothing -- that is caught here, not trusted.)
7. Write the sidecar and record the gate applicability memo.

The baseline sidecar `.testmon-baseline.json` (schema 4) records
`seeding_sha` and `seeding_tree_hash`, the `receipt_id` of the seeding
run, `dependency_hash`, `runner_fingerprint`, `runtime_generation`,
`migrations_digest`, `config_digest`, `test_files`,
`collection_digest`, `collected_nodes_digest`, `untracked_digest`,
`coverage_environment_digest`, `coverage_tests_digest`,
`coverage_test_executions`, `coverage_provenance_digest`,
`pytest_addopts` and `seeded_at`. It sits next to testmon's own
`.testmondata`, both in the repo root and both gitignored.

### What `validate_baseline()` re-proves on every decision

The sidecar grants nothing on its own. Selection is valid only when
**all** of this holds:

1. **Supported schema.** Any other `schema_version` is rejected by
   number.
2. **Attested seed evidence.** `Verifier.validate_attested(receipt_id,
   gate_id="candidate-full-gate")` -- this runner's own HMAC over the
   stored binding document, the still-authorized command, and a green
   exit. An unknown, hand-written, tampered or failing receipt is
   rejected here. (`validate_attested` is the integrity half of
   `validate`, split out in verifier.py for callers that must bind a
   receipt to a state other than the current tree. It never widens what
   a receipt proves.)
3. **Seed ancestry.** `seeding_sha` must be a real commit, its tree
   must equal both the receipt's `tree_hash` and the recorded
   `seeding_tree_hash`, and it must be an ancestor of `HEAD`. A green
   receipt from some other tree, or a baseline chained from an
   unrelated commit, proves nothing about this coverage.
4. **Seeding options.** `pytest_addopts` must be a full-collection
   value (`""` or `--testmon-noselect`); anything narrower could not
   have collected the whole suite.
5. **Coverage provenance, identity and completeness.** `.testmondata`
   must be present, non-empty, a usable testmon database, record
   exactly one environment whose (name, system packages, python
   version) digest still matches the seed, record at least as many
   test executions as the seed did, hold **exactly the test
   identities the seed recorded** (`coverage_tests_digest`, a sha256
   over the sorted distinct `test_execution.test_name` node ids), name
   only test files that exist in this checkout, and hold **exactly the
   dependency/fingerprint data currently recorded on the baseline**
   (`coverage_provenance_digest`, see *Fourth review round* below).
   Missing / empty / corrupt / shrunken / foreign / replaced coverage
   each fail closed with their own reason.

   Environment metadata, a row count and the recorded test identities
   still cannot tell the seeded database from one whose per-test
   dependency data was independently replaced -- the provenance digest
   can. This does not penalise legitimate selector updates: `impact()`
   is the one place permitted to ADVANCE the recorded
   `coverage_provenance_digest` (`_advance_baseline_provenance()`), and
   only for a run it directly witnessed starting from the
   already-trusted digest, so ordinary selective evolution keeps
   validating while an out-of-band replacement never does. (The
   execution count stays a floor, not an equality: testmon may add
   executions.)
6. **Environment identity.** dependency hash, runner fingerprint,
   runtime generation, migrations digest, config/prompt/template
   digest, test-file set, collection identity, **collected-node
   identity** (which must also have been measured for this state at
   all) and untracked-input digest must all still match.

`tree_hash` / `candidate_sha` are deliberately **not** part of that
match -- a different, later SHA is exactly the case selection exists
for, as long as it chains from a green ancestor.

## The derived change set

The caller's `--changed` list is a **hint to verify, never the safety
authority**. `derive_changed()` measures the real one from git:

- everything committed since the baseline's `seeding_sha`
  (`git diff --name-only <seeding_sha> HEAD`),
- everything uncommitted against HEAD (`git diff HEAD --name-only`),
- every relevant untracked input.

The effective change set is that union plus whatever the caller
declared, and it is what the structural checks and the safety map run
against. So a committed `cli.py` change omitted from `--changed` still
forces the full suite. A declared path *outside* the repository, or one
that neither exists nor appears in the derived set, is an ambiguity
between caller and module and fails closed on its own.

## Proving the effective collection

An authorized command string plus a nonzero passing count does not
establish that the whole suite ran: a tracked `addopts = "-k smoke"`
or `testpaths = ["tests/unit"]` narrows `uv run pytest -q` just as
effectively as an inherited `PYTEST_ADDOPTS`, and nothing in a receipt
notices. `ImpactRunner._measure_collection()` therefore collects
twice, running no tests:

1. **reference** -- `uv run pytest -q --collect-only -o addopts= tests`:
   the configured `addopts` cleared and the suite root given
   explicitly, so neither `addopts` nor `testpaths` can hide anything;
2. **effective** -- `uv run pytest -q --collect-only`: exactly what
   the gate's own command would collect.

The two node-id sets must be **equal**. If they are not, the effective
configuration narrows collection and `seed`/`full` refuse with
`GateRefused` ("effective pytest configuration narrows collection: it
collects N of the M nodes …") before running anything, while `plan`
reports it as a fail-closed reason. The agreed set is the
`collected_nodes_digest`.

Because planning must not run tests, the measurement is **cached by
state** in `.testmon-collection.json`, keyed by a sha256 over the tree
hash, dirty-patch hash, dependency hash, runner fingerprint,
untracked-input digest, config digest and (since the third review
round) an ignored-inputs digest -- everything that can change what
pytest collects. Only *non-narrowed* measurements are ever cached, so
a cache hit is itself the proof; a cold cache means the state has not
been proved and `build_plan` falls back to the full suite. `seed`,
`full` and `impact` measure when the cache is cold (`impact` does so
under the shared permit, exactly like a suite run); **`plan` itself
never does** -- see *Third review round* below.

Cost on this repository: **7989 nodes, both probes, ~3.8s total** --
against a ~600s full suite.

## The mandatory safety map

`SAFETY_MAP` is a small, hand-maintained `dict[str, SafetyClass]`
(`triggers`, `tests`) for seven change classes: `subprocess`,
`database`, `cli`, `runtime`, `wake`, **`review`** and `config`. A
changed path is matched against each class's `triggers` (`fnmatch`
patterns); a match adds that class's `tests` to the run.
`tests/test_impact_testing.py::test_every_safety_map_test_file_exists_in_this_repository`
asserts every listed target exists against the real repository tree.

- The `review` class (`reviews.py`, `review_intake.py`,
  `review_drift.py`, `reviewer_fix.py`, `lead_wakes.py` ->
  `tests/test_reviews.py`, `tests/test_review_intake.py`,
  `tests/test_review_drift.py`, `tests/test_reviewer_fix.py`,
  `tests/test_lead_wakes.py`) covers modules that existed all along and
  were missing from the map entirely.
- The `subprocess` class gained `cmux.py` / `cmux_surfaces.py`.
- **A matched class whose target does not exist in this checkout fails
  closed** ("mandatory safety target missing: …"). The coverage that
  target existed to guarantee is simply unavailable, so the reduced run
  is not offered; targets are never silently dropped.
- A trigger naming a source file that does not exist yet is kept: it
  costs nothing while unmatched and fires the day that file is added,
  which is the point of a *mandatory* map.

### Blind spots are detected, not just listed

`_BLIND_SPOT_FILES` (`cli.py`, `processes.py`, `process_launchers.py`,
`codex_rpc.py`, `command_permits.py`, any `hook_*.py`) is only the
floor. Every changed `src/**/*.py` is **read** and treated as a
coverage blind spot if it contains a process-spawning marker
(`subprocess.`, `Popen(`, `os.exec`, `os.spawn`, `os.fork`,
`pty.spawn`, `create_subprocess`), and a changed source file that no
longer exists is a blind spot too. That is how modules like
`cmux_surfaces.py`, `lead_wakes.py` and `reviewer_fix.py` -- which
really do leave the process, and which testmon-only selection silently
accepted before -- now force the full suite without anyone having to
maintain a list. Anything inside a `templates/` directory is likewise a
dynamic input whose rendered impact coverage cannot attribute, and
forces the full suite.

**Empirically observed testmon append-vs-deselect behavior** (tiny
temp project, recorded here as instructed): appending an unchanged,
explicit test-file path alongside `--testmon` -- `pytest -q --testmon
tests/test_c.py` -- **deselects** it, and `--testmon-forceselect`
behaves identically for an unchanged file; only `-m`/`-k`/`-l`/`-lf`/
`::test_name` selectors force `--testmon-noselect` automatically, and a
plain unchanged file path is not one of them. `--testmon-noselect
tests/test_c.py` **does** run it (and still writes its coverage data)
regardless. Consequently `impact` runs the safety map as a **second,
sequential** `uv run pytest -q --testmon-noselect <safety files...>`
invocation, never appended to the first `--testmon` call. Also
observed: with nothing changed since the last collection, `pytest -q
--testmon` selects **zero** tests -- testmon's selection is a genuine
diff against its own stored coverage. (Note for anyone re-running
these: testmon 2.2.0's `--testmon` needs pytest's `cacheprovider`
plugin; `-p no:cacheprovider` makes it fail with
`INTERNALERROR KeyError: 'lf'`.)

## Fail-closed reasons

`plan`/`impact` fall back to the full suite (`build_plan()`) for, in
the order checked:

1. **Declared-path ambiguity**: a path outside the repository; a
   declared path that neither exists nor appears in the derived change
   set ("unknown change path").
2. **Structural, from the derived change set**: a path under
   `src/hermes_orchestrator/migrations/`; a path under `runtimes/`,
   `dist/`, `build/` or containing `.egg-info`; `pyproject.toml` or
   `uv.lock`; anything under a `templates/` directory; a coverage
   blind spot (listed, detected-by-source, or removed).
3. **Baseline presence**: `.testmon-baseline.json` missing, unreadable
   or structurally incomplete.
4. **Everything `validate_baseline()` re-proves** (seed evidence,
   ancestry, seeding options, coverage provenance/completeness,
   environment identity) -- see above.
5. **Dirty worktree beyond the declared change**: any file dirty per
   `git diff HEAD --name-only` that is not in `--changed`.
6. **Missing mandatory safety target** for a matched class.
7. **Unmeasured or narrowed collection**: the collected-node identity
   has not been measured for this state, or the effective pytest
   configuration collects fewer nodes than a non-narrowed invocation.

Every reason is a self-describing string (which file, which check);
`plan --changed ...` prints all of them without executing anything, and
reports the matched safety classes either way. `impact` computes the
identical plan and, on `"full-suite"`, calls the same
reuse-or-run-once logic as `full` rather than reporting a partial run
as sufficient.

## Full-gate reuse, and what it refuses

`full()` refuses **before running anything** when the state is one no
receipt could ever bind:

- any of `PYTEST_ADDOPTS` / `PYTEST_PLUGINS` /
  `PYTEST_DISABLE_PLUGIN_AUTOLOAD` is set (an inherited `-k`, `-m`,
  `--lf` or `--testmon` would make `uv run pytest -q` collect a
  fraction of the suite while the receipt still read like a full run);
- any relevant untracked source/config input exists;
- the effective pytest configuration narrows collection, or the
  collection cannot be measured at all (see *Proving the effective
  collection*).

`Verifier.run_verified` enforces the first of those itself now, for
*any* gate id in `AUTHORIZED_GATES` and for both the inherited and the
explicit environment, with `--testmon-noselect` as the single
documented exception (it enables collection and deselects nothing, so
the complete suite still runs). That is a strict tightening: a gate
that would previously have minted a receipt under a narrowing
`PYTEST_ADDOPTS` now fails closed with `ValueError` and leaves no
trace. `impact_testing`'s own check is defense in depth at the entry
point.

Otherwise:

1. Reuse requires **both halves**. `Verifier.find_fresh` must still
   call a receipt fresh (tree, dirty patch, dependencies, runner,
   green exit, authorized command) **and** the applicability memo must
   record that the run behind it executed under exactly this
   `Identity` and a full-collection option set. Either half missing or
   mismatched means the mismatched receipt is never returned -- the
   gate runs again. This is what makes a same-tree different SHA, a
   Reviewer-fix SHA, a changed runtime generation, a changed resolved
   package set, a changed config/prompt/template input or a changed
   collection require new final-gate evidence even when git's tree hash
   is unmoved.
2. Otherwise acquire the host-wide, command-lifetime permit class
   `pytest-full` via `CommandPermits(<state_dir>/permits)` -- the same
   mechanism the existing `typecheck` class uses. `config.py`'s
   `serialized_command_classes` default tuple (`("typecheck",)`) was
   **deliberately left unchanged**: this module talks to
   `CommandPermits` directly (the same pattern `verify` /
   `verify-check` use for `Verifier` in `cli.py`), not through
   `cli.py`'s `command-permit run` subcommand, which is the only
   consumer of that config list and is out of scope here.
3. Re-check applicability immediately after acquiring the permit --
   another seat may have produced applicable evidence while this caller
   waited; that receipt is reused (`waited_for_permit=True`,
   `reused=True`), never discarded.
4. Run the authorized command exactly once; re-measure the identity
   immediately afterwards and refuse (publishing nothing) if it moved.
5. Record applicability only for a run that completed the whole suite
   green: exit 0 **and** a positive passed count **and** no failures or
   errors. Exit 0 with nothing collected is a partial execution, never
   a full-gate success (`attested=False`, nothing memoised).
6. Publish that run's coverage as the selection baseline. The
   authoritative suite always runs with `--testmon-noselect` (it
   deselects nothing, so it is still the complete suite, and it is the
   one option value `Verifier` accepts for an authorized gate), which
   is what lets one suite serve both the gate and the baseline in
   either invocation order.

### The two sidecars are memos, not receipts

`.testmon-baseline.json`, `.testmon-fullgate.json` (the applicability
memo, `receipt_id -> identity + effective options`, most recent 32)
and `.testmon-collection.json` (measured collections by state, most
recent 16) are **not** a second receipt format and carry no
attestation. They can only ever *withhold* reuse of a receipt the
`Verifier` already attested; they can never grant it. Deleting or
corrupting either costs a rerun -- it can never make an unattested,
stale, narrowed or failing run look acceptable, because trust still
comes exclusively from `Verifier.validate_attested` /
`Verifier.find_fresh`.

## Execution custody

**Every** suite invocation in this module -- seeding, `focused`, the
`--testmon` selection, the mandatory-safety expansion and the final
gate -- runs inside the shared `pytest-full` permit, so suite execution
stays sequential across seats and coverage / sidecar publication
happens under the same ownership as the run that produced it. Holding
the permit elsewhere while another caller asks for `seed`, `focused`,
`impact` or `full` means that caller waits (or times out with
`PermitTimeout`) and **never starts a second runner**. The permit is
re-entrant within one `ImpactRunner` (`impact` may fall back to
`full`); `flock` would otherwise block the process on its own second
file descriptor.

## Builder loop

1. `focused --test <file>` -- the one named regression/test file, run
   alone with `--testmon-noselect`.
2. `impact --changed <paths>...` -- testmon selection (`--testmon`)
   expanded by the mandatory safety map (a second, sequential
   `--testmon-noselect` invocation), or the fail-closed full-suite
   fallback.

## Measurement

### The acceptance measurement runs on real pytest-testmon

`tests/test_impact_testing.py` builds a small **real** project laid out
like this repository (six modules, six test files, a conftest, config,
prompts, a migration, a real git repo) and drives the real
`ImpactRunner` against it with a runner that executes the gate argv for
real, substituting only `uv run` (a launcher) with this interpreter --
the receipt still binds the byte-identical authorized command, and
every pytest flag, plugin and environment variable under test is
genuinely applied. Measured there, end to end, with nothing
hand-written:

| Step | Result |
| --- | --- |
| `seed` (real full run, `PYTEST_ADDOPTS=--testmon-noselect`) | green, 6 passed, baseline written, testmon recorded 6 test executions |
| `plan` afterwards | `impact-selected`, no reasons |
| `impact` after one ordinary source change | `impact-selected`, testmon selected and ran **1 of 6** tests, no mandatory class matched (reported as such, not hidden) |
| `impact` after a `reviews.py` change | `impact-selected`, safety class `review`, plus a second sequential invocation running all **5** mandatory targets |
| `hermes-impact plan --json` over the same evidence | identical decision through the CLI's own `_build_runner` path |

(`test_c01_a_genuinely_green_real_seed_produces_a_valid_selection`,
`test_c05_end_to_end_ordinary_change_reports_selection_and_mandatory_coverage`,
`test_c05_the_cli_path_reports_the_same_decision_it_executes`.)

### Second review round: what changed

Sol's second round found four gaps, each now closed and each measured
on that same real fixture:

- **Coverage identity (C01).** A real seeded database whose recorded
  test identities were all replaced by foreign ones -- same
  environment metadata, same row count -- was still accepted.
  `coverage_tests_digest` plus a check that every recorded node names
  a test file of this checkout now rejects it, while a genuine
  selective `impact` run afterwards still validates.
- **Effective configuration (C02).** A tracked
  `addopts = "-k test_lane_intent"` ran 1 of 6 tests and was attested
  as a full gate, then reused. The two-probe collection comparison now
  refuses it (and the same for a narrowed `testpaths`), while the
  non-narrowed fixture still attests and reuses.
- **One suite per SHA (C03).** `full()` then `seed()` at one unchanged
  SHA ran two authoritative suites. `full()` now collects coverage and
  publishes the baseline, and `seed()` adopts a fresh applicable
  receipt, so both orders -- and a concurrent gate-before-seed -- run
  exactly one.
- **Collected-node identity (C04).** `CASES = [1]` -> `CASES = [1, 2]`
  behind a `parametrize` decorator left the AST digest identical. The
  collected-node identity is the node ids pytest reports, so the added
  case changes it; an unchanged provable collection still selects.

### Third review round: what changed

Sol's third round found three more gaps -- one of them a straight
regression introduced while fixing the round-2 C01 finding -- each now
closed and measured on the real fixture, plus one FakeRunner-only
probe for the regression (a dry `plan` never runs real pytest).

- **Coverage provenance, not just coverage identity (C01).** Round 2's
  `coverage_tests_digest` binds the *names* testmon recorded, but
  nothing bound the dependency/fingerprint data testmon associated
  with those names. Renaming every recorded test's function (keeping
  its file path, so the round-2 "foreign test files" check never
  fires) correctly forced `plan` to the full suite -- but calling
  `seed()` again re-adopted the tampered database anyway
  (`seeded=True`, `reused=True`, no second suite), because `seed()`'s
  two "trust existing evidence without running anything" paths
  (revalidating a same-SHA baseline, and adopting a still-fresh `full`
  receipt) only ever checked environment metadata, a row count and the
  seed's own signature -- never whether `.testmondata` *right now*
  still is the coverage that receipt's run actually produced.

  The fix adds `CoverageFacts.provenance_digest`: a sha256 over every
  `(test_name, file_fp.filename, file_fp.fsha,
  file_fp.method_checksums)` row the testmon schema itself records
  (`test_execution` JOINed through `test_execution_file_fp` to
  `file_fp`), so a name change, a foreign-name substitution *or* a
  same-named row's dependency data being swapped for a different
  test's all move it. It is recorded on the `Baseline`
  (`coverage_provenance_digest`, schema bumped to 4) and on the
  applicability memo (`record_attestation`'s
  `coverage_provenance_digest`) at the one moment coverage is
  known-good: immediately inside `_attest`, right after the
  authoritative run that produced it. Both of `seed()`'s
  reuse-without-running paths now require the CURRENT
  `read_coverage_facts().provenance_digest` to still equal that
  recorded digest before skipping a run; a mismatch is never
  re-blessed -- it falls through to adopt a different applicable
  receipt or, failing that, invalidates the sidecar and runs the
  authoritative suite again (reject-or-regenerate, never re-adopt).

  This is deliberately narrower than `validate_baseline()` (used by
  every `plan`/`impact` decision): an ordinary selective `impact` run
  legitimately rewrites the dependency data of the tests it reruns,
  and a baseline must keep *selecting* against that evolving coverage
  or testmon-based selection could never work at all.
  `validate_baseline()` is intentionally left exactly as round 2 left
  it -- selection stays permissive across legitimate drift
  (`test_r2_c01_legitimate_selective_updates_stay_selectable` still
  passes unmodified). The provenance digest instead gates the
  strictly stronger claim `seed()` makes when it skips running
  anything: not "this coverage is still good enough to select
  against" but "this coverage still literally IS the run this receipt
  attests to."

- **Completeness bound to actual execution, not a separate probe
  (C02).** The round-2 fix compares a REFERENCE and an EFFECTIVE
  `--collect-only` invocation, which catches a tracked
  `addopts`/`testpaths` narrowing the command's own configuration. It
  does not catch a tracked `conftest.py` hook
  (`pytest_collection_modifyitems`) that checks
  `config.option.collectonly` and only deselects nodes when it is
  `False` -- both collect-only probes see the untouched hook return
  early, so neither is narrowed, while the real run executes one node
  out of six. `_attest` still only checked exit code and a positive
  passing count, so this minted a reusable "full-suite success" from
  one real test.

  Since the authorized command's text must stay byte-identical and
  its environment is restricted (by `verifier.py`, out of scope here)
  to `PYTEST_ADDOPTS` values of `""` or `--testmon-noselect`, there is
  no flag (`-rA`, `--junit-xml`, `-v`) available to ask pytest itself
  for a per-node result, and `VerificationReceipt` keeps only a hash
  of the run's output, never the text. The fix instead reads what
  testmon's OWN `--testmon-noselect` side effect already proves:
  every time testmon actually (re)executes a test -- pass, fail, skip
  or xfail/xpass alike -- it DELETEs and reinserts that test's
  `test_execution` row (verified empirically against real
  pytest-testmon: a genuinely complete rerun changes every row's
  `id`; a node a conftest hook deselects after collection keeps its
  old row, or gets a `duration IS NULL` stub row from testmon's own
  early collection-sync hook, untouched by the real run). `_run_authoritative_suite`
  snapshots `test_execution(test_name, id, duration)` immediately
  before and after the one authoritative subprocess; a node counts as
  proven executed this run iff its post-run `duration` is not `NULL`
  and its row id changed (or it has no prior row at all). `_attest`
  now refuses (`ExecutionProof.proven is False`) unless the count of
  such proven nodes is at least the REFERENCE collection count already
  established by `_measure_collection` for this exact state
  (`ImpactRunner._reference_collection_count`) -- so a narrowed
  execution can never mint an attestation, and neither `seed()` nor
  `full()` publishes or memoises it, regardless of exit code or a
  positive `N passed`. A genuinely complete run (including skipped and
  xfailed/xpassed nodes, which testmon rewrites exactly like a passing
  one) still attests and reuses with zero extra suites.

- **Collection freshness for ignored inputs, and a dry-plan execution
  regression (C04).** Two issues, one of them a regression introduced
  by the round-2 C04 fix itself:

  - `collection_state_key` excludes ignored files the same way
    `untracked_digest` does (`git ls-files --exclude-standard`), so a
    parametrize source read from a gitignored file (the review's
    example: `tests/cases.txt`) can change the actually-collected
    node set while every tracked/untracked/dependency/config digest
    stays byte-identical -- the cache key does not move, so the STALE
    cached collection measurement (and digest) keeps being served.
    The fix adds `ignored_test_inputs()` / a new `ignored_digest`
    component to `collection_state_key`: every gitignored file under
    `tests/` (excluding `__pycache__`/`.pytest_cache` noise, which
    would otherwise thrash the key on every single run) is bound by
    name and content, so changing it always misses the cache and
    forces a fresh measurement -- which a dry `plan` (see next bullet)
    can no longer perform itself, so it reports the state as
    unmeasured and falls back to FULL until an execution path
    (`seed`/`full`/`impact`) re-proves it.
  - Fixing round 2's "the collected-node identity must be measured
    to be trusted" made `ImpactRunner.plan()` measure it itself
    (`_ensure_collection()`) on a cache miss -- two real
    `--collect-only` subprocesses and a `.testmon-collection.json`
    write, from a method the module docstring and the CLI both
    describe as "dry run: never executes anything." The existing dry
    test only asserted `FakeRunner.calls == []`, which was always true
    because collection probes were (deliberately, for the round-2
    fixture) recorded on a *separate* `FakeRunner.collect_calls` list,
    so the regression went unnoticed. The fix makes `plan()` purely
    read-only again -- it only ever calls `build_plan()` -- and moves
    the one place collection may legitimately be measured into
    `impact()`, guarded by the same `pytest-full` permit every other
    suite invocation in this module already holds (checked cheaply
    first, so the common already-measured case never touches the
    permit). A state nothing has measured collection under yet is
    UNMEASURED to `plan`, full stop; `seed`/`full` are unaffected
    (they already measured under `_require_full_collection()` outside
    `plan()`). Tests that used to rely on a bare `runner.plan(...)`
    call to also measure now call the execution path explicitly first
    (`_ensure_collection()` directly, or `impact()`/`seed()`/`full()`)
    -- exactly the "explicit collection under the execution path"
    the acceptance criterion asks for.

  `test_r3_c04_dry_plan_never_executes_or_writes_collection_cache`
  extends the assertion to `FakeRunner.collect_calls` too (and to
  `.testmon-collection.json` not existing) precisely so this class of
  regression cannot hide the same way twice.

### Fourth review round: what changed

Sol's fourth round found the round-3 fixes each covered only PART of
their gap. All three are closed here, on top of round 3's mechanisms
(none of which were reopened -- the round-3 seed-reuse provenance
check, the round-2/3 collect-only comparisons, and the round-2/3
one-suite-reuse flows all still pass unmodified).

- **Coverage provenance enforced in the SELECTION path, not only seed
  reuse (C01).** Round 3 bound `coverage_provenance_digest` into
  `seed()`'s two "trust existing evidence, do not rerun" branches, but
  `validate_baseline()` -- the function every `plan()`/`impact()`
  decision actually goes through -- never checked it. Replacing
  `file_fp.fsha` (keeping names/environment/count) therefore still
  produced `plan([]) == "impact-selected"` even though `seed()` itself
  was already hardened. `validate_baseline()` now adds
  `facts.provenance_digest != baseline.coverage_provenance_digest` as
  a fail-closed reason, in the same position the round-3 doc already
  reserved for it.

  This reopens the exact tension round 3's design note called out:
  `validate_baseline()` must not blanket-reject ordinary selective
  drift, or testmon-based selection could never work at all. The
  resolution is **`impact()` gets to advance the recorded digest, and
  only `impact()`**: after its own `--testmon` (and, if matched,
  safety-map) run finishes, `ImpactRunner._advance_baseline_provenance()`
  checks that the coverage identity captured immediately BEFORE that
  run started already equalled the baseline's currently-recorded
  digest -- i.e. this module directly witnessed a transition starting
  from trusted coverage -- and if so, and the run's own exit codes
  were clean, and the resulting coverage still matches on environment/
  test-identity/count (only the dependency data moved), rewrites the
  baseline's `coverage_provenance_digest` (and
  `coverage_test_executions`) to match what that witnessed run
  produced. A run that starts from an ALREADY-untrusted digest (e.g.
  externally replaced) can never advance anything, whatever it goes on
  to produce -- there is no way to launder tampered coverage by
  running `impact()` once afterward. This is deliberately not "bound
  to a receipt": `impact()`'s own selective runs are dev-loop feedback
  with no `Verifier` receipt (see the module docstring), so the proof
  is instead the directly-witnessed before/after transition, taken
  under the same permit the run itself holds.

- **`seed()` requiring proven execution before publication, not only
  `full()` (C02).** Round 3 taught `_attest()` to refuse when
  `ExecutionProof.proven` is false, and wired that refusal into
  `full()` correctly. `seed()`, though, called `_publish_baseline()`
  BEFORE `_attest()` and then discarded `_attest()`'s return value
  entirely -- so the exact round-3 scenario (a tracked
  `pytest_collection_modifyitems` hook that shows all six nodes to
  both collect-only probes but deselects five during the real run)
  still made `seed()` return `seeded=True` with a selectable baseline,
  via the ONE code path round 3 never touched. The fix reorders
  `seed()`'s final block: `_attest()` runs first, and only a
  successful attestation reaches `_publish_baseline()`; a narrowed run
  returns `seeded=False` with no baseline written at all (the sidecar
  was already invalidated before the run, per the existing
  reseed-safety invariant), so a repeat `seed()` has nothing to reuse
  and reruns the authoritative suite again from scratch. A complete
  seed -- including one with legitimate skip/xfail outcomes -- is
  unaffected: `_attest()` already handles those explicitly (round 3),
  so it still succeeds and still supports ordinary `full()`/`seed()`
  reuse.

- **Ignored/generated inputs bound beyond `tests/` (C04).**
  `ignored_test_inputs()` restricted its `git ls-files --others
  --ignored --exclude-standard` scan to `-- tests`, so Sol's original
  reproduction (an ignored root-level `cases.txt`) still kept a stale
  cached collection identity: the reviewed attack merely had to live
  outside the one directory round 3 bothered to scan. The fix drops
  the path restriction and scans the WHOLE repository, which is only
  safe because the noise-exclusion list (`_IGNORED_NOISE_MARKERS`) now
  also excludes `.venv/`, `.ruff_cache/`, `.mypy_cache/`,
  `node_modules/` and `*.egg-info/` alongside the existing
  `__pycache__/`/`.pytest_cache/` -- verified empirically on this
  repository (`git ls-files --others --ignored --exclude-standard`
  returns ~2500 entries, ~2150 of them under `.venv/` alone; after the
  noise exclusion, zero remain to hash). `build/cases.json` -- a
  generated input outside `tests/` that is NOT noise -- is bound just
  like a root-level `cases.txt` is. Nothing about the scan touches
  `self._run`: it is the same plain `git` subprocess call
  `relevant_untracked()` already made (real, immediate, never routed
  through the injected `run` callable), so widening it changes nothing
  about dry `plan()` staying execution-free --
  `test_r3_c04_dry_plan_never_executes_or_writes_collection_cache` was
  extended with a root-level and a `build/`-level ignored file to
  prove exactly that.

### Fifth review round: what changed

Sol's fifth round found the last C01 gap: round 4's witnessed-transition
discipline (`_advance_baseline_provenance`) was itself trustworthy only
when the "starting coverage" snapshot it checked was taken at the right
moment. It wasn't, in two places (C02 and C04 were fully closed by
round 4 and are untouched here):

- **`impact()` snapshotted before, not after, the wait.** `impact()`
  captured `baseline_before`/`facts_before` (and decided
  `current_plan`) BEFORE its `with self._permit():` block -- so a
  caller that had to WAIT for the permit (another seat holding it) was
  trusting a snapshot of coverage from before that wait, not from what
  the run it was about to make actually started from. A rival seat (or
  attacker) that mutated `.testmondata` in exactly that window --
  preserving names/environment/count, e.g. deleting an unrelated
  test's dependency links -- would have its replacement selected
  against and then BLESSED by `_advance_baseline_provenance`, since
  the pre-wait snapshot still matched the (stale) baseline. The fix
  moves both the plan decision and the baseline/facts capture to
  IMMEDIATELY after the permit is actually held: `impact()` now
  recomputes `plan()` again inside `with self._permit():`, before
  touching the selector, and falls back to `full()` (still under the
  same held permit -- reentrant) if that revalidated plan is no longer
  `impact-selected`. Publication (`_advance_baseline_provenance`) uses
  ONLY the baseline/facts captured at that point, never the earlier
  ones. To make this observable deterministically in a test (rather
  than racing a real wait with a sleep), `ImpactRunner` gained an
  `on_permit_acquired` constructor hook -- `None` (a no-op) in
  production, called once, synchronously, the moment a real (non-
  reentrant) permit acquisition succeeds; a test uses it to mutate
  `.testmondata` at exactly the boundary a waiting caller resumes at.
- **`focused()` never advanced provenance at all.** Every other
  successful, module-witnessed run of pytest against this coverage
  database (`seed`, `full`, `impact`'s own `--testmon`/safety runs) is
  now a supported provenance transition; `focused()` -- step 1 of the
  documented Builder loop, always run before `impact()` -- was not,
  even though it also runs with `--testmon-noselect` and genuinely
  updates dependency data for the file it touches. A valid seed,
  an ordinary source change, a successful `focused(test_file)`, then
  `impact()` therefore regressed to a full-suite fallback purely
  because `focused()`'s own legitimate coverage update went
  unrecorded -- the exact loop the module's docstring promises stays
  fast. The fix applies the identical discipline `impact()` uses:
  `focused()` now captures its starting baseline/coverage INSIDE
  `with self._permit():` (there is no separate "before the wait"
  snapshot to get wrong here, since the whole method is one permit
  block) immediately before running, and calls
  `_advance_baseline_provenance()` on success. A `focused()` run that
  starts from ALREADY-untrusted coverage (out-of-band replacement)
  still never gets blessed, for the same reason `impact()`'s never
  does: `_advance_baseline_provenance()` itself refuses unless the
  pre-run digest it was handed already equalled the baseline's
  currently-recorded one.

### Correction: the original sentinel-baseline measurement is retracted

The first version of this document reported selection numbers taken
against a **hand-written** `.testmon-baseline.json` whose `receipt_id`
was the sentinel `"measurement-only-not-a-gate-receipt"`, and claimed
"a lookup against it fails, so it can never be mistaken for real gate
evidence". **That claim was false.** `build_plan()` at the time never
looked the receipt up at all -- it compared sidecar fields and checked
only that `.testmondata` existed -- so the sentinel sidecar was
accepted by the planner exactly like a real one, as were an unsupported
schema version, an unrelated seed SHA, partial seeding options and a
zero-byte coverage file. The numbers derived from it are therefore
withdrawn, and the honest measurement is the real-testmon one above.

That exact sentinel string is now a regression test
(`test_c01_unknown_receipt_forces_full`): a baseline naming a receipt
this runner never signed forces the full suite.

### The original full-repo seed run (unchanged, still true)

`hermes-impact seed` ran the byte-identical authorized command, `uv run
pytest -q`, exactly once with coverage collection enabled: **7830
passed, 7 failed, 9:59.90 wall**. Because `exit_code != 0`, `seed()`
correctly refused to write a baseline. The 7 failures were 4
pre-existing ones in `tests/integration/`, 1 pre-existing
generated-docs-drift failure in `tests/deploy/`
(`test_remote_access_doc_matches_render_runbook`), and 2
timing-sensitive threading tests from this slice that were since
rewritten to be deterministic (no sleeps, no margins). `focused --test
tests/test_lane_intent.py` took **6.55s** (90 passed) against that
~600s full suite.

**No full-repo seed was run for this correction** (the correction work
is scoped to not run the full suite), so **no real, green,
CLI-produced `.testmon-baseline.json` exists in this worktree**. The
first thing anyone runs here should be a real `seed`, once the
pre-existing `tests/integration/` and `tests/deploy/` failures are
resolved. Note also that `full()` and `seed` now refuse while relevant
untracked inputs are present, and that this worktree keeps
`pyproject.toml`/`uv.lock` uncommitted by instruction -- an
already-dirty dependency file is itself an unconditional fail-closed
reason for `plan`/`impact`, exactly as the acceptance criteria require.
