# INFRA-394 stage 1 candidate notes: the control channel presents as `harness-control`

Scope: stage 1 of INFRA-394 (prose and presentation) plus the first item
of stage 3 that the operator put first: the control channel's **display
name**. Workers were seeing "messages from server:hermes-control", and the
Claude Code development-channel dialog listed `server:hermes-control`.
Compatibility is preserved and behaviour does not change: every
pre-rename spelling still resolves to the same operation and the same
durable identity.

Out of scope, and untouched: the `harness` launcher and the
`harness-command` alias (the rest of stage 3), the `HERMES_*_READY`
packet kinds and other durable protocol constants (stage 4), the package,
state directory, launchd labels and repository paths, including the
sidecar's source directory `channels/hermes-control` (stage 5), and the
`hermes` runtime adapter, which keeps its name permanently.

## What was renamed

**Control channel (behavioural surface, compatibility preserved)**

| surface | before | now written | still accepted |
|---|---|---|---|
| MCP server key in the generated `--mcp-config` (`ChannelLauncher.generate`) | `hermes-control` | `harness-control` | `hermes-control` (validators, prior-seat discovery, pinned-entry audit) |
| development-channel entry on the launch line and in the dialog | `server:hermes-control` | `server:harness-control` | `server:hermes-control` (trust capture, gate, argv template, dialog scrape, composed-command grammar) |
| sidecar identity environment | `HERMES_CONTROL_*` | `HARNESS_CONTROL_*` **and** `HERMES_CONTROL_*`, with identical values | Python readers read new-first, old as fallback; the unchanged sidecar reads `HERMES_CONTROL_*` |
| sidecar manifest `name`, `serverInfo.name`, the single MCP tool `hermes_acknowledge_intake`, the stderr log prefix | unchanged | **deferred** (critique F5): `channels/hermes-control/` is byte-identical to `origin/main` | n/a |

**Prose and presentation (no consumers)**

- Role prompts: `prompts/claude-harness.md`, `claude-lead.md`,
  `codex-merger.md`, `hermes-orchestrator.md` (system-name prose only).
- Operator-facing messages and titles in `src/`: the dashboard headers
  (`HERMES ORCHESTRATOR …` and `HERMES hh:mm:ssZ` become `HARNESS …`), the
  pane intake line (`— Hermes intake offer` becomes `— Harness intake
  offer`), the cmux notification title (`Hermes intake pending` becomes
  `Harness intake pending`), the rotation and handoff confirmations, CLI
  help strings, the Codex client title, the Reviewer goal text, and module
  docstrings and comments across the channel, trust, restore, profile and
  hook modules. None of these strings is parsed by production code; this
  was checked for each one (`grep` for `intake offer`, `intake pending`
  and the dashboard headers in `src/`).
- Docs: `README.md`, `docs/README.md`, and the operator runbooks under
  `docs/operations/`. `channel-trust.md` now documents the new names,
  states that the old spellings are accepted, and that the sidecar's own
  names are deferred.

## The one canonicalisation

`src/hermes_orchestrator/channel_names.py` is new, dependency-free and
stdlib only. It is the **only** place both spellings are reconciled.
`channel_trust` (which never imports cmux) and `cmux` (which never imports
the trust gate) now import one definition. Previously each mirrored the
literal by value.

Rule:

> `canonical_channel_entry(x)` returns `server:harness-control` when `x`
> is exactly `server:harness-control` or exactly `server:hermes-control`,
> and returns `None` for anything else. `canonical_server_name` applies
> the same rule to the server key. `None` is the fail-closed answer: every caller refuses on it
> exactly as it refused an unequal literal before.
> `same_channel_entry(a, b)` is `a == b` or (both canonicalise to the
> same non-`None` value). Two different unknown entries are never made
> equal.

Capture and the gate use the same functions:

- **capture / rebind / recapture / adopt** (`ChannelTrustAnchors`) accept
  a `channel_entry` that canonicalises, and store it verbatim. Nothing is
  rewritten in place: an anchor captured before this change keeps its
  `server:hermes-control` row. Predecessor comparisons use
  `same_channel_entry`.
- **gate** (`ChannelTrustGate.evaluate`):
  - `channel_entry_single`: exactly one accepted entry token in the whole
    argv, and it follows the dev-channel flag. A launch carrying both
    spellings refuses.
  - `argv_template_match`: a fifth bounded substitution slot, where a
    template entry may be answered by the other spelling of the same
    entry.
  - prompt evidence: `compatible_prompt_matcher(stored)` derives the
    matcher from the stored pattern, identical except that the
    channel-entry marker alternates over the two spellings.
    `_fixed_prompt_segments` canonicalises that marker before its exact
    sequence comparison, so a pattern stored before this change is still
    "the approved fixed matcher". The same matcher is used at the
    final-boundary re-read.
- **dialog-entry check** (`displayed_channel_entries_valid`: exactly one
  displayed `server:<name>` in the dialog region, and it canonicalises).
  Correction (critique F6): this is NOT part of `ChannelTrustGate.evaluate`.
  It runs only in `capture_after_confirmation` and the CLI capture, so the
  auto-confirm path accepts a dialog that displays both spellings. The
  same was true before this candidate for any second displayed entry; it
  is pre-existing and a separate issue, not changed here.
- **workspace authority** (`seat_workspaces._equivalent_active_anchor`):
  the rebind chain compares `channel_entry` through `same_channel_entry`
  and every other identity field byte-exactly. Without this, a
  `restore-channel` that rebinds a pre-rename anchor (the rebind records
  the current `server:harness-control`) silently dropped the seat's
  workspace authority. `test_channel_restore`'s old-runtime-anchor cases
  failed on exactly this until it was fixed.
- **composed launch lines**: `cmux_surfaces._CLASSIC_COMMAND` and
  `channel_restore.resume_command_loads_exactly` accept either entry
  through `channel_entry_pattern()` / `is_channel_entry`, so a resume
  command composed before this change still validates.
- **generated config**: `channel_restore.config_matches` and
  `builder_seats` read the one control server under either key
  (`sole_control_server`) and the identity under either prefix
  (`control_env_matches` / `read_control_env`). The match is as strict as
  the dict equality it replaced: no unknown keys, every suffix present,
  and where both prefixes are present they must agree.
- **dedup identity** is unchanged. The at-most-once confirm claim key is
  `channel.confirm:<anchor>:<workspace>:<surface>:<session>`, which never
  contains the spelling. A replay presenting the other spelling is the
  same claim and is refused `confirm_already_claimed`, so the gate never
  presses Enter a second time.

### Deliberately NOT canonicalised: `manifest_name` and `prompt_pattern` in identity comparisons

The brief asked that `manifest_name` keep matching for pre-rename
anchors. It does, but it is content-bound. `package.json` sits inside the
digested package root (`entry_path.parents[2]`), so a renamed manifest is
always a different `dist_tree_sha256`. The gate checks that digest
**before** the manifest, and every rebind, adopt and restore comparison
checks it alongside the manifest. A manifest-name difference can therefore
never reach a comparison with the content otherwise equal, so a spelling
rule for it would guard a case that cannot occur (review contract §5(c)).
`test_the_manifest_name_is_content_bound_so_it_needs_no_canonicalisation`
proves the digest moves. Likewise the only `channel_trust_anchor.rebound`
emitter copies `predecessor.prompt_pattern` verbatim, so the rebind chain
compares it exactly. An earlier draft of this candidate had both helpers.
They were removed.

## What deliberately kept the old name, and why

| kept | why |
|---|---|
| `channels/hermes-control/` source directory, `activation.py` / `runtime.py` path literals | Stage 5 path. Launchd jobs, activated runtimes and the sidecar build step reference it. |
| `HERMES_CORRECTION_READY` / `HERMES_WORK_READY` / `HERMES_ASSIGNMENT_READY` / `HERMES_CONTROL_READY` | Stage 4 durable kinds in CHECK constraints. |
| `native_intent._channel_signal`: `<channel source="hermes-control" …>` | Wire-envelope attribute in the Hermes Agent pane protocol, so a durable protocol constant (stage 4). Renaming it would break in-flight envelopes. |
| `codex_merger._CONTRACT_HEADER_PREFIX = "Hermes Sol Merger contract"` | Matched literally by `claude_merger_delivery` as the contract's identity. Role and model names leave the protocol in INFRA-400. |
| `hermes-orchestrator …` in every printed command | The only launcher name that resolves on seats until stage 5; bare `harness` is the daemon-restarting bring-up script (critique F1). `command_names.CLI_LAUNCHER` is the one constant stage 5 flips. |
| "Hermes Agent", "Nous Hermes", `hermes chat`, "the Hermes pane / Hermes session" | The third-party runtime and its pane or session, which keep their names. |
| `prompts/claude-coordinator.md:7` "the Hermes coordinator (`hermes chat …`)" | Names the coordinator variant that runs on the Hermes Agent runtime, in contrast to the claude-code one. |
| README "direct Hermes wake delivery", "without restarting Hermes"; `config/*.yaml` comments | Each one names the Hermes Agent pane or session route, not the system. Every config occurrence was checked; all are keep-list. |
| `docs/infra-*.md`, `docs/archive/**` | Historical candidate notes that record what was true when they were written. |
| Legacy spellings in `channel_names` and in tests | Compatibility constants, plus tests that must present the old names to prove they still work. |

## Inventory delta

`tools/harness_rename_inventory.py --check` against a baseline re-captured
at the `origin/main` merge (`b3644d59`). The committed stage-0 baseline
dates from `9bdce72`, and the 44 merged main commits alone grew 14 classes
past it, so it could not measure this change. See "Tool changes" below.

| class | stage-0 (`9bdce72`) | at merge (`b3644d59`) | this candidate | delta vs merge |
|---|---:|---:|---:|---:|
| `stage1_docs_prose` | 996 | 1428 | 1423 | **-5** |
| `stage1_readme_notice` | 26 | 26 | 24 | **-2** |
| `stage1_prompts_prose` | 47 | 89 | 71 | **-18** |
| `stage1_config_examples` | 35 | 39 | 39 | 0 (all keep-list) |
| `stage3_mcp_control_channel` | 180 | 209 | 158 | **-51** |
| `stage3_env_vars_src` | 119 | 118 | 93 | **-25** |
| `stage3_env_vars_tests` | 375 | 399 | 391 | **-8** |
| `stage3_hooks_and_launchd` | 47 | 55 | 44 | **-11** |
| `stage5_package_import_sites_src` | 1851 | 2167 | 2175 | +8 (informational) |
| `stage5_package_import_sites_tests` | 4269 | 5121 | 5135 | +14 (informational) |
| every other class | | | | 0 |

`stage1_docs_prose` moves little by design, because almost all of it is
historical `docs/infra-*` and `docs/archive` notes. A later stage should
classify those as history rather than rewrite them.

### Tool changes (in the re-baseline commit)

- **`gated=False` for the two stage-5 package-import classes.** They count
  every `hermes_orchestrator` import. Any change that adds an import grows
  them, and main grew them by +316 / +852 between stage 0 and this merge.
  This candidate grows them only by the new module's import sites. Stage 5
  renames all of them in one pass. They are still counted, reported by
  `--check` as a note, and written to the baseline. Every other class
  still fails the check on growth.
- **`docs/infra-394-*` excluded**, as the inventory itself recommended.
  This issue's own documents describe the old names in order to retire
  them.

## Review contract: trust-anchor capture and the gate

**Entry points.** `ChannelTrustAnchors.capture` / `rebind` / `recapture`
/ `adopt` / `capture_after_confirmation` (called by
`cmux_surfaces.ChannelTrustConfirmer.confirm_seat`,
`channel_restore.RestoreChannel`, and the `channel-trust-confirm` CLI).
`ChannelTrustGate.evaluate` (called by `confirm_seat` for every managed
launch).

**State change.** Unchanged. Capture inserts one `channel_trust_anchors`
row, storing `channel_entry` and `prompt_pattern` exactly as presented.
Evaluate writes the `channel.confirm_claimed` claim, then
`channel.auto_confirmed` or a `channel.approval_required` refusal. No
migration; no row is rewritten.

**Identity checks.** The same fixed order as before. `channel_entry_single`
and `argv_template_match` compare the entry through the one
canonicalisation, and the prompt matcher is derived from the stored
pattern by `compatible_prompt_matcher`. Every other field (path, uid,
entry sha256, dist-tree sha256, manifest name and version, workspace,
surface, session, profile, build mtime) is still compared byte-exactly.

**Replay.** The claim dedup key excludes the spelling, so confirming under
one spelling and replaying under the other is the same claim, refused
`confirm_already_claimed` with zero keypresses
(`test_the_two_spellings_share_one_at_most_once_claim`).

**Refusal.** Anything that is neither spelling canonicalises to `None` and
refuses with the existing typed reasons and receipts. Argv carrying both
spellings refuses (`channel_entry_single`); a dialog showing both is
refused only by the capture paths (see the F6 correction above).

**Cases tested.**

- Normal success, both directions: capture old then gate new, and capture
  new then gate old (`test_capture_with_one_spelling_and_gate_with_the_other_confirms_once`).
- Duplicate or replay across spellings (as above).
- A seat launched before the change: `test_channel_restore` seeds a
  `hermes-control` / `server:hermes-control` anchor row, a legacy live
  resume command and a legacy dialog. The restore rebinds the anchor
  across runtimes, carries workspace authority, respawns, confirms and
  verifies (`test_same_boot_restore_carries_workspace_proof_to_new_runtime_anchor`
  and the `…same_identity_content_rebind_chain` cases).
- A stale or foreign entry refuses (argv, dialog, prompt matcher,
  capture).
- Competing mutation and interrupted external action: unchanged
  mechanisms (the claim CAS and ambiguous-receipt handling), which no
  code in this change touches, so they are skipped.
- Sidecar: unchanged bytes (critique F5), asserted by
  `test_the_sidecar_bytes_keep_the_legacy_names`; the Python side writes
  both env prefixes, so the unchanged sidecar reads its `HERMES_CONTROL_*`
  identity as before.
- A refusal recorded with a legacy-spelled dialog is captured after the
  manual Enter (`test_manual_confirmation_capture_accepts_a_legacy_spelled_dialog`,
  critique F3).

## Operational consequence at activation: none for the sidecar

An earlier revision changed the sidecar's bytes (`mcp.ts`, `main.ts`,
`package.json`), which would have moved every anchor's `entry_sha256` /
`dist_tree_sha256` and forced one manual dialog Enter per seat (368
active anchors on the live backup). Per the lead's decision on critique
F5 (recommendation (b)), those byte changes are deferred:
`git diff origin/main -- channels/hermes-control` is empty, so every live
anchor's digests still match and activation needs no manual confirmation.
The Python side alone still delivers the rename the operator sees: the
MCP config key and the dialog's launch entry `server:harness-control`
(via `channel_names`), with the identity env written under both prefixes.
The sidecar's manifest name, `serverInfo` name and advertised tool name
ride on the next sidecar change that forces re-trust anyway.

## Stages 1 + 3 combined

This lane now carries stage 3 (`origin/prep/infra-394-stage3`, `fe88d2b2`;
see `docs/infra-394-stage3-notes.md`) merged onto stage 1, then
`origin/main`. Four files conflicted. Each was resolved hunk by hunk:

- `cli.py`: the intent subparser. Stage 3's `harness-command` with the
  `hermes-command` alias on the same subparser is kept, along with stage
  1's "strict Harness JSON command" help text. The intake-poll reason
  auto-merged with both changes: "Harness intake offer" and
  `harness intake-ack ...` (the latter back to `hermes-orchestrator
  intake-ack ...` after the critique fold).
- `cmux.py`: the imports. Both were kept: `command_names` for the
  launcher matcher and `channel_names` for the channel entry. (After the
  critique fold the launcher matcher is exact again and only
  `channel_names` remains.)
- `hook_install.py`: the work-guard docstring. It keeps stage 3's
  spelling-neutral wording and stage 1's "configured Harness launcher"
  prose.
- `docs/infra-394-harness-rename-baseline.json`: not hand-merged. After
  the code conflicts it was regenerated by
  `tools/harness_rename_inventory.py`, and regenerated again after the
  `origin/main` merge.

The inventory tool auto-merged. Both sides had added the same
`SELF_DOC_PREFIX` exclusion, so the constant appeared twice. One copy
was kept, and stage 1's `gated=False` stage-5 classes were kept. Each
spelling pair still has exactly one owner. `channel_names` owns the
control channel's server key, entry and `HARNESS_CONTROL_*`
prefix (the tool name stays the sidecar's own, deferred). `command_names`
owns the launcher basename, the intent command
and the generic `HARNESS_*` env prefix. Neither module duplicates the
other.

The `origin/main` merge brought in two documents. One is a new runbook,
`docs/operations/merge-unknown-outcome.md`, whose printed commands said
`hermes merge-…`; after the critique fold they say
`hermes-orchestrator merge-…` (the launcher that resolves). The
other is historical `infra-403` notes, which account for the remaining
`stage1_docs_prose` +2 and were left as history. The baseline moved
from `1423` to `1425` for that class, and the ungated stage-5 import
classes grew with main's new modules. Combined baseline against stage
1's: `stage3_env_vars_src` 93→90, `stage3_hooks_and_launchd` 44→42,
`stage3_cmux_markers` 2→1, `stage3_hermes_command_surface_src` 37→36,
`stage3_env_vars_tests` 391→401 (compatibility tests),
`stage5_state_dir_path` 52→53.

**Operator decision for stage 5.** The decision owed by stage 3 has
been made. Bare `harness` keeps running the bring-up script, and
`harness <subcommand>` is the CLI. That is a stage-5 change.
`<state-dir>/bin/harness` stays the bring-up launcher until then.

**Activation.** No per-seat manual Enter any more: the sidecar byte
changes are deferred (critique F5), so live anchors keep verifying.
Stage 3 adds no activation step. Until stage 5 every printed command says
`hermes-orchestrator`, and nothing trusts `harness` as the CLI (critique
F1/F2).

## Critique (16181e8e) disposition

Critique: `artifacts/agent-orchestration/infra394-critique-16181e8e.md`.
Root cause (lead's framing): stages 1 + 3 treated `harness` as the CLI
before stage 5 makes it one.

| id | severity | disposition |
|---|---|---|
| F1 | Blocker | **Applied.** `command_names.render` / `argv` return `CLI_LAUNCHER` (= `hermes-orchestrator`); every literal printed-command flip (account_switch, reviews, cli, migration_gate, prompts, runbooks, `merge-unknown-outcome.md`) is back to `hermes-orchestrator ...`, and argparse `prog` is `hermes-orchestrator` with the alias epilog removed. `command_names.py` stays the one place the name is spelled; the `harness` console script and the `harness-command` alias stay. `test_no_printed_command_starts_with_bare_harness` scans every non-docstring string literal in `src/` for `harness <real subcommand>`; it finds 7 in 16181e8e's `account_switch.py` and none now. |
| F2 | Major | **Applied (removal).** `BashTargets.launchers` is `{stable_launcher_path(state_dir)}`; `is_launcher` accepts only `hermes-orchestrator`; `managed_route_prefix_length` and the work-guard retirer compare exactly again; `_is_our_hook` is byte equality again (the `same_command` widening had the same root cause). `launcher_paths`, `is_launcher_in`, `same_launcher_path`, `canonical_argv`, `same_command` deleted; `is_command_ref` reads only the legacy reference. The review gate's `reviewer-fix` matcher keeps both basenames: recognising the launcher there only turns an ordinary (safe) program call into a gated one, and `reviewer-fix` was added as a trigger word, so it is a pure tightening. Tests: bare `harness` and `<state>/bin/harness` are neither allowed nor counted; `managed_route_prefix_length` returns `None` for `<state>/bin/harness`. |
| F3 | Minor | **Applied.** `capture_after_confirmation` checks the three fixed markers literally and the entry with `any(e in screen for e in CHANNEL_ENTRIES)`, as the CLI twin does. New legacy-dialog test (fails without the fix). |
| F4 | Minor | **Applied.** `classify_bash_mutation` recognises the launcher only at command position (after `NAME=value`, `env`, `uv run [opts]`). `echo harness candidate-ready` and `ls hermes-orchestrator candidate-ready` are tested as `None`. |
| F5 | Note (decision) | **Lead decision (b), applied.** `channels/hermes-control/` reverted to `origin/main`'s bytes (`git diff origin/main -- channels/hermes-control` is empty), so digests match every live anchor and activation forces no dialog Enter. `channel_names` dropped the now-false `ACK_TOOL_NAME` / `canonical_ack_tool_name`; `test_the_sidecar_bytes_keep_the_legacy_names` asserts the manifest and advertised tool are the legacy ones. The sidecar rename rides on the next sidecar change that forces re-trust anyway. |
| F6 | Note | **Applied (notes only).** The notes wrongly listed the dialog-entry check under the gate; corrected above. Whether `evaluate` should call it is a separate, pre-existing issue. |
| F7 | Note | **Applied.** The cross-name dedup test replays the SAME request through both intent names, in both orders, and asserts one row. |
| F8 | Too defensive | **Left**, as recommended. |

The inventory baseline was regenerated after the fold (the sidecar revert
and the restored `hermes-orchestrator` printed commands grow
`stage3_mcp_control_channel`, `stage1_docs_prose`,
`stage3_hooks_and_launchd` and `stage3_cmux_markers` back toward main);
`--check` passes.
