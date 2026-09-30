# INFRA-428 slice A — configure and prove the per-project worktree root

Slice A of the decomposition in `docs/infra-428-diagnosis.md`. It configures the
mechanism INFRA-385 merged but never turned on, and fixes the latent path
collision the diagnosis found (`§0`, "A real ordering constraint the issue does
not mention"). **It moves nothing.** No checkout is relocated, no lease path is
rewritten, no live configuration is edited by this change.

---

## What changed

### 1. `ProjectConfig.project_key` — the project's identity, in the config object

`src/hermes_orchestrator/config.py`

A project's identity was present only as the mapping key in
`config/projects.yaml`; the `ProjectConfig` built from it did not carry it, so
nothing derived from a project config could tell two projects apart. A new
optional field carries it:

```python
    project_key: str | None = None
```

`load_settings` sets it unconditionally from the registry alias, immediately
after `ProjectConfig.model_validate(project)`:

```python
        validated = validated.model_copy(update={"project_key": alias})
```

Unconditionally, so a stray `project_key:` written in YAML is *overwritten*
rather than refused — no new fail-closed state, nothing new to clear. (`ProjectConfig`
is `extra="forbid"`, so without this the key would have become a new load-time
refusal.) `load_settings` is the only place in `src/` that constructs a
`ProjectConfig`, so no production project can be loaded without a key.

### 2. `issue_worktree_root` is the project's own folder under the shared root

```python
        if self.worktree_root is None:
            return self.legacy_issue_worktree_root
        if not self.project_key:
            return self.worktree_root
        return self.worktree_root / self.project_key
```

`worktree_root` changes meaning from "this project's root" to "the **shared**
harness worktrees root"; each project's folder underneath it is named for its
alias. `legacy_issue_worktree_root` (`repo_path.parent`) is untouched.

`worktrees.py` is **unchanged**: `dedicated_issue_path` still derives
`<root>/<repo_path.name>-issue-<ID>`, and `validate_issue_worktree_lease` still
accepts either the configured-root path or the legacy path.

### 3. `config/projects.example.yaml`

Documents `worktree_root` as the shared root with a per-project folder under it,
documents `lead_worktree` (which the example file previously did not mention at
all — diagnosis §3), configures a root for `agent-orchestration`, and adds an
`example-sharing-one-repo-path` project registered against the **same**
`repo_path` and the **same** `worktree_root`, so the file itself demonstrates the
collision case and its resolution. The example uses the relative value
`../harness-worktrees` to stay portable; the live host's shared root is
`/Users/josystem/Work/harness/worktrees`.

**That file is not only documentation: it is the fallback registry.**
`load_settings` reads `config/projects.example.yaml` whenever
`config/projects.yaml` is absent (`config.py:1097-1098`), and so do
`_topology_known_projects` (`config.py:896-897`) and `known_projects_from_file`,
which backs `roles validate --projects-file`. So for any checkout without its own
`projects.yaml`, a real `load_settings` now sees a configured `worktree_root` for
`agent-orchestration` and a second, phantom `example-sharing-one-repo-path`
project in `settings.projects` that the harness will iterate over. Live impact on
this host is nil — neither the lead checkout nor any issue lane has a
`config/projects.yaml`, *and* the example's `repo_path: .` makes `load_settings`
fail closed there anyway with `repo_path resolves to a linked git worktree`
(`config.py:1185-1190`) — but the two changes are behaviour, not prose, and are
recorded here as such.

---

## The collision, and why the fix has this shape

**The defect.** `worktrees.dedicated_issue_path` (`worktrees.py:412-413`) derives
the lane's directory *name* from `repo_path.name` alone. `agent-orchestration`,
`harness-runtime-environments` and `harness-delivery-migration` all set
`repo_path: /Users/josystem/hermes-orchestrator` and differ only by
`lead_worktree`, so for one issue id all three derive the identical path
`/Users/josystem/hermes-orchestrator-issue-<ID>`. The second project to bind that
issue cannot get a lane: `worktree_leases_live_path_idx` is unique on a live
path, and `prepare_issue_worktree` finds a registered checkout on another
branch. It fails closed, but confusingly, and the operator has no way to read
the cause out of the refusal.

**The decision the brief asked for: the project key belongs in the path, and the
configured root is not the whole answer.**

A per-project configured root *can* express the same layout — the operator writes
`worktree_root: .../worktrees/agent-orchestration` three times, with three
different last segments. But that is a convention, not a property. Three things
argue against leaving it there:

1. The natural configuration is the colliding one. The obvious thing to write for
   three projects is the same shared root, because that is what the key looks
   like it means. That spelling reproduces the exact defect this slice exists to
   remove.
2. The property is provable only with the alias in the derivation. With the
   alias appended, two distinct aliases produce two distinct final path segments,
   so two projects can never derive the same issue root — *whatever* the operator
   writes, including the same literal root for every project. Without it, the
   invariant is "the operator wrote three different values", which no code can
   check without a new load-time refusal.
3. It matches the issue's own stated outcome: one folder per project at
   `Work/harness/worktrees/<project>/`. The `<project>` segment is now produced
   by the same code that produces the rest of the path, instead of being retyped
   per project.

**What this fix deliberately does not do**, and why:

* It does not touch the **directory name**. INFRA-385's invariant is that moving
  to a configured root is a pure parent change and never a rename
  (`worktrees.py:404-410`), which is what lets `worktree_relocation`'s
  `git worktree move` be a plain move. Putting the project key in the name would
  break that and would also change `legacy_issue_worktree_root`'s derived name,
  invalidating every existing lease.
* It does not change the **unconfigured** default. A project with no
  `worktree_root` still derives `repo_path.parent`, byte-for-byte. All 39 live
  leases sit at that legacy root; they keep resolving, and nothing already leased
  moves. The three colliding projects therefore still collide *until the operator
  configures the root below* — that is the intended sequencing, because the
  alternative (changing the default derivation) would invalidate every live lease
  at once.
* It adds **no new validation and no new refusal**. The existing
  `validate_worktree_root_disjoint_from_repo_path` is *re-pointed*, not
  duplicated: `load_settings` now hands it `validated.issue_worktree_root` —
  the path production actually derives from — instead of the bare configured
  root. Per the operator rule, deleting or redirecting a check beats adding one:
  the collision is removed structurally rather than by a load-time refusal that
  would fail closed on today's live `projects.yaml` and take the runtime down.
* It does **not** validate the alias's shape. The alias is joined as a path
  segment and nothing normalises it, so the "by construction" property is
  bounded: two aliases that are plain path segments can never produce the same
  final segment, but two aliases that differ textually and traverse to one
  directory (`ao` and `other/../ao`) still resolve to a single lane. That is a
  self-inflicted operator typo with no live consequence, and an alias-shape
  validator is exactly the new fail-closed state the operator rule says not to
  add. The consequence that *did* matter is closed by the re-pointed check
  above: before it, an alias containing `..` could put a lane **inside**
  `repo_path` while the configured root read as perfectly disjoint — defeating
  the one invariant INFRA-385's validator exists to hold.

  Re-pointing the check changes which configurations are refused in one further
  way, deliberately: a configured root that *contains* `repo_path` (`root:
  /Users/josystem`, `repo_path: /Users/josystem/hermes-orchestrator`) used to be
  refused outright, and is now refused only when the derived
  `<root>/<alias>` still contains, equals or nests inside `repo_path`. With a
  distinct alias the lanes land in a sibling folder that cannot contain the
  primary checkout, so the invariant holds and the refusal is no longer earned.
  The check now tracks the real path rather than a proxy for it.
* A `ProjectConfig` constructed **directly** (no `project_key`) returns the
  configured root unchanged, exactly as INFRA-385 shipped it. The precondition
  of the collision invariant is therefore worth stating plainly: **no LOADED
  configuration can reach that branch.** `load_settings` is the only site in
  `src/` that builds a `ProjectConfig`, it sets `project_key` from the registry
  alias unconditionally, and no `model_copy` or dump/reload round-trip in `src/`
  drops it. Every direct-construction site today is in `tests/` (71 of them,
  none of which sets `worktree_root`, so none reaches the branch either). The
  fallback is kept rather than made a required field so INFRA-385's behaviour
  for directly-built configs stays byte-compatible and those 71 sites stay
  untouched.

**One behaviour change to a merged contract.** For a project that *has* a
configured `worktree_root`, `issue_worktree_root` now returns `<root>/<alias>`
instead of `<root>`. Live impact is zero: no project on the host configures
`worktree_root` today (diagnosis §0), so no derived path changes and no lease is
affected. One INFRA-385 test
(`test_configured_worktree_root_is_resolved_and_used`) asserted the old shape and
was updated.

**Left literal on purpose:** `worktree-relocate --worktree-root R` is an explicit
operator override and stays exactly the path typed. Only the *default*,
`project.issue_worktree_root`, gains the alias segment. An override is a
deliberate one-off; silently appending the alias to it would make the flag unable
to express an exact path, which is the whole point of an escape hatch, and would
break the existing override cases in `test_worktree_relocation.py`.

The consequence, and the help text that had to change with it: **the value to
pass to `--worktree-root` is the lane's FINAL PARENT — the project's own folder,
`<worktree_root>/<alias>` — not the shared root written in `projects.yaml`.**
Before this slice those were the same string; after it they are not. The flag's
help said "defaults to the project's configured issue worktree root", which reads
as an instruction to pass the configured value, and doing that now lands the lane
one level too high and the lease is refused:

```
lease 'lease-1' names path '<root>/repo-issue-ENG-1', not the issue's
  dedicated path '<root>/demo/repo-issue-ENG-1' (nor its legacy default-root
  path '<parent>/repo-issue-ENG-1')
```

The help string (`cli.py`, the `--worktree-root` argument on `worktree-relocate`)
and the comment on the default branch now say so. The state stays
agent-repairable, per the operator rule: the refusal names the exact path to get
to, and the way back is one command — `worktree-relocate --project P --issue I`
with no flag — which relocates the lane onto the default derivation and makes the
lease validate again.

---

## What the operator / Coordinator must add to the real `projects.yaml` — **both of them**

This slice edited **no** registry. Its entire effect is gated behind this manual
step (§"Ship as a production no-op" below), so the step has to be right.

**There are TWO live project registries on this host, and they are not the same
file.** Both are gitignored, both are read by a real `load_settings`, and they
register different alias sets and different names for the same jo-loans project.
Read-only inspection, 2026-09-22:

| File | Aliases it registers | Which checkout it serves |
| --- | --- | --- |
| `/Users/josystem/hermes-orchestrator/config/projects.yaml` | `agent-orchestration`, `harness-lab`, **`pr2`** (3) | the **primary checkout** — `repo_path`, the Reviewer's cwd, and the Builder's `--repo-root` (diagnosis §0). Every CLI call made with `--repo-root /Users/josystem/hermes-orchestrator` derives from this file. |
| `/Users/josystem/Work/hermes-start-lane-recovery/config/projects.yaml` | `agent-orchestration`, `harness-runtime-environments`, `harness-delivery-migration`, `harness-lab`, **`pr2-reboot`** (5) | the **runtime config source** the daemon is started from (INFRA-481). |

The one line to add is the same for every project block in both files, because
the alias segment is appended by the code, not typed:

```yaml
    worktree_root: /Users/josystem/Work/harness/worktrees
```

**Both files must be updated in the same sitting.** They are two inputs to the
same derivation: `issue_worktree_root` is `<worktree_root>/<alias>`, so a project
that has the root in one file and not the other derives two different roots
depending on which side is asking. The daemon binds a lane under the new root;
every CLI call made with `--repo-root /Users/josystem/hermes-orchestrator` then
derives the legacy path and refuses the lease it just created. The refusal, from
a real `bind_issue_worktree` followed by a real `validate_issue_worktree_lease`
across the two files (critique probe P9):

```
lease 'wt-1' names path
  '<root>/agent-orchestration/hermes-orchestrator-issue-INFRA-1', not the
  issue's dedicated path '/Users/josystem/hermes-orchestrator-issue-INFRA-1'
  (nor its legacy default-root path
  '/Users/josystem/hermes-orchestrator-issue-INFRA-1')
```

The dual-path acceptance does **not** rescue this. It accepts *legacy or
configured*, and the un-edited side derives legacy as both, so the lane the other
side created is refused by `target-issue`, `reconcile --bind-issue-lane` and
everything else reaching `issue_targeting.py`'s validation. That is a wedged
lane, and it is exactly the "which checkout is the config source" confusion that
caused INFRA-481.

### Paste block A — `/Users/josystem/hermes-orchestrator/config/projects.yaml` (primary checkout; 3 aliases)

Note the alias is `pr2` here, **not** `pr2-reboot`. Add the one line inside each
existing block; do not remove or reorder anything else:

```yaml
projects:
  agent-orchestration:
    # ... existing keys unchanged (repo_path, lead_worktree, ...) ...
    worktree_root: /Users/josystem/Work/harness/worktrees

  harness-lab:
    # ... existing keys unchanged ...
    worktree_root: /Users/josystem/Work/harness/worktrees

  pr2:
    # ... existing keys unchanged ...
    worktree_root: /Users/josystem/Work/harness/worktrees
```

### Paste block B — `/Users/josystem/Work/hermes-start-lane-recovery/config/projects.yaml` (runtime config source; 5 aliases)

```yaml
projects:
  agent-orchestration:
    # ... existing keys unchanged (repo_path, lead_worktree, ...) ...
    worktree_root: /Users/josystem/Work/harness/worktrees

  harness-runtime-environments:
    # ... existing keys unchanged ...
    worktree_root: /Users/josystem/Work/harness/worktrees

  harness-delivery-migration:
    # ... existing keys unchanged ...
    worktree_root: /Users/josystem/Work/harness/worktrees

  harness-lab:
    # ... existing keys unchanged ...
    worktree_root: /Users/josystem/Work/harness/worktrees

  pr2-reboot:
    # ... existing keys unchanged ...
    worktree_root: /Users/josystem/Work/harness/worktrees
```

**The two files also disagree about the jo-loans project's identity** — `pr2` in
the primary checkout, `pr2-reboot` in the runtime source — and after this slice
that disagreement becomes a *path*: `…/worktrees/pr2/jo-loans-issue-<ID>` versus
`…/worktrees/pr2-reboot/jo-loans-issue-<ID>`. The 27 live jo-loans leases are all
recorded under `project_key = 'pr2-reboot'`, so the primary checkout's `pr2`
block is the odd one out. Reconciling the two registries onto one alias set is
**not** this slice's work (it rewrites live `project_key` rows); it is named here
so whoever makes the edit knows the two sides are not interchangeable and does
not "fix" one by copying the other.

Effect after both edits, with no other action — verified against the live
`repo_path` values, with the disjointness validation run on each (the table uses
the runtime source's five aliases):

| project | new issue lane for `INFRA-999` |
| --- | --- |
| `agent-orchestration` | `…/worktrees/agent-orchestration/hermes-orchestrator-issue-INFRA-999` |
| `harness-runtime-environments` | `…/worktrees/harness-runtime-environments/hermes-orchestrator-issue-INFRA-999` |
| `harness-delivery-migration` | `…/worktrees/harness-delivery-migration/hermes-orchestrator-issue-INFRA-999` |
| `harness-lab` | `…/worktrees/harness-lab/hermes-disposable-lab-issue-INFRA-999` |
| `pr2-reboot` | `…/worktrees/pr2-reboot/jo-loans-issue-INFRA-999` |

The first three share one `repo_path` and therefore one derived directory name;
only the project folder tells them apart. That is the collision this slice
removes.

Pre-conditions the edit must satisfy (all already true for that value):
`<worktree_root>/<alias>` must be absolute after resolution, must not equal any
project's `repo_path`, must not be inside it, and must not contain it —
otherwise `load_settings` refuses at load with a named message
(`validate_worktree_root_disjoint_from_repo_path`, now applied to the derived
root rather than the bare configured one).

**Existing leases are unaffected by the edit.** `validate_issue_worktree_lease`
accepts a lease at either the configured-root path or the legacy
`repo_path.parent` path, so all 39 live leases keep validating, unmoved, at
`/Users/josystem/hermes-orchestrator-issue-*` and
`/Users/josystem/Work/jo-loans-issue-*`. Only lanes created *after* the edit land
in the new folders. Moving an existing lane is the separate, journaled
`worktree-relocate --project P --issue I`, which after the edit defaults to the
project's new folder.

**Clearing state, if the edit is wrong:** remove or correct the `worktree_root`
line. There is no durable state written by this slice — the root is read from
config at every derivation — so reverting the line reverts the behaviour
completely, and any lane already created under a wrong root is moved back with
`worktree-relocate --project P --issue I --worktree-root <old project folder>`
(the lane's final parent, per the override's semantics above).

---

## Ship as a production no-op, on purpose

Neither live registry sets `worktree_root` for any project today, so on merge
this slice moves nothing, changes no derived path and invalidates no lease.
Live state, read-only, 2026-09-22:

```
$ sqlite3 state.db "SELECT project_key, state, count(*) FROM worktree_leases
                    WHERE state != 'reclaimed' GROUP BY 1,2"
agent-orchestration|active|12
pr2-reboot|active|25
pr2-reboot|checkpointed|2
```

39 non-reclaimed leases, every one of them at a legacy `repo_path.parent` path,
none under `Work/harness/worktrees`. (An earlier draft of these notes and of the
commit body said 54; the count moved after a lease cleanup on the same day.)

The consequence is that the issue's acceptance — "`git worktree list` shows every
project-specific checkout under `Work/harness/worktrees/<project>`" — **cannot be
evidenced by this slice**. The tests prove the mechanism against a real
`load_settings`, a real git repository and the real `bind_issue_worktree`; the
outcome arrives only when the registry edit above is made. That is inherent to
slicing the configuration away from the config, not a defect.

A supported, journaled way to *make* the edit — a `worktree-root set --project P
<root>` that writes the line and leaves a receipt, instead of hand-editing two
gitignored files — was considered and deliberately deferred to **slice E**. E
already has to rewrite `lead_worktree` and move a directory in one journaled
operation; building a config-writing command here and again there is worse than
building it once, where it has to exist anyway. Until then the registry edit is
an operator step with its own evidence, and §"both of them" above is what makes
it safe to perform.

---

## Tests

New, in `tests/test_config.py`:

* `test_projects_sharing_one_repo_path_derive_distinct_issue_worktrees` — the
  collision proof. Two projects, one `repo_path`, the **same** `worktree_root`,
  same issue id; distinct derived paths, and the derived *name* is proven
  identical so relocation stays a parent-only change.
* `test_the_same_shared_root_is_still_one_folder_per_project` — a configured root
  puts the project's worktrees in its own folder under that root.
* `test_no_configured_root_keeps_the_legacy_path_so_nothing_leased_moves` — an
  unconfigured project derives exactly today's legacy path.
* `test_project_key_written_in_yaml_is_overwritten_by_the_registry_alias` — the
  derived key is not operator-authored and is not a new refusal.
* `test_a_traversing_alias_cannot_derive_a_root_inside_repo_path` — critique F3.
  The configured root is a clean sibling of `repo_path` and passes every check
  INFRA-385 wrote; an alias containing `..` walks the *derived* root back inside
  the primary checkout. Refused at load, by the existing validator now pointed
  at the derived path.
* `test_a_plain_alias_under_a_disjoint_root_still_loads` — its companion: the
  ordinary configuration (plain alias, root a sibling of `repo_path`) did not
  become a new load-time refusal.

New, in `tests/test_worktrees.py`:

* `test_two_projects_on_one_repo_path_materialize_distinct_lanes` — end to end
  through the real `load_settings`, a real git repository and the real
  `bind_issue_worktree`: both projects' lanes for one issue id are materialized
  at once, in their own project folders. Before this slice the second could not
  exist.

Updated: `tests/test_config.py::test_configured_worktree_root_is_resolved_and_used`
now asserts `<root>/<alias>`.

---

## Critique (`e98f3f15`) disposition

| # | Finding | Disposition |
| --- | --- | --- |
| **F1** | BLOCKER — the rollout instruction named one of the host's **two** live project registries, and the paste block did not apply to the other (3 aliases, `pr2` not `pr2-reboot`). | **Fixed, docs.** Both files read read-only and neither edited. §"both of them" now names each path explicitly with its real alias set and the checkout it serves, gives a separate paste block per file, states that both must be updated in one sitting, and shows the verbatim lease refusal (probe P9) that results if only one is. The `pr2`/`pr2-reboot` identity split is called out as a path-level disagreement and explicitly left to a later slice. |
| **F2** | IMPORTANT — `--worktree-root`'s help told the operator to pass the shared root, which after this slice wedges the lane. | **Option (a): kept literal, fixed the words.** The help string on `worktree-relocate --worktree-root` and the comment on its default branch (`cli.py`) now say the value is the lane's **final parent** — the project's own folder, `<worktree_root>/<alias>` — and that passing the shared `projects.yaml` value lands the lane one level too high. The notes' "Left literal on purpose" paragraph says the same, with the refusal and the one-command way back. No behaviour change. |
| **F3** | IMPORTANT — the "by construction" claim was unconditional but holds only for plain-segment aliases, and `validate_worktree_root_disjoint_from_repo_path` ran against `worktree_root` while production derives `<worktree_root>/<alias>`, so a traversing alias could land a lane **inside** `repo_path`. | **Option (a) + (b)'s wording.** `load_settings` now passes `validated.issue_worktree_root` to the **existing** check (moved after the resolve-and-store so the derived path is absolute and resolved) — no new check, no new message. The `issue_worktree_root` docstring and the notes' disjointness bullet are softened to "plain path segments", state that two traversing aliases can still share one lane, and say why an alias-shape validator is not added. Two new tests cover the inside-`repo_path` case and its no-new-refusal companion. One configuration is deliberately relaxed (a root *containing* `repo_path` with a distinct alias); recorded in the same bullet. |
| **F4** | MINOR — `if not self.project_key: return self.worktree_root` silently restores the collision. | **Kept, invariant restated.** Making `project_key` required would churn 71 test construction sites for a branch no loaded configuration reaches. The docstring and the notes now state the precondition plainly — **no LOADED configuration can reach this**: one setter, preserved by every `model_copy`, no round-trip in `src/` — instead of leaving it as an aside. |
| **F5** | MINOR — the slice is a production no-op, and the "54 live leases" figure is stale. | **Shipped as a no-op, figure corrected.** New §"Ship as a production no-op, on purpose": the live count is **39** non-reclaimed (agent-orchestration 12, pr2-reboot 27), the acceptance cannot be evidenced by this slice, and a journaled "set the root" command is explicitly deferred to slice E, which already has to write config and move a directory in one operation. The commit body and the affected test docstring carry 39. |
| **F6** | MINOR — `projects.example.yaml` is also the fallback registry, so its new root and new project appear in a real `load_settings`. | **One paragraph added** to §"What changed", naming `config.py:1097-1098`, `:896-897` and `known_projects_from_file`, and recording that live impact here is nil for two independent reasons. |

---

## Deferred to B / C / D / E

Unchanged from the diagnosis's decomposition; slice A is the prerequisite for all
of them because each derives its path from `issue_worktree_root`.

* **B — review lane checkout under the project folder.** `cli.py:7175-7183`,
  `runtime.py:2078-2085`, an `ensure_review_checkout` twin of
  `cells.ensure_harness_checkout`, `REVIEW_LANE` added to
  `cells._forbidden_lane_paths` (`cells.py:5598-5609`) and to
  `ProjectCellService.lane_project_paths` (`runtime.py:2756-2759`), and a
  protected slot in `worktrees.protected_worktree_paths`. The last two are
  **required companions**, not optional: today the Reviewer's checkout is
  protected only incidentally, because it equals `repo_path`. Still greenfield on
  this host (`project_cells` has no `review` row), so it is a path change today
  and a migration tomorrow.
  B is also where the naming should be settled: `issue_worktree_root` now returns
  the *project folder*, which will hold more than issue lanes. Slice A did not add
  an unused `project_worktree_root` alias for it; B should rename or alias it when
  it has a second consumer.
* **C — Builder scratch under an owned, reclaimable root.** A `scratch_root`
  sibling key, a supported `scratch-worktree` command that journals
  `worktree.cleanup_candidate` so the existing `cli.py:4206` sweep can see it, and
  wiring `aggregate_integration.py:211`'s already-present but unwired
  `scratch_root`. The four live scratch checkouts under `/private/tmp/.../scratchpad/`
  must be left alone.
* **D — name the holder when `git worktree add` fails.** `git.py:743-749` discards
  stderr, so a branch already checked out elsewhere surfaces as a bare
  `git worktree failed with exit code 128`, uncaught on the `target-issue` path.
  Independent of A–C.
* **E — live lead checkout.** Resolve/expand `lead_worktree` at load, the
  config-source marker, and a boundary-gated `lead-worktree-relocate` fenced on
  `project_cells` + `cmux_surface_bindings` (not `process_leases`, which is empty
  on this host, and never hooked into `lead_rotation.rotate()`, which has no
  process-free window). Config rewrite and directory move must be one journaled
  operation. This slice did not touch `lead_worktree` beyond documenting it in the
  example file.
* **Not this issue:** the `load_settings` named refusal and `roles validate`
  config-pair check are INFRA-481's revised acceptance (diagnosis §6).
