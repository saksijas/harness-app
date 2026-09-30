# INFRA-184 (reopened): replacement leads plan and execute in their first turn

## Regression

A real managed replacement received the generated handoff followed by the
instruction `Acknowledge this handoff and restate the exact next action.`
Its entire first turn was an acknowledgement. It performed no read, plan, or
implementation action, so the rotation paid a whole turn of latency for
nothing the durable handoff did not already carry.

## Behavior

- `handoffs.REPLACEMENT_FIRST_TURN_INSTRUCTION` is the one instruction the
  rotation appends to the rendered handoff. It tells the replacement to read
  the current work-context through the stable launcher, plan internally (no
  planning document), and begin the first safe executable slice of the next
  action as durable work in the same turn, honoring the active worktree
  lease, package, and foreground ownership recorded in durable state.
- `handoffs.REPLACEMENT_ACKNOWLEDGEMENT_SCHEMA` requires `acknowledged`,
  `restated_next_action`, and `first_action_started`. An acknowledge-only
  reply cannot satisfy it. The first action is still only a self-report.
- The rotation acknowledges only when it has also OBSERVED an executable
  action on the replacement's own stream (a top-level `lead.action` or a
  packet-bound `subagent.started` event from `ClaudeEventParser`). What
  counts is positive and closed:
  - a write/edit tool (`Edit`, `Write`, `MultiEdit`, `NotebookEdit`) naming a
    path;
  - an `Agent` launch carrying a `packet:<id>` marker;
  - a `Bash` command `classify_bash_mutation` positively recognizes as an
    owned Hermes transition that begins work (`HERMES_MUTATING_TRANSITIONS`:
    `target-issue`, `child-start`, `start-lane`, `candidate-ready`,
    `candidate`) or a git checkpoint (`git commit`, `git push`).
  Generic Bash never counts: the routine work-context read (`git status`,
  `sed`, `rg`, `work-context`) is done through Bash and must not satisfy the
  gate before an owned slice starts. Administrative acknowledgements
  (`intake-ack`, `target-issue-ack`), `hermes-command` (its JSON intent is
  not parsed and may be a status read), queue bookkeeping, and transitions
  that end work (`submit-handoff`, `child-stop`, `candidate-withdraw`) never
  count either, so the original acknowledgement-only waste cannot pass
  through a different acknowledgement command. Read-only tools, a child's
  tool use, an unrecognized or unparseable command, and every malformed
  record fail closed as no action.
- A non-blank self-report with no observed action refuses the rotation with
  `RotationBlocked` (zero transfer), the submitted handoff stays reusable,
  and the incumbent cell is unchanged. `HandoffService.acknowledge` refuses
  the same shape durably.
- Migration 0082 adds `first_action_started` (the self-report) and
  `first_action_observed` (the bounded provenance) to `handoffs`; both are
  written in the same transition as the restated next action and the
  selected replacement identities. The provenance is only the CLI-minted
  tool-use id, the tool, and a sanitized path, `packet:<id>`, or known
  transition name. A command, prompt, or description is never persisted.
- Recovery of an acknowledged-but-untransferred rotation completes from the
  persisted identities with zero further runner turns, so an already
  committed first action is never re-run and its proof is unchanged.

## Provisional execution authority

The first turn begins execution BEFORE the transfer that makes the
replacement the durable foreground owner. Prompt wording is never
authorization, so that turn runs under a durable permit
(`hermes_orchestrator.handoff_permits`, table `handoff_execution_permits`):

- `HandoffExecutionPermits.issue` runs atomically before the replacement is
  launched. It proves the incumbent still owns a live cell, the handoff is
  still `submitted`, the cell's active worker binding (when one exists)
  names the incumbent, and the rotation's worktree lease is attachable at
  the recorded path and branch. The permit binds the handoff id, incumbent
  and replacement session/profile, the binding id and generation, the bound
  package hash, the lease id/path/branch, and the lease HEAD. At most one
  permit is active per cell; a stale one from a capped or crashed attempt is
  revoked as superseded.
- The incumbent remains current but frozen at its safe boundary.
  `work_context` answers the replacement's session only through a live
  (active, unexpired) permit, reports the incumbent's cell provisionally
  with `provisional_authority`, and selects rows by the incumbent session.
  The `work-context` CLI looks the permit up by the RAW supplied session,
  because `_canonical_session` resolves an unbound session at the
  incumbent's cwd/surface to the incumbent; the resolved seat is only proof
  of which incumbent is bound there.
- Every provisional gate re-proves the permit's bindings
  (`prove_permit_in`): the cell still owned by the incumbent, the worker
  binding id and generation (or still none), the package hash (or still
  none), the open work claim and its live assignment, the lease's project,
  issue, `fable` writer, path, and branch, and the exact git HEAD
  (pre-action, or as rebound by a completed checkpoint).
  `live_permit_for_replacement` is never
  state-plus-TTL alone; any drift resolves to nothing.
- The managed launch installs `first-turn-gate` as a PreToolUse hook and
  `first-turn-gate --post` as a PostToolUse hook, both on
  Edit/Write/MultiEdit/NotebookEdit/Bash/Agent. The PreToolUse hook only
  AUTHORIZES: it looks the permit up by the raw hook session id and rules
  before the tool runs on exact cwd equal to the leased worktree, a write
  path strictly inside it, a packet-bound child launch whose packet is
  admissible on the permit's cell, or a Bash command on the strict
  provisional allowlist. Bash is otherwise blocked: every chained segment
  must be the stable `work-context --session <own raw session>` read, a
  supported owned Hermes transition, or, under a bound lease only,
  `git add`/`git commit`/`git push` or `cd` into the lease. `rm /etc/x;
  git commit` is refused as a whole. A session with no permit row passes
  untouched; a revoked, expired, consumed-but-not-owner, or drifted permit
  refuses with zero writes.
- Only the PostToolUse hook, which runs after the tool completed, records
  the first completed counted action. HEAD may be rebound only by an
  admitted, completed `git commit`; any other command that moved HEAD is
  refused and the record rolls back. HEAD reproof stays exact throughout:
  an authorized attempt never relaxes it, and a later hook or tool
  rejection leaves zero recorded action.
- The rotation acknowledges only against that durable completed record:
  a tool_use seen on the replacement's stream is an attempt, so the
  permit's `first_action_at`/`first_action_tool`/`first_action_ref` must
  exist and name the same tool the stream showed, and the persisted
  `first_action_observed` is derived from that record. A rejected
  tool_use followed by a structured acknowledgement cannot transfer.
- The Bash allowlist refuses every shell metacharacter (expansion,
  substitution, redirection, pipes, globs, backgrounding, escapes, and
  comments), quoted or not, and holds git to an exact checkpoint
  vocabulary: no global options such as `-c`, `-C`, or `--git-dir`, no
  force, amend, or hook-bypassing flags, `commit` with an explicit `-m`,
  `push` with exactly a remote and a branch.
- A permit with no leased worktree grants no file authority: file tools
  are refused, and only a positively classified Hermes transition or a
  packet-bound child launch may run. Null binding or package means "must
  remain null", never "unrestricted".
- Issuance is exactly idempotent: a prior active permit is returned only
  when the freshly proven binding, package, claim, assignment, lease, and
  head all equal what it recorded; otherwise it is superseded.
- An observed write on the stream must also resolve inside the permit's
  leased worktree (`action_refusal`); an action outside it never counts.
- On an observed action plus structured acknowledgement, the permit is
  consumed FIRST in the transfer transaction (`consume_in` re-proves the
  cell owner, binding generation, package, and lease on that connection),
  so the permit and the ownership swap commit together or not at all. An
  acknowledgement that arrives after the permit expired or was revoked is
  refused.
- On a provider cap, a launch failure, an acknowledge-only turn, or an
  unbacked self-report the permit is revoked with the reason, and the
  incumbent and submitted handoff stay reusable.
- Recovery resolves the acknowledgement's permit across all states by
  exact handoff, cell, incumbent, replacement session, and profile. Only an
  `active` exact permit is consumed (expiry is not re-checked: timeliness
  was proven at acknowledgement) and never re-runs the action. A revoked
  permit (for example after the stream failed to close once the
  acknowledgement was durable), a permit issued for another identity, or a
  missing permit on a current-era acknowledgement refuses recovery. The
  permit-free compatibility path is reserved for demonstrably
  pre-migration acknowledgements: no permit was ever issued for the
  handoff and the row carries no first-action fields.
- Bash argv is closed over proven targets and the real parser's
  vocabulary: the executable must be the bare command or the stable
  launcher under the gate's state dir; every launcher option must be an
  exact spelling from `LAUNCHER_OPTION_VOCABULARY` (pinned to
  `cli._parser()` by a test) for its position, so argparse abbreviations
  such as `--state-d`, `--repo-r`, and `--sess` are refused; no option may
  repeat except `--verified`; `--repo-root` and `--state-dir` may only
  name the lease's registered repository and that state dir; `--session`
  must appear exactly once for the replacement's own raw session; git may
  only be the bare `git` command; and the lead's own transitions are
  `target-issue`, `candidate-ready`, and `candidate`, always with `--json`.
- Composition is `&&` only, and a counted checkpoint or transition must be
  the last segment, so the command's own status is that action's status.
  At PostToolUse the counted action carries its own success proof: a
  commit must have produced a new HEAD whose first parent is the bound
  head, a push must have made the remote tip equal the local HEAD, a
  transition must have printed its `--json` result, and a tool response
  reporting a non-zero exit, an error, or an interruption never counts.
- The acknowledgement selects the observed stream action by the durable
  completed record's tool, so a denied first attempt never blocks a later
  completed action under the same permit; with no completed record, or a
  record for a tool the stream never showed in-lease, transfer is refused.
  The parser keeps every counted tool use of one assistant record
  (`ClaudeEvent.actions`), so a denied attempt and a completed action in
  the same record are both seen.
- A push is admitted only to the lease's own remote and branch, and its
  completion is proven against exactly that admitted target: the remote
  tip must equal the local HEAD. A push to any other remote or branch is
  refused before execution, and a failed push fed to PostToolUse with the
  real response shape (no numeric exit status, a fatal line on stderr)
  records nothing.
- The first turn runs at the tier's configured default effort. The compact
  `low` override belonged to the former read-and-restate turn.

## Unchanged

Exact-session, stale-handoff, and identity validation are untouched. The
handoff document itself stays compact: every mechanical field is still
derived from durable state and the outgoing seat still supplies only
decisions, caveats, risks, and the next action.
