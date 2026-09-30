# INFRA-554 candidate notes: no idle child across long waits (Token S2)

Base: `main` at `e142e441`.

## What changed

A new, opt-in, per-project flag composes one behavioral guidance line
into the Builder/lead's launch text: never keep a child open across a
wait longer than about 5 minutes; run a long job (a full test suite, a
~50-minute rehearsal, a CI wait) in the background (Monitor or a
background shell) instead, and brief a fresh short child on the result.

1. `src/hermes_orchestrator/config.py` — `ProjectConfig` gains
   `long_wait_child_guidance: bool = False`, placed next to the
   INFRA-540 `auto_admit_low_water` opt-in field it mirrors. Default
   `False` for every existing project, byte-for-byte.
2. `src/hermes_orchestrator/seat_packages.py` — a new composition step,
   `SeatPackageBinder._compose_long_wait_guidance`, mirroring the
   INFRA-541 checklist pointer's `_compose_checklist_pointer` shape one
   role narrower: it only touches the `implementer` role's resolved
   instructions (the Builder/lead), never `merger` (the Reviewer) — the
   Reviewer does not run long background jobs and brief a child on the
   result the way the lead does. Idempotent (a marker string,
   `LONG_WAIT_GUIDANCE_MARKER`, guards against double-composition) and a
   no-op whenever the project has not set the flag, so the package
   content hash for every project that leaves it unset is unchanged.
   Wired into `_resolve_snapshot` right after the existing checklist
   pointer composition.
3. Tests (`tests/test_seat_packages.py`, `tests/test_config.py`):
   - flag off (absent, and explicit `false`) → the Builder/lead's launch
     text carries no guidance line and its package content hash matches
     the pre-INFRA-554 expected hash;
   - flag on → the line is present in the Builder/lead's (`implementer`)
     resolved instructions and absent from the Reviewer's (`merger`);
   - a config parse test that the flag defaults `False` and parses
     `True` when a project sets it.

## Flag name and how to turn it on

`ProjectConfig.long_wait_child_guidance`, set per project in
`config/projects.yaml`:

```yaml
projects:
  agent-orchestration:
    ...
    long_wait_child_guidance: true
```

Per the config-keys-forbid-extra rule (`ProjectConfig.model_config =
ConfigDict(extra="forbid")`), the ACTIVE runtime refuses an unknown
`projects.yaml` key. **Do not set this key in the live
`config/projects.yaml` until the runtime carrying this change has
activated** (`schema_version`/runtime checkout ahead of or equal to the
live one) — setting it earlier will fail every settings load for every
project, not just the one being configured. Set it on the one project
being piloted first; there is no global default-on switch.

## Rollback

Remove the `long_wait_child_guidance: true` line from
`config/projects.yaml` for the piloted project (or set it back to
`false`) — the next seat provision/rotation resolves the Builder/lead's
launch text with no guidance line, byte-for-byte the pre-INFRA-554
package. No code rollback is required: the flag defaults `False`, so
reverting the *code* change is only necessary if the field itself must
be removed from the schema (e.g. to free the key name).

## Validation

Not part of this candidate. INFRA-555's census measures the
rewrite-after-gap cache-write share before and after this guidance is
turned on for a piloted project.

## Test evidence

```
RUN="tests/test_seat_packages.py tests/test_config.py"
uv run pytest $RUN -q -p no:cacheprovider
```

197 passed. `ruff check` clean on all four touched files
(`src/hermes_orchestrator/config.py`, `src/hermes_orchestrator/
seat_packages.py`, `tests/test_seat_packages.py`,
`tests/test_config.py`).

## Caveats

- No implementer/children role-package composition change was made:
  the issue's step 2 says "consider the implementer/children prompt if
  children receive a role package, but keep it to one place if one
  suffices" — a managed child does not itself receive a bound role
  package the way a seat does (it is briefed by its lead, per
  `deliver_brief_contract`), so the single Builder/lead composition
  point is where this guidance can actually reach the seat that decides
  whether to keep a child open across a wait. If a future slice finds
  children need their own copy of this line, `LONG_WAIT_GUIDANCE_TEXT`/
  `_MARKER` in `seat_packages.py` are already factored out to reuse.
- `config/projects.example.yaml` was left untouched (it documents
  `self_host` but not every opt-in field, e.g. `auto_admit_low_water`
  is also undocumented there) to keep this diff minimal; happy to add
  an example line if preferred.
