# INFRA-295: composed managed resume commands during lead rotation

## The defect

After INFRA-291 activated, lead rotation composed the prior exact-session
resume command with the managed environment prefix
(`env CMUX_CLAUDE_HOOKS_DISABLED=1 CMUX_CLAUDE_HOOK_CMUX_BIN=<path> ...`).
The result was 553 printable characters. `cmux.py` enforced a fixed
`^[ -~]{1,500}$` bound, so rotation refused a command the Harness had
built itself, and it did so only after the replacement session had been
allocated. Daemon retries then created and closed several replacement
bindings until an emergency runtime-only bound increase let the exact
command through. That edit was incident recovery and was superseded by
generation 236 activation; it is not reapplied here.

## The change

- **One derived bound.** `cmux.RESPAWN_COMMAND_MAX_LENGTH` is computed by
  `managed_resume_command_max_length()` from the known components of the
  longest command the Harness composes: the managed env prefix (bounded
  cmux binary path), `claude --session-id <uuid>`, the fixed
  skip-permissions literal, a bounded model, a bounded prompt or
  instructions path, a bounded channel config path, and the fixed channel
  entry. Every component is bounded by the validator that admits it:
  paths by the platform absolute-path bound `MAX_COMMAND_PATH_LENGTH`
  (`PATH_MAX`, 1024 on macOS; a full-path bound, so valid deep
  multi-segment paths stay admissible exactly as before), the model by
  `MODEL_VALUE_MAX_LENGTH`. A command built from admitted components
  fits by construction, and the printable-ASCII, no-newline grammar is
  unchanged. No duplicated magic constant remains.
- **One validator.** `cmux.validate_respawn_command` is shared by the port
  (`respawn_surface`, `set_surface_resume`, the two-pane create), the
  managed launch composer, and `lead_restart._validate_resume_command`
  (rotate-lead, restart-stalled-lead, and adoption paths). It keeps the
  printable-ASCII, no-newline injection boundary and fails closed on
  arbitrary caller input.
- **Validate after composition, before allocation.**
  `cmux_surfaces.compose_managed_resume_command` builds and validates the
  exact stored resume command. `_activate_lead_seat` runs it before the
  write-ahead intent, the workspace, and the binding exist.
  `CmuxLeadSeater.preflight_resume_command` composes the exact command the
  prospective replacement would store, against the package the
  replacement generation will actually be bound to
  (`SeatPackageBinder.preview_snapshot` and
  `LaunchPackageMaterializer.preview`, computed without any store, bind,
  or materialization write; the channel config path via
  `config_path_for`, never `generate`). `cells.rotate` runs that preflight
  after choosing the replacement session id and profile and before the
  replacement session starts, the handoff is acknowledged, or the transfer
  commits; a refusal cancels the reservation and raises `RotationBlocked`.
- **No retry storm.** A refused preflight closes the rotation attempt, so
  the daemon's pending-rotation continuation does not re-run it.
- **Idempotent retry.** A valid composed command reaches the idempotent
  seat path unchanged: a rerun reuses the existing binding and creates
  exactly one active replacement.

## Regressions

The exact 553-character command is accepted by the validator, the port,
`_validate_resume_command`, and the composer; over-bound, newline, and
control-character commands are rejected; a rejected preflight leaves no
replacement session, binding, launch, profile transfer, handoff
acknowledgement, or daemon retry; incumbent and replacement packages that
differ compose against the replacement's package; an invalid or oversized
replacement package refuses before any write; the preflight performs no
package or channel materialization.
