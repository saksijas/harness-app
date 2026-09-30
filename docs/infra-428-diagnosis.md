# INFRA-428 diagnosis — one project folder per project

Diagnosis pass only. No production code was written. All file:line evidence is
against `feature/infra-428` at `2912faa3`, which is identical to `origin/main`
(`git merge origin/main` → *Already up to date*).

Scope under diagnosis: apply INFRA-385's configured per-project worktree root to
(1) the managed review lane's checkout, (2) the project's live lead checkout,
(3) Builder scratch worktrees under `Work/harness/scratch/<project>/`, and
(4) make the runtime config source distinguishable from a working copy.

---

## 0. Ground truth on this host

`git worktree list` for the agent-orchestration repo, 2026-09-22 (32 entries):

| Kind | Path | Owned? |
| --- | --- | --- |
| primary checkout / `repo_path` / Reviewer cwd / Builder `--repo-root` | `/Users/josystem/hermes-orchestrator` | protected, not leased |
| live lead checkout (`lead_worktree`) | `/Users/josystem/hermes-orchestrator-live` | protected, not leased |
| runtime config source (per INFRA-481) | `/Users/josystem/Work/hermes-start-lane-recovery` | untracked, unprotected |
| 13 issue lanes | `/Users/josystem/hermes-orchestrator-issue-INFRA-*` | leased |
| 4 Builder scratch | `/private/tmp/claude-501/.../scratchpad/wt394s3, wt424, wt445a, wt445c` | **invisible** |
| 14 activation checkouts | `/Users/josystem/.local/share/hermes-orchestrator/checkouts/<sha>` | protected by `state_dir` rule |

Live state (`state.db`, read-only):

* Every non-reclaimed `worktree_leases.path` is still at the **legacy** root —
  `/Users/josystem/hermes-orchestrator-issue-*` (27 rows) and
  `/Users/josystem/Work/jo-loans-issue-*` (27 rows). Nothing is under
  `Work/harness/worktrees` yet.
* The runtime `config/projects.yaml`
  (`/Users/josystem/Work/hermes-start-lane-recovery/config/projects.yaml`) sets
  **no `worktree_root` for any of the five projects**. INFRA-385's mechanism is
  merged but unconfigured, so `issue_worktree_root` still returns
  `repo_path.parent` everywhere (`config.py:303`).
* `Work/harness/worktrees/` holds one directory (`pr2-head-repro`);
  `Work/harness/scratch/` is empty.
* `project_cells` has **no `review` lane row** — INFRA-396's managed Reviewer has
  never been launched on this host. Moving its checkout is therefore greenfield:
  no live review lane has to be migrated.
* `process_leases` has **zero** rows in a live state (3123 `stopped`, 123
  `expired`) and 3125 of 3248 rows have an **empty `cwd`**. The relocation
  service's "no live process whose cwd is under the checkout" guard
  (`worktree_relocation.py:746 _bound_processes`) has therefore never fired in
  production and cannot be relied on as the live-writer signal for a lead or
  review checkout.

Three projects (`agent-orchestration`, `harness-runtime-environments`,
`harness-delivery-migration`) share `repo_path: /Users/josystem/hermes-orchestrator`
and differ only by `lead_worktree`. Because `dedicated_issue_path` derives
`<root>/<repo_path.name>-issue-<ISSUE>` (`worktrees.py:412-413`), those three
projects **collide on the same derived path today** for the same issue id. A
per-project `worktree_root` is what removes that latent collision — an argument
for this issue beyond tidiness.

---

## 1. What INFRA-385 actually landed

Merged as `dbdf917a` ("INFRA-385: candidate 2740cc7a0954", PR #349).

### Config key

`src/hermes_orchestrator/config.py:141`

```python
    worktree_root: Path | None = None
```

on `ProjectConfig` (`config.py:117`, `extra="forbid"`). One key, optional,
`None` preserves pre-385 behaviour byte-for-byte.

### Resolver

`src/hermes_orchestrator/config.py:290-303`

```python
    @property
    def issue_worktree_root(self) -> Path:
        """The one configured root an issue's (or its child/recovery
        lane's) dedicated worktree is derived under (INFRA-385)."""

        return self.worktree_root or self.repo_path.parent
```

with a deliberately separate compatibility accessor,
`config.py:306-317`:

```python
    @property
    def legacy_issue_worktree_root(self) -> Path:
        return self.repo_path.parent
```

The single derivation site is `src/hermes_orchestrator/worktrees.py:390-413`

```python
def dedicated_issue_path(
    repo_path: Path, issue_id: str, *, worktree_root: Path | None = None
) -> Path:
    ...
    root = worktree_root if worktree_root is not None else repo_path.parent
    return root / f"{repo_path.name}-issue-{issue_id}"
```

Only the **parent** changes; the directory name is untouched, so relocation is a
pure parent change and never a rename.

Validation at load: `config.py:1004-1044`

```python
def validate_worktree_root_disjoint_from_repo_path(
    *, alias: str, repo_path: Path, worktree_root: Path
) -> None:
```

refuses `worktree_root == repo_path`, `worktree_root` inside `repo_path`, and
`repo_path` inside `worktree_root`. Relative values resolve against the config
root at `config.py:1113-1131`.

Dual-path acceptance for pre-existing leases:
`worktrees.py:445-475 validate_issue_worktree_lease(..., worktree_root: Path | None = None)`
accepts a lease at **either** the configured-root path **or** the legacy
`repo_path.parent` path, so a lease created before `worktree_root` was
configured still validates, unmoved, until a relocation actually moves it.

### Migration / journal path

`src/hermes_orchestrator/worktree_relocation.py` — `WorktreeRelocation`
(`:251`), entry point `:280-282`:

```python
    def relocate(
        self, project_key: str, issue_id: str, *, worktree_root: Path
    ) -> RelocationResult:
        """Move the issue's owned checkout under ``worktree_root``."""
```

Three phases, two transactions, one external action (module docstring
`worktree_relocation.py:57-60`):

1. `_phase_one` (`:340`) — `BEGIN IMMEDIATE`; prove every refusal predicate
   (`_refuse_unless_relocatable`, `:585`); CAS `worktree_leases.cleanup_owner`
   from NULL to `relocate:<id>` in the **same transaction** as the
   `worktree.relocation_intended` event. **No new columns and no migration** —
   it reuses the existing `cleanup_owner`/`cleanup_claimed_at` claim with
   `worktrees.RELOCATION_OWNER_PREFIX` and `CHECKPOINT_CLAIM_TTL_SECONDS`.
2. `_phase_two` — `git worktree move` (`git.py:1091 worktree_move`).
3. `_phase_three` (`:844`) — `BEGIN IMMEDIATE`; CAS the lease path, rewrite
   non-terminal `subagent_packets.worktree` (`_rewrite_packets`, `:973`) and
   exact `worktree:<path>` claims in `work_nodes.claims_json` /
   `work_node_bindings.claims_json` (`_rewrite_claims`, `:1013`); re-prove HEAD;
   journal `worktree.relocated`.

Recovery is journal-driven (`_pending_intent`, `:784`; `_resume`, `:444`;
`_already_relocated`, `:811`): an intent with the checkout at the target resumes
phase 3, one still at the source reruns, anything else refuses
`relocation_ambiguous` with zero writes.

Live-writer deferral signals (module docstring `:17-31`): a non-terminal
`lead_assignments` row bound to the lease (`_live_assignment`, `:708`), a
non-terminal `subagent_packets` row naming the checkout (`_live_packet`, `:722`),
and a live `process_leases.cwd` at or under it (`_bound_processes`, `:746`).
`processes.py:251-259` extends `ProcessLeases.register`'s existing one-query
gate to refuse a new cwd under a relocating lease.

CLI: parser `cli.py:1794-1830` (`worktree-relocate --project P --issue I
[--worktree-root R] [--json]`), handler `cli.py:11898 _worktree_relocate`,
dispatch `cli.py:25226`. It defaults `--worktree-root` to
`project.issue_worktree_root` (`cli.py:11943`).

### Cleanup / inventory integration

* `worktrees.py:983-989 protected_worktree_paths(*, repo_path, lead_cwd=None,
  main_worktree=None, state_dir=None) -> ProtectedPaths` with precedence tuple
  `_PROTECTED_EXACT_PRECEDENCE = ("repo_path", "lead_cwd", "main_worktree")`
  (`worktrees.py:950-954`); single predicate `worktrees.py:1017
  _untracked_sweep_excluded`.
* `worktrees.py:3629 inventory(...)` — `SELECT * FROM worktree_leases ORDER BY
  acquired_at ASC, rowid ASC` (`:3705`), plus one synthesized `state='untracked'`
  observation per `git worktree list` path no lease names.
* `worktrees.py:6394 report_remaining(project_key, *, git_worktrees,
  protected=None)` — the operator/INFRA-386 view.
* `cli.py:4399 _classify_worktree_kind` — `protected` → `issue` (has a lease) →
  `child` (some `subagent_packets.worktree` row ever named it) → **`scratch`**.
* `cli.py:4206 _reclaim_untracked_worktrees(..., lead_cwd=None, state_dir=None)`
  — the automatic sweep; composed with `lead_cwd=project.lead_cwd` at
  `cli.py:4960` (sweep) and `cli.py:4469` (`--report`).

### Threading sites (where `issue_worktree_root` is actually consumed)

`cli.py:6612`, `cli.py:7468-7470`, `cli.py:11943`, `cli.py:15776`,
`cli.py:23557`, `cli.py:25742`, `runtime.py:2752-2754`, and inside the cell
service `cells.py:1850/1899-1902/5472/5528`.

---

## 2. The review lane's checkout today

### Where its path is decided

Two places, the same rule, neither configurable:

**A. One-shot CLI** — `cli.py:7112 _open_rotation_collaborators(settings,
runtime, *, lane_role=DEVELOPMENT_LANE, harness_project_key=None)`, decisive at
`cli.py:7175-7183`:

```python
    project_paths: Mapping[str, Path] = {
        alias: (
            _harness_lead_cwd(project.lead_cwd)
            if lane_role == HARNESS_LANE
            else project.repo_path
            if lane_role == REVIEW_LANE
            else project.lead_cwd
        )
        for alias, project in settings.projects.items()
    }
```

**B. Daemon** — `runtime.py:2078-2085`:

```python
            cmux_lane_project_paths: dict[tuple[str, str], Path] = {
                (alias, lane): path
                for alias, project in settings.projects.items()
                for lane, path in (
                    (HARNESS_LANE, _harness_lead_cwd(project.lead_cwd)),
                    (REVIEW_LANE, project.repo_path),
                )
            }
```

Consumed by the seater at `cmux_surfaces.py:5199-5201`:

```python
        cwd = self._lane_project_paths.get(
            (project_key, lane_role), self._project_paths.get(project_key)
        )
```

then realpath'd and frozen at `cmux_surfaces.py:2978` before launch.

So: **the Reviewer's cwd is `settings.projects[project].repo_path`** — the
project's stable primary checkout. Verbatim rationale at `cli.py:7171-7174`,
`runtime.py:2067-2076` and `cmux_surfaces.py:5191-5195` ("the review lane
resolves to the project's REPOSITORY ROOT … never the Builder's `lead_cwd`. No
new config key.").

### The command surface

Parser `cli.py:3223-3269`: `--project`, `--lane
{development,harness,review}`, `--issue`, `--release`, `--harness-run`,
`--json`. **No `--worktree`/`--cwd`/path argument.** Handler
`cli.py:8837 _start_review_lane`, which refuses `--issue` (`:8855`) and
`--harness-run` (`:8866`) and calls `recovery.recover(args.project, adopt=True)`
(`cli.py:8923`).

Managed relaunch: `review_seat_lane.py:487 _relaunch(...)` passes **no cwd at
all** (`:564-572`, `self._launcher.ensure(..., lane_role=REVIEW_LANE)`); the cwd
is derived entirely from `lane_role` inside `CmuxLeadSeater.ensure`
(`cmux_surfaces.py:5037`) → `cmux_surfaces.py:5199`. Restore after a cmux
restart uses the same mapping via `cmux_surfaces.py:2072 _lane_cwd`, called at
`:2410-2415`.

`review-context` (`cli.py:2256` parser, `cli.py:16933 _review_context`) is
**directory-independent**: it resolves `state_dir` (`cli.py:13284
_intake_state_dir`, default `~/.local/share/hermes-orchestrator`), opens
`state_dir/state.db` and reads manifests from `state_dir/manifests`; identity
comes from `worker_bindings.session_id`, never from a path. So acceptance item
"`review-context` resolves for it" is satisfied by construction once the seat is
bound; it is not a path dependency.

### What would have to change

1. Derive a review-lane path under the project root, the same way the harness
   lane already does. The template exists verbatim: `cli.py:7064-7081
   _harness_lead_cwd(lead_cwd) -> lead_cwd.parent / f"{lead_cwd.name}-harness"`,
   provisioned by `cells.py:168-208 ensure_harness_checkout(git, *, repo_path,
   harness_path, expected_branch=None) -> HarnessCheckoutStatus` (validate if
   registered in `git worktree list`, provision via `worktree_add_detached` if
   absent, refuse fail-closed if a foreign directory sits there), invoked from
   `cli.py:7245-7249`. A review lane needs exactly this shape with a path under
   `issue_worktree_root`.
2. Change the two composition sites (`cli.py:7175-7183` and
   `runtime.py:2078-2085`) to yield that path for `REVIEW_LANE`.
3. **Folder-trust pre-acceptance (INFRA-396 D-1)** — the new path must land in
   the `ProfileBootstrap` union, or the launch stops on an unobservable dialog.
   `profiles.py:2369 class ProfileBootstrap`, `:2430-2437 __init__(registry, *,
   repo_paths, layout=None)`, `:2439 ensure(alias) -> bool`, `:2469 _ensure_dir`.
   It writes `<CLAUDE_CONFIG_DIR>/.claude.json` (`profiles.py:2478`) and sets, per
   path, `profiles.py:2503-2506`:

   ```python
            existing_entry = projects.get(repo_path)
            entry = dict(existing_entry) if isinstance(existing_entry, dict) else {}
            entry["hasTrustDialogAccepted"] = True
            projects[repo_path] = entry
   ```

   The D-1 union is `cli.py:7194-7204` (`managed_repo_paths = every lead_cwd +
   every project_paths value`) and `runtime.py:2086-2099`. Because the union is
   built **from** `project_paths`/`cmux_lane_project_paths`, changing the review
   entry in those comprehensions carries the trust pre-acceptance automatically.
   Adding the path only to the seater's cwd mapping and not to that union
   re-opens D-1 exactly.
4. **`_forbidden_lane_paths` must learn the review lane.** `cells.py:5598-5609`:

   ```python
        denied: list[Path] = [Path.cwd()]
        for lane in (DEVELOPMENT_LANE, HARNESS_LANE):
            path = self._lane_project_paths.get((cell.project_key, lane))
   ```

   `REVIEW_LANE` is absent, and `runtime.py:2756-2759` puts only `HARNESS_LANE`
   into `ProjectCellService.lane_project_paths`. Today the Reviewer's checkout is
   protected only **incidentally**, because it equals `repo_path`, which
   `worktrees.py:507-513` denies outright. Once the review lane moves to its own
   derived worktree, that incidental protection disappears and an issue lane
   could lease the Reviewer's checkout. This is a required companion change, not
   an optional one.
5. `protected_worktree_paths` (`worktrees.py:983`) has three exact slots
   (`repo_path`, `lead_cwd`, `main_worktree`) plus `state_dir`. The review lane
   checkout needs a fourth, or the untracked sweep can classify it as eligible.

Separate, adjacent gate, unaffected by the move: `reviewer_seats.py:235
refuse_missing_review_gate`, called at `review_seat_lane.py:547-550` against the
profile config dirs, keyed off `HARNESS_LANE_ROLE` in the launch env
(`review_seat_lane.py:95-100`).

---

## 3. The live lead checkout

### Where the path is decided

`config.py:128`:

```python
    lead_worktree: Path | None = None
```

**It is never resolved.** In `load_settings`'s per-project loop, `repo_path`
(`config.py:1094`), `worktree_recovery_archive_dir` (`:1102`) and
`worktree_root` (`:1113-1131`) are all expanded/resolved and validated;
`lead_worktree` gets no `expanduser()`, no `resolve()`, no relative-to-config-root
join, and — deliberately — no linked-worktree refusal (the `repo_path` guard at
`config.py:1132-1141` would reject it, since a lead worktree normally *is* a
linked worktree). The stored value is the raw YAML string.

The single accessor is `config.py:273-287`:

```python
    @property
    def lead_cwd(self) -> Path:
        ...
        return self.lead_worktree or self.repo_path
```

Read sites: `cli.py:4469`, `4960`, `6604-6605`, `7177/7181`, `7197`,
`15771-15772`, `19612/19618/19642`, `20192`, `23551-23552`;
`runtime.py:2082`, `2090`, `2237`; `worktrees.py:993` (docstring).
Durable counterparts: `channel_reconnect.py:545 durable_lead_cwds`, read at
`seat_capacity.py:978` and `channel_restore.py:1117`.

On this host `lead_worktree` is set for four of five projects in the runtime
`projects.yaml`; `config/projects.example.yaml` **documents it nowhere** — it has
zero `lead_worktree` entries, so an operator gets no guidance on the key this
issue proposes to change.

### Is there a safe rotation boundary? Not inside `rotate()`.

`lead_rotation.py:445 async def rotate(self, cell_id, *,
rearm_delivered_handoff=False) -> RotationReport`. Phases:
`precondition, queued, waiting_for_capacity, waiting_for_reseat, claim,
system_held, awaiting_handoff, transfer, seat, seat_pid, channel_registration,
channel_trust, complete, already_completed, completed_elsewhere`.

The production path is INFRA-302 "visible takeover": `_seat(..., resume=False,
commit_transfer=True)` (`:1138-1149`, `:750-760`) **stages the replacement beside
the still-live incumbent**, commits the transfer in one transaction
(`:2312-2318`), and only then closes the incumbent at `lead_rotation.py:2361`:

```python
                await self._seater.close_retired(incumbent)
```

`_seat`'s own docstring states the seat "is never retired, closed, or otherwise
modified here" (`:2095-2097`). The replacement's lifetime therefore **overlaps**
the incumbent's by construction. **There is no moment inside a rotation at which
the lead worktree is process-free**, so a move hooked into `rotate()` would move
a path under a live writer. The nearest quiescent phases (`queued`,
`awaiting_handoff`) still have the incumbent alive and cwd'd there.

The replacement's cwd is re-read from config at `lead_rotation.py:491`
(`replacement_cwd = str(self._cells.rotation_cwd(current_cell))`) →
`cells.py:2099 rotation_cwd(cell)`, which returns the cell's live `'fable'`
worktree lease path when it has an open claim and otherwise falls back to
`_cell_cwd` (= `lead_cwd`). So a rotation **does** re-read `lead_cwd`; it is the
directory, not the config read, that has no safe window.

The genuinely safe boundary is **between** a retirement and the next launch: no
live `project_cells` row for the project's development lane, no live cmux surface
binding, then move, then `start-lane --lane development` (or `adopt-hooks` /
`lead_restart.RestartStalledLead`, `hook_relaunch.py:117 class AdoptHooks`,
planned cwd via `lead_restart.py:797 planned_launch_cwd`) launches into the new
path.

### Is 385's journaled move reusable verbatim? **No.**

`WorktreeRelocation.relocate(project_key, issue_id, *, worktree_root)`
(`worktree_relocation.py:280`) is keyed on an `issue_id` and its whole fence is a
`worktree_leases` row: `_load_lease` (`:563`) refuses `lease_missing` when none
exists, and the claim is a CAS on `worktree_leases.cleanup_owner`. **The lead
checkout has no lease row** — it is explicitly *un*leaseable:
`worktrees.py:507-513`

```python
    for denied in (repo_path, *forbidden):
        if denied is not None and Path(denied).resolve() == path.resolve():
            raise IssueWorktreeRefused(
                f"{path.resolve()} is not leaseable as an issue lane: the "
                "coordinator, harness and primary checkouts are never "
                "bound to an issue"
            )
```

with `forbidden` composed from `project.lead_cwd` at `cli.py:6604` and
`cli.py:15771`, and it is in the cleanup hard-exclusions
(`_PROTECTED_EXACT_PRECEDENCE`, `worktrees.py:950-954`).

What **is** reusable is the *shape*, not the code: the three-phase
intent/move/commit journal, the `_at_or_under` / `_rewrite_path` /
`_rewrite_claims_json` helpers (`worktree_relocation.py:1054-1090`), and the
recovery predicate. What must be replaced is the claim substrate and the
live-writer predicate — for a lead checkout the honest signals are a live
`project_cells` row and a live `cmux_surface_bindings` row, **not**
`process_leases` (which on this host has zero live rows and 96% empty `cwd`s).

**Load-bearing hazard.** Because `lead_worktree` is stored unresolved
(`config.py:128`) while every consumer resolves at comparison time
(`worktrees.py:508`, `worktrees.py:1001-1010`, `channel_reconnect._canonical_path`),
a *stale* `lead_worktree` degrades silently: `Path.resolve(strict=False)`
succeeds on a nonexistent path, the protection entry names nothing real, and the
actual new lead checkout becomes an untracked, unprotected worktree the cleanup
sweep can classify as eligible. Any config edit that changes `lead_worktree`
must be atomic with the directory move, or the window between them is a
data-loss window.

---

## 4. Builder scratch worktrees

### How they are created

**Not by the harness.** `src/` contains zero occurrences of `scratchpad` or
`EnterWorktree`. Every `git worktree add` goes through three bounded primitives
whose path the harness derives:

| primitive | argv | callers |
| --- | --- | --- |
| `git.py:992 worktree_add_detached` | `git.py:1008` | `post_merge.py:650`, `cells.py:220` (`ensure_harness_checkout`), `aggregate_integration.py:427` |
| `git.py:1033 worktree_add_new_branch` | `git.py:1047` | `worktrees.py:596` (`prepare_issue_worktree`) |
| `git.py:1051 worktree_add_branch` | `git.py:1067` | `worktrees.py:588` (`prepare_issue_worktree`) |

None accepts an agent-supplied scratch path. A `…/scratchpad/wt445d` checkout can
only have come from the Builder's own bash `git worktree add`.

### Why they are invisible

Two layers:

1. **Ownership** is a `worktree_leases` row (`migrations/0018_worktree_leases.sql:8`,
   with `CREATE UNIQUE INDEX worktree_leases_live_path_idx ON worktree_leases(path)
   WHERE state != 'reclaimed'` at `:27`). A hand-made scratch checkout has none, so
   `worktrees.py:3629 inventory` only synthesizes it as `state='untracked'` when
   the caller passes `git worktree list` output, and `cli.py:4399
   _classify_worktree_kind` labels it `scratch`.
2. **Reclaimability** requires more than visibility. `cli.py:4206
   _reclaim_untracked_worktrees` considers *only* the intersection of
   (a) paths named by a durable `worktree.cleanup_candidate` event for the
   project (`_cleanup_candidate_paths`) and (b) paths `git worktree list`
   currently registers — minus the hard exclusions. Those events are journaled
   only by `SubagentPackets.accept` for an accepted packet's non-lease worktree
   (`subagent_packets.py:1829-1833`: *"A `worktree` that is not a lease path at
   all — a scratch or child worktree this ledger never registered as one — gets
   one durable `worktree.cleanup_candidate` event naming the path instead"*; the
   reader is `cli.py:4176 _cleanup_candidate_paths`, query at `cli.py:4188-4190`).
   A Builder's hand-made scratch checkout
   journals nothing, so it is **never nominated** and the sweep never looks at it.

So "invisible" is precise: the sweep's candidate set is event-driven, and nothing
ever emits the event for a hand-made checkout.

### Why `target-issue` failed with exit code 128

`git.py:743-749`:

```python
    def _run(self, args: tuple[str, ...], cwd: Path) -> GitResult:
        result = self._runner.run(args, cwd)
        if result.returncode != 0:
            raise GitError(
                f"git {args[1]} failed with exit code {result.returncode}"
            )
        return result
```

`args[1]` is `"worktree"`. `GitResult.stderr` is captured (`git.py:86`, `:140`)
and then **discarded** — nothing anywhere inspects it. There is **no** detection
of git's "branch is already checked out at …" and the holding path is never
named, even though `git worktree list --porcelain` (`git.py:1122`) is already a
port method. That is the entire reason the 2026-09-21 refusals read as a bare
`git worktree failed with exit code 128`.

Worse, on the `target-issue` path the error is **uncaught**:
`prepare_issue_worktree` raises `GitError` out of `issue_targeting.py:1911`,
whose handlers are `except IssueWorktreeRefused` (`:1922`) and `except
ValueError` (`:1929`) — `GitError` matches neither, and the CLI handler catches
only `IssueTargetingRefused` (`cli.py:23571-23576`). `reconcile --bind-issue-lane` is
the only path that prints it as a refusal (`cli.py:25745-25751`).

### Smallest change that makes a scratch worktree owned and reclaimable

Registering a scratch checkout as an issue **lease** does not work: it would be
refused downstream by `worktrees.py:445 validate_issue_worktree_lease`, which
requires the path to equal `dedicated_issue_path()`, and by the branch-equality
check. So the smallest viable change is two independent, small pieces:

1. **A supported creation command** that the Builder uses instead of raw `git
   worktree add`: create the checkout under `<scratch_root>/<project>/<name>`,
   then journal a `worktree.cleanup_candidate` event for that path. That single
   event is what admits it to the existing `cli.py:4206` sweep — no new table, no
   new claim, no new removal path. `aggregate_integration.py:205-217` already has
   an **unwired** `scratch_root: Path | None = None` constructor parameter,
   defaulting to the system temp dir at `:417`; wiring it is the harness-side half
   of the same knob.
2. **Name the holder on a 128.** On a `worktree add` failure, consult
   `git worktree list --porcelain` for a registry entry on the requested branch
   and refuse with that path plus the supported clearing command. This is
   independently valuable, is the actual cost the operator paid, and — per the
   "simple and agent-repairable" rule — turns a fail-closed state into one with a
   named clearing step.

Note (1) only works if the agent uses it. The durable enforcement — refusing a
`worktree add` outside the owned roots — is out of reach here, since the Builder
runs bash directly. Treat the command as the supported path and the improved
refusal as the safety net.

---

## 5. Config source vs working copy (acceptance item 4)

### What distinguishes them today: nothing structural

`config.py:1047`:

```python
def load_settings(repo_root: Path, state_dir: Path | None = None) -> Settings:
    resolved_root = repo_root.expanduser().resolve(strict=False)
    config_dir = resolved_root / "config"
```

`repo_root` is a plain argument. There is no env var (`HERMES_REPO_ROOT` /
`HARNESS_REPO_ROOT` do not exist; only `HERMES_HOME`, `runtime.py:1182`), no
git-root walk, no marker lookup. Precedence is exactly: `--repo-root` if given
(`cli.py:493`, `parser.add_argument("--repo-root", type=Path, default=Path.cwd())`;
same line in `account_switch.py:9224` and `impact_testing.py:2476`), **else
`Path.cwd()`**. Whichever directory the process is launched from *is* the config
source unless a flag says otherwise. The only persistent declaration lives
outside the checkout, baked into installed hook command strings:
`hook_install.py:1204`, `base = f"{launcher} --repo-root {repo_root} --state-dir {state_dir}"`.

And the fallback is silent — `config.py:1053-1054`:

```python
    if not projects_path.exists():
        projects_path = config_dir / "projects.example.yaml"
```

`git ls-files config/` shows `config/roles.yaml` **is tracked**, while
`.gitignore:21-26` ignores `config/projects.yaml`, `profiles.yaml`,
`accounts.yaml`, `linear.yaml`, `policies.local.yaml`, `providers.yaml`. So a
working copy and the config source are byte-identical for every tracked path;
the *only* difference is the presence of six gitignored files, and `load_settings`
degrades rather than refusing.

**This is not hypothetical — every plain worktree of this repo is already a
landmine.** Tracked `config/roles.yaml` declares a `workspace:` block
(`config/roles.yaml:64`) and names `harness-runtime-environments`,
`harness-delivery-migration`, `harness-lab` and `pr2-reboot`, none of which
`config/projects.example.yaml` declares. That is exactly the INFRA-481 fail-closed
branch, `config.py:1208-1220`:

```python
            if topology_error is not None:
                raw_templates_doc = roles_document.get("templates", {})
                declares_workspace = isinstance(raw_templates_doc, dict) and any(
                    isinstance(raw_template, dict) and "workspace" in raw_template
                    for raw_template in raw_templates_doc.values()
                )
                if declares_workspace:
                    raise ValueError(
                        "config/roles.yaml declares a Coordinator "
                        "workspace identity but the topology failed to "
                        f"load: {topology_error}"
                    )
```

Reproduced read-only in this worktree
(`load_settings(Path('/Users/josystem/hermes-orchestrator-issue-INFRA-428'))`):

```
ValueError project 'agent-orchestration' repo_path resolves to a linked git
worktree; configure the stable primary checkout
```

— a *different* fail-closed branch (`config.py:1132-1141`), reached earlier
because `projects.example.yaml` sets `repo_path: .`. Either way: **a working copy
fails closed with a bare `ValueError`, from any CLI entry point.** The Coordinator's
outage was the same class of failure on the *other* checkout.

### Existing markers, and what is missing

There is **no** marker, sentinel, registry or validation for "this is the runtime
config source". What exists is adjacent and marks the opposite or something else:

* `migration_env.py:48 ISOLATION_MARKER = ".fable-isolated-worktree"`, written by
  `mark_isolated_worktree` (`:908-925`), which explicitly **refuses the primary
  checkout** (`:917-921`). It marks a *disposable* worktree.
* `graph_lifecycle.py:549 _GIT_IDENTITY_MARKER_FILENAME = "hermes-worktree-identity"`
  — a per-checkout UUID placed in the **git admin dir, not the working tree**
  (`graph_lifecycle.py:895`, `:1334`) precisely so it can never be committed. It
  says *which* checkout this is, never what role it plays.
* `config.py:1132-1141` is the only "is this the primary checkout" test in the
  codebase — and it is per-project `repo_path`, not `repo_root`. Nothing
  validates that `cwd == repo_path`, that `repo_root == repo_path`, or that
  `repo_root` is even a git repository.
* `roles validate` (parser `cli.py:2669-2675`, impl `cli.py:18760`) checks only
  YAML/topology shape and cross-references. A validate run inside a stray working
  copy passes identically to one in the live config root.

### The smallest durable marker

Follow the `graph_lifecycle` precedent, inverted: a **one-line, gitignored,
working-tree file at the config root** — e.g. `config/.harness-config-source`
containing the `state_dir` it is paired with and a mint timestamp — plus:

1. `load_settings` refuses with a **named** error (not a bare `ValueError`) when
   `config/projects.yaml` is absent *and* `config/roles.yaml` names projects the
   example file does not declare, saying the resolved `repo_root`, the unmatched
   keys and the two files. That is INFRA-481's acceptance and is the
   *person-and-tool-readable* half.
2. The marker file's presence is what turns the silent `projects.example.yaml`
   fallback (`config.py:1053-1054`) from "quietly load examples" into "this is a
   working copy, not the config source; pass `--repo-root <source>`".

A file in the working tree is legible to a person doing `ls` and to a tool doing
one `exists()` — no schema, no table, no migration. Because it is gitignored it
cannot travel with a `git worktree add`, which is exactly the property needed.

**Structural half, which matters more than the marker.** Today the Reviewer's cwd
*is* `repo_path` (`cli.py:7179`, `runtime.py:2083`), and the Builder's wrapper
uses the same directory as `--repo-root`. That is how a live agent came to
fast-forward and delete files inside the config source. **Moving the review lane
out of `repo_path` (slice B) removes the last routine writer from the config
source**, which addresses acceptance item 4 more durably than any marker. The
marker is the belt; slice B is the braces.

---

## 6. Already delivered / wrong / better separate

**Already delivered**

* The configured root, resolver, disjointness validation, dual-path lease
  acceptance, journaled issue relocation and cleanup/inventory integration are
  all merged (§1). This issue adds **no new mechanism** for issue lanes.
* `cmux_surfaces` already carries a `(project_key, lane_role) → path` override
  (`:2154`, `:5199`) — the seam the review lane needs already exists and is
  already read.
* `cells.py:168 ensure_harness_checkout` is a working validate-then-provision
  lane checkout, exactly the shape a review-lane checkout needs.
* `aggregate_integration.py:211` already takes a `scratch_root`; it is simply
  never wired.

**Not delivered, and required by this issue but not stated in it**

* `cells.py:5598 _forbidden_lane_paths` does not include `REVIEW_LANE`, and
  `runtime.py:2756` feeds only `HARNESS_LANE` into
  `ProjectCellService.lane_project_paths`. Moving the review lane off `repo_path`
  **silently removes** its protection from issue leasing. This must land with the
  move.
* `protected_worktree_paths` (`worktrees.py:983`) has no slot for a review-lane
  checkout.

**Wrong as stated**

* *"Folder-trust pre-acceptance (INFRA-396's D-1 fix) covers that path."* It does
  **not** cover a new path automatically in any reading where the seater's cwd is
  changed independently. It covers it only because `managed_repo_paths` is
  derived from the same comprehension (`cli.py:7194-7204`,
  `runtime.py:2086-2099`). If the implementation adds the review path anywhere
  else, D-1 reopens. Stated as an invariant to preserve, not a fact to rely on.
* *"The same rule 385 uses"* for the live lead checkout. 385's rule is a CAS on a
  `worktree_leases` row; the lead checkout has none and is structurally
  unleaseable (`worktrees.py:507-513`). The journaled *shape* transfers; the code
  does not. And 385's live-writer predicate leans on `process_leases`, which is
  empty on this host — for a lead checkout the live-writer signal must be the
  `project_cells` row and its cmux binding.
* *"A Builder scratch worktree is visible in the harness's owned inventory."*
  "Owned" means a `worktree_leases` row, and a scratch checkout cannot hold one
  (it fails `validate_issue_worktree_lease`). The achievable acceptance is
  *nominated and reclaimable* — a `worktree.cleanup_candidate` event plus the
  existing `cli.py:4206` sweep — and `cli.py:4399` already classifies it
  `scratch`. Recommend restating the acceptance in those terms rather than
  inventing a second ownership table.

**Better as a separate issue**

* The `load_settings` named-refusal and `roles validate` config-pair check are
  **already INFRA-481's revised acceptance**, filed and scoped there. Do not
  re-implement them here. INFRA-428 should carry only the marker file and the
  structural move; the diagnosability fix belongs to 481.
* The `git worktree` 128 → named refusal naming the holding path is a general
  git-port improvement (`git.py:743`) that helps every `worktree add` caller, not
  just scratch. It is small enough to keep in slice D, but if 428 must ship
  narrow, it is a clean standalone.
* `config/projects.example.yaml` documents neither `lead_worktree` nor the
  per-project `worktrees/<project>` convention. Worth a doc-only follow-up.
* Renaming `pr2` vs `pr2-reboot` between `projects.yaml` and `roles.yaml`
  (INFRA-481 note 3) — separate.
* INFRA-459 (cmux workspace naming/grouping) is genuinely disjoint: it touches
  titles and groups, not paths. Keep them apart.

**A real ordering constraint the issue does not mention**

Setting `worktree_root` for `agent-orchestration`, `harness-runtime-environments`
and `harness-delivery-migration` — three projects sharing one `repo_path` — is
*required* for correctness, not just tidiness: their derived issue paths collide
today (`worktrees.py:412-413`). Per-project roots fix it; a single shared
`Work/harness/worktrees` root would not.

---

## Slice decomposition

Five slices. **Slice A must land first** — every other slice derives a path from
the configured root, and A is the only one that can be proven without moving
anything.

### Slice A — configure and prove the per-project root (no moves)

Lands the configuration INFRA-385 shipped but never turned on, and the derivation
helper the other slices consume.

* **Files**: `config/projects.example.yaml` (document `worktree_root`,
  `lead_worktree` and the `Work/harness/worktrees/<project>` convention);
  `src/hermes_orchestrator/config.py` (a `project_worktree_root`-shaped accessor
  and, if needed, a `scratch_root` sibling key with the same disjointness
  validation); `src/hermes_orchestrator/worktrees.py` (no behaviour change).
* **Tests**: `tests/test_config.py` — a per-project `worktree_root` under
  `Work/harness/worktrees/<project>`; three projects sharing one `repo_path` get
  three distinct derived issue paths (the collision proof);
  `validate_worktree_root_disjoint_from_repo_path` refuses each of the three
  nesting cases for the new key too.
* **Acceptance**: `worktree-relocate --project P --issue I` with no
  `--worktree-root` targets `Work/harness/worktrees/<project>/<repo>-issue-<I>`;
  every existing lease still validates unmoved via
  `legacy_issue_worktree_root`; zero live moves performed.
* **Live-writer risk**: none. Configuration only.

### Slice B — review lane checkout under the project root

* **Files**: `cli.py:7064-7081` (a `_review_lane_cwd` sibling of
  `_harness_lead_cwd`, derived under the configured root), `cli.py:7175-7183`,
  `cli.py:7245-7249` (a `ensure_review_checkout` call), `runtime.py:2078-2085`,
  `cells.py:168` (generalize `ensure_harness_checkout`, or add its twin),
  `cells.py:5598-5609` (add `REVIEW_LANE` to the forbidden-lane loop),
  `runtime.py:2756-2759` (feed the review entry into
  `ProjectCellService.lane_project_paths`), `worktrees.py:950-954` / `:983-989`
  (a protected slot for the review checkout).
* **Tests**: `tests/test_cli.py` — `_open_rotation_collaborators(lane_role=review)`
  yields the derived path and that path appears in `managed_repo_paths` (the D-1
  regression); `tests/test_cells.py` — `_forbidden_lane_paths` denies the review
  checkout, and `prepare_issue_worktree` refuses it fail-closed;
  `tests/test_runtime.py` — the daemon's `cmux_lane_project_paths` carries the
  same path; a provisioning test for the validate/provision/refuse-foreign
  branches.
* **Acceptance**: a fresh `start-lane --project P --lane review` creates and
  launches in `Work/harness/worktrees/<project>/review-lane`; folder trust is
  pre-accepted for that path in the Reviewer profile's `.claude.json`;
  `review-context` resolves for the bound session; no issue lane can lease that
  path.
* **Live-writer risk**: **none on this host** — `project_cells` has no `review`
  row, so there is no running Reviewer to move out from under. Land this before
  the first managed Reviewer launch and no migration is ever needed. This is the
  single strongest argument for doing B early.

### Slice C — Builder scratch under an owned, reclaimable root

* **Files**: `config.py` (consume A's `scratch_root`), `cli.py` (a
  `scratch-worktree add|list|remove` command creating under
  `<scratch_root>/<project>/` and journaling `worktree.cleanup_candidate`),
  `aggregate_integration.py:205-217`/`:417` (wire `scratch_root` through from the
  project config instead of the system temp dir), `runtime.py` (pass it).
* **Tests**: `tests/test_cli.py` — creating a scratch worktree journals the
  candidate event and the existing `_reclaim_untracked_worktrees` then removes it
  when clean and retained, and defers it when dirty or unretained;
  `tests/test_aggregate_integration.py` — the combined-head scratch lands under
  the configured root.
* **Acceptance**: a scratch worktree created through the command shows as
  `kind=scratch` in `worktree-cleanup --report` with a concrete disposition, and
  is reclaimed by the ordinary sweep once its branch is contained in the
  integration branch.
* **Live-writer risk**: none for new scratch worktrees. The four existing ones
  under `/private/tmp/.../scratchpad/` are **live** (they hold
  `prep/infra-394-stage3`, `prep/infra-424`, `prep/infra-445-slice-a`,
  `prep/infra-445-slice-c`) and must be left alone; retire them by hand as their
  work finishes, never by a migration.

### Slice D — name the holder when `git worktree add` fails

* **Files**: `git.py:743-749` (carry `stderr` into `GitError`), a
  `worktree_holder_of(repo_path, branch)` helper over `git worktree list
  --porcelain` (`git.py:1122`), `worktrees.py:588/596` (`prepare_issue_worktree`
  translates the failure into an `IssueWorktreeRefused` naming the holding path
  and the clearing command), `issue_targeting.py:1911-1935` (catch it),
  `cli.py:23571-23576` / `cli.py:25745-25751` (print it as a refusal, not a
  traceback).
* **Tests**: `tests/test_worktrees.py` — a branch already checked out elsewhere
  refuses with the holding path in the message; `tests/test_issue_targeting.py` —
  `target-issue` returns a refusal rather than an uncaught `GitError`.
* **Acceptance**: `target-issue <ISSUE> --branch <B>` where `B` is checked out in
  a scratch worktree refuses with that path and the supported clearing step; no
  traceback; zero writes.
* **Live-writer risk**: none. Error-path only.

### Slice E — live lead checkout: inventory, marker, and a boundary-gated move

Last, and the only slice that can move a path a human is sitting in.

* **Files**: `config.py:128` (resolve/expand `lead_worktree` at load, closing the
  stale-path degradation), `config.py:1053-1054` + the marker check (acceptance
  item 4's marker; **the named-refusal text belongs to INFRA-481**),
  `worktrees.py:983-989` (inventory the lead checkout explicitly rather than only
  excluding it), a `lead-worktree-relocate` command modelled on
  `worktree_relocation.py`'s three-phase journal but fenced on `project_cells` +
  `cmux_surface_bindings` instead of a lease CAS.
* **Tests**: `tests/test_config.py` — a relative/`~` `lead_worktree` resolves; a
  working copy with no local `projects.yaml` is identified as such;
  a new `tests/test_lead_relocation.py` — refuses with zero writes when a live
  development cell or cmux binding exists; resumes from a journaled intent;
  refuses `relocation_ambiguous` on any other placement.
* **Acceptance**: with no live cell for the project, the command moves
  `hermes-orchestrator-live` to
  `Work/harness/worktrees/agent-orchestration/live/` with HEAD, branch and dirty
  edits intact, rewrites `lead_worktree` atomically with the move, and the next
  `start-lane --lane development` launches there. With a live cell it refuses and
  names the retirement step.
* **Live-writer risk**: **this is the slice that can move a path under a live
  writer.** Flagged explicitly:
  * There is **no** process-free window inside `lead_rotation.rotate()`
    (`:2312-2318`, `:2361`) — the replacement overlaps the incumbent by design.
    A move must never be hooked into `rotate()`.
  * `process_leases` is not a usable guard here (zero live rows, 96% empty
    `cwd`). Fence on `project_cells` state plus live `cmux_surface_bindings`.
  * A config edit that changes `lead_worktree` without moving the directory in
    the same operation leaves the real checkout unprotected and sweepable
    (`worktrees.py:1001-1010` resolves a nonexistent path without complaint).
    Config rewrite and `git worktree move` must be one journaled operation.
  * The Builder currently runs in `hermes-orchestrator-live`. Schedule this
    slice's migration for a deliberate Builder relaunch, not a rotation.

### Ordering

**A → B → (C, D in parallel) → E.**

A is the prerequisite for every derived path. B is urgent-early for a reason that
disappears if it slips: no managed Reviewer has launched on this host yet, so
today it is a greenfield path change and tomorrow it is a migration. C and D are
independent of each other and of B. E is last because it is the only slice with a
live-writer hazard and the only one that benefits from A–D already proving the
root convention on real paths.
