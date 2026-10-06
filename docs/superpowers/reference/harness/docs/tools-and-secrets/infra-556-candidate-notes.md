# INFRA-562 (INFRA-556 follow-up) candidate notes: Token S4, Notion MCP only on the Coordinator

Base: `main` at `d77a133a` (the first candidate, `worker_mcp_exclusions`,
already merged as PR #533 -- this candidate supersedes it, on a fresh
branch, `feature/infra-556-strict`, from `origin/main`).

## The first attempt was a no-op -- live evidence

The first candidate (`48838495`, merged as `d77a133a`) added
`PolicyConfig.worker_mcp_exclusions` and filtered
`ChannelLauncher.generate`'s merge of `config/mcp.yaml`'s
`standard_mcp_servers` into each generated
`channels/<session>.mcp.json`. That reasoning was wrong about where
Notion access actually comes from in the live deployment. Read-only
evidence checked directly against the live install:

- The live `config/mcp.yaml` does not contain `notion` at all.
- The newest live `channels/*.mcp.json` lists only
  `["harness-control"]`.
- The profile's `~/.claude-max-c/.claude.json` has user-level
  `mcpServers` `["notion"]`.

So Notion reaches every Claude Code seat and child -- Coordinator and
worker alike -- from the profile's USER-SCOPE Claude Code config, never
from anything `ChannelLauncher` generates. Filtering
`standard_mcp_servers` filters a list that was already empty of
`notion` in production; it never touched the actual source. This
candidate reverts that mechanism entirely (`worker_mcp_exclusions` and
its filter in `channel_hub.py` are removed, byte-identical to before
INFRA-556 first shipped) and replaces it with the mechanism below.

## The real mechanism: `--strict-mcp-config` on the worker seat launch

The harness-owned lever is not what gets merged into the generated MCP
config -- it is how the worker seat's Claude Code process is launched.
`cmux_surfaces.classic_channel_command` is the ONE function that
composes a worker seat's `--mcp-config <path>
--dangerously-load-development-channels <entry>` segment; it is called
from exactly three production sites: `CmuxSurfaceReconciler` (restart
recovery) and `CmuxLeadSeater` (rotation preflight and fresh-seat
launch). Per `claude --help`, passing `--strict-mcp-config` restricts
the launched session to *only* the MCP servers named in the passed
`--mcp-config` file, ignoring all other MCP configuration --
user-scope, project-scope, and local-scope alike. That is the lever
that actually reaches the profile's `~/.claude-max-c/.claude.json`
`mcpServers` entry, because it is scoped to the whole MCP-server
resolution step, not to a list this harness happens to compose.

Implementer children inherit the parent lead process's already-resolved
MCP set (they are Task-tool subagents running inside the already-
launched session, not a separate `claude` invocation with its own
`--mcp-config`), so restricting the parent's launch restricts every
child too.

### What strict mode drops, and what it does not

- **Drops**: any MCP server declared in the profile's user-scope,
  project-scope, or local-scope Claude Code configuration -- this is
  where `notion` lives today (see evidence above).
- **Does not drop `harness-control`**: `channel_names.py`'s
  `CHANNEL_SERVER_NAME = "harness-control"` is written directly INTO
  the harness-generated `--mcp-config` file itself
  (`ChannelLauncher.generate`), so it is a server *named in* the passed
  `--mcp-config` file -- exactly what `--strict-mcp-config` keeps.
  Confirmed by reading `channel_hub.py`'s `generate()` and
  `channel_names.py`'s own docstring ("the MCP server key Harness
  generates into `--mcp-config`").
- **Does not touch plugins**: `--plugin-dir`/`--plugin-url` (and
  `enabledPlugins`) are a wholly separate CLI mechanism from MCP
  servers, per `claude --help`'s own text -- `--strict-mcp-config`'s
  scope is explicitly MCP-server configuration only. The
  fakechat-plugin channel entry
  (`FAKECHAT_CHANNEL_ENTRY = "plugin:fakechat@claude-plugins-official"`)
  is unaffected either way, and is moot regardless:
  `classic_fakechat_command`'s own docstring says it is "Retired from
  production... no seat composition calls this builder any more."
- **Coordinator is unaffected**: `orchestrator_workspace
  .claude_coordinator_pane_command` takes no `settings`/policy
  parameter at all and composes a plain `claude --name ... --model ...
  --append-system-prompt-file ... <kickoff>` with **no `--mcp-config`
  flag at all** -- so it never reaches `classic_channel_command`, the
  only place `worker_strict_mcp_config` is threaded, and it is
  structurally impossible for this flag to touch the Coordinator's
  launch. Proven by a dedicated test (see below), and by the existing
  exact-composition test remaining unmodified and passing.

## The flag

`PolicyConfig.worker_strict_mcp_config: bool = False`
(`src/hermes_orchestrator/config.py`), loaded from the live, tracked
`config/policies.yaml`. Default off: every existing deployment's launch
command is unchanged, byte for byte, until an operator opts in.
`PolicyConfig` is `extra="forbid"`, so the key does not exist for the
ACTIVE runtime until this ships.

Threaded through:

- `cmux_surfaces.classic_channel_command` gained a `strict: bool =
  False` parameter; when true it inserts `--strict-mcp-config` right
  after `--mcp-config <path>` and before
  `--dangerously-load-development-channels`.
- `CmuxSurfaceReconciler.__init__` and `CmuxLeadSeater.__init__` each
  gained `worker_strict_mcp_config: bool = False`, stored and passed as
  `strict=...` at every `classic_channel_command(...)` call site (one
  in the reconciler, two in the seater).
- All production construction sites now thread
  `settings.policy.worker_strict_mcp_config` in: `cli.py`'s
  `CmuxLeadSeater(...)` construction, and `runtime.py`'s
  `CmuxLeadSeater(...)` and `CmuxSurfaceReconciler(...)` constructions.

### Grammar and length-bound updates

Two validation surfaces had to be kept in sync with the new optional
token:

- `cmux_surfaces._CLASSIC_COMMAND`: the fail-closed whitelist regex
  that validates any classic command before a seat is admitted now
  accepts an optional `( --strict-mcp-config)?` group between
  `--mcp-config <path>` and `--dangerously-load-development-channels`.
- `cmux.managed_resume_command_max_length()` (which derives
  `RESPAWN_COMMAND_MAX_LENGTH`, used by `_RESPAWN_COMMAND`'s length
  bound) now counts `len(" --strict-mcp-config")` unconditionally, so a
  strict-mode command is never refused for exceeding a bound that
  never accounted for its longest token.

Token-name-based (not positional) argv parsing in `channel_restore.py`
(`_canonical_channel_argv`, `loaded_control_server_name`,
`resume_command_loads_exactly`, `_point_config`) needed no change: all
of it searches for flags by name (e.g. `tokens[index] ==
"--mcp-config"`), so it tolerates an inserted `--strict-mcp-config`
token anywhere in argv already. Verified directly.

## Operational cost: a one-time re-trust per worker seat

`channel_trust.py`'s `_argv_matches_template` (the trust-anchor
rotation/replacement gate) requires an EXACT token-count match between
a captured trust anchor and the seat's next launch argv, with only a
few explicitly bounded substitution slots. This means: the first time
`worker_strict_mcp_config` is turned on, every already-trusted worker
seat's NEXT rotation or restart-recovery argv will carry one more token
than its captured trust anchor, and will hit `TrustRefused` ("this is a
new trust decision, not a rotation carry-forward") rather than a silent
failure. This is a deliberate design property of the trust gate (it
exists precisely to make an unexpected argv-shape change loud, not
silent), and it is a ONE-TIME cost per already-launched worker seat --
the seat re-confirms trust once, then its new anchor matches on every
subsequent rotation.

There is a structural precedent in the same file for tolerating a known
migration this way (`template_without_wrapper_settings`/the
`"wrapper_settings_retired"` match state, for a different token). This
candidate deliberately does NOT build an equivalent fallback-matching
mechanism for `--strict-mcp-config` into the trust gate: it was not
asked for, and `channel_trust.py` is security-sensitive enough that
adding compatibility logic there belongs in its own reviewed change,
not folded into this one. Operators enabling this flag should expect
(and plan for) each currently-trusted worker seat needing one fresh
trust confirmation on its first rotation/restart after the flag flips
on.

## Enabling it

After this runtime activates, edit the live `config/policies.yaml`:

```yaml
worker_strict_mcp_config: true
```

Restart the daemon (or wait for the next `load_settings` reload). A
fresh seat launch, a rotation, or a restart-recovery relaunch is the
first to carry `--strict-mcp-config`; existing running sessions are
untouched until their next relaunch. See the re-trust cost above before
enabling on a deployment with already-trusted worker seats.

## Rollback

Set `worker_strict_mcp_config: false` (or remove the line) in
`config/policies.yaml` and restart/rotate. The next composed command
drops `--strict-mcp-config`, byte-identical to before this candidate.

## Validation

The issue's validation is "no worker tool errors for a missing Notion
tool over 3 days," but the actual test of THIS candidate's mechanism is
narrower and more direct: after enabling, a freshly launched or rotated
worker seat's `claude` argv should contain `--strict-mcp-config`, and
that seat's tool list should no longer include any `mcp__notion__*`
tool. Grep worker transcripts (the Builder/Reviewer session logs under
the state directory) for `notion`:

```sh
grep -rl "mcp__notion__\|server.*notion.*not found\|notion.*disconnected" \
  <state-dir>/transcripts/ 2>/dev/null
```

Not run here -- no live worker transcripts exist in this candidate's
test environment.

## Tests

- `tests/test_config.py`: `test_worker_strict_mcp_config_defaults_false`,
  `test_worker_strict_mcp_config_is_configurable` (a config-parse test
  through `load_settings`), `test_worker_strict_mcp_config_rejects_non_bool_values`.
- `tests/test_cmux_surfaces.py`:
  `test_classic_channel_command_strict_default_off_is_unchanged`,
  `test_classic_channel_command_strict_on_adds_the_flag_after_mcp_config`
  (asserts the exact composed substring and that `_CLASSIC_COMMAND`
  still matches), `test_classic_channel_command_strict_on_still_admits_the_bound_length`
  (a long config path stays within `RESPAWN_COMMAND_MAX_LENGTH` with the
  flag on), and `test_reconciler_restart_recovery_honors_worker_strict_mcp_config`
  (an end-to-end restart-recovery composition with the flag on; the
  flag-off shape is already covered by the pre-existing
  `test_reconciler_restart_recovery_shares_the_same_managed_env`).
- `tests/test_orchestrator_workspace.py`:
  `test_claude_coordinator_pane_command_never_carries_an_mcp_flag` --
  proves the Coordinator's composed command carries neither
  `--mcp-config` nor `--strict-mcp-config`.
- `tests/test_cmux.py`:
  `test_respawn_bound_is_derived_from_the_composed_command_components`
  updated with the new token's length term.

`tests/test_standard_mcp.py` and `src/hermes_orchestrator/channel_hub.py`
are reverted to their pre-INFRA-556 state (byte-identical to
`d77a133a~1`) -- the `worker_mcp_exclusions`/`standard_mcp_servers`
filtering mechanism they tested no longer exists.

Full affected-suite run on this candidate:
`tests/test_config.py tests/test_cmux_surfaces.py
tests/test_orchestrator_workspace.py tests/test_cmux.py
tests/test_standard_mcp.py` -- 855 passed.
`tests/test_channel_hub.py tests/test_channel_restore.py
tests/test_channel_trust.py tests/test_harness_control_naming.py
tests/test_review_lane_managed_launch.py` -- 625 passed, 1 pre-existing
unrelated `pytest.mark.asyncio`-on-a-sync-test warning in
`test_channel_hub.py` (not touched by this candidate).

## Caveats

- `config/mcp.example.yaml` and `config/roles.example.yaml` are left
  unchanged -- this candidate's flag lives entirely in
  `policies.yaml`/`config.py` and the seat-launch composition, not in
  the per-server `mcp.yaml` grammar.
- This candidate does not touch `~/.claude*`, the Keychain, or any
  profile directory. The live evidence above (the three bullet points)
  was read-only inspection, provided by the issuing coordinator, not
  gathered by editing or writing to any profile directory from this
  candidate.
- `channel_trust.py` is unmodified. The re-trust cost described above
  is a consequence of its existing exact-token-count design, not a new
  behavior this candidate introduces there.
