"""INFRA-544: the refusal registry, its enumeration, and ``stuck``."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import shlex
from collections import defaultdict
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest

import hermes_orchestrator
from hermes_orchestrator import account_switch
from hermes_orchestrator import cli as cli_module
from hermes_orchestrator.codex_rpc import (
    THREAD_READ_ARCHIVED,
    THREAD_READ_NOT_LOADED,
    THREAD_READ_REJECTED_UNKNOWN,
    CodexRequestFailed,
)
from hermes_orchestrator.db import Database, LiveDatabaseRefused, StaleRuntimeRefused
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.hermes_tools import _COMMAND_ADAPTER, HermesCommandService
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.refusals import (
    NO_ACTION_PREFIX,
    PENDING_CLEAR,
    PENDING_CLEAR_AUDIT_ISSUE,
    REFUSALS,
    RETRY_PREFIX,
    annotate,
    code_of,
    refusal_payload,
    render_clear,
)
from hermes_orchestrator.scheduler import graph_snapshot
from tests.test_explain import (
    PROJECT,
    STAMP,
    SWITCH_ID,
    _admit,
    _cell,
    _claim,
    _correction,
    _lease,
    _review,
    _seed,
    _wake,
)

PACKAGE = Path(hermes_orchestrator.__file__).parent

#: A refusal code: lower snake case with at least one underscore.
_CODE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$")
#: A call that raises or builds a refusal.
_REFUSAL_CALL = re.compile(r"(Refused|Refusal|refuse|refused)$")
_CODE_KEYWORDS = ("code", "reason_code", "reason")
#: ``hermes-command`` answers these success codes; they are not refusals.
_RESULT_SUCCESS = frozenset({"accepted", "ok", "queued", "reprioritized"})

#: Refusal codes produced outside a ``*Refused(...)`` call, so the AST
#: scan cannot see them: the cells ``DispatchResult`` status for the
#: account-switch fence, the typed seat-thread delivery reason
#: (INFRA-539), the typed ``thread/read -32600`` code, and the residual
#: completion barrier's reasons (``CompletionRefused(reason)`` receives
#: them through a variable).
_EXTRA_CODES = frozenset(
    {
        "account_switch_in_progress",
        "seat_runtime_thread_unavailable",
        "thread_read_archived",
        "thread_read_not_loaded",
        "thread_read_rejected_unknown",
        # issue_requeue raises these through its ``refuse`` helper
        "requeue_live_claim",
        "requeue_live_lease",
        "requeue_process_active",
        "requeue_live_assignment",
        "requeue_live_packet",
        "requeue_live_child",
        "requeue_unresolved_correction",
        "requeue_candidate_wake_pending",
        "requeue_review_open",
        "requeue_work_node_active",
        "requeue_ci_repair_wake",
        "requeue_ci_repair_custody",
        "undispositioned_residuals",
        "follow_up_required",
        "evidence_required",
        "decider_required",
        # INFRA-546: ``tell``/``seat-state``'s seat-alias identity checks
        # emit a plain ``{"error": ...}`` payload (the same shape
        # ``lead-instruct``'s own unregistered codes use), never a
        # ``*Refused``/``*Refusal`` call the AST scan can see.
        "seat_alias_unknown",
        "seat_alias_ambiguous",
        # INFRA-599: ``next``'s offer-level refusals ride in a
        # ``NextResult(refused=...)`` field, not a ``*Refused`` call.
        "offer_activation_refused",
        "offer_held",
        # INFRA-589: ``_candidate_children_gate`` returns a plain
        # refusal string (``print(mismatch, file=sys.stderr)``), never
        # a ``*Refused``/``*Refusal`` call the AST scan can see.
        "children_accounting_mismatch",
        # INFRA-601 correction 62e69fab: ``reservation_guard_in`` returns
        # its correction-share refusal as a prefixed reason string.
        "correction_share_full",
    }
)


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _string_constants(trees: dict[Path, ast.Module]) -> dict[str, set[str]]:
    constants: dict[str, set[str]] = defaultdict(set)
    for tree in trees.values():
        for node in tree.body:
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, ast.AnnAssign):
                targets = [node.target]
            else:
                continue
            value = node.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                for target in targets:
                    if isinstance(target, ast.Name):
                        constants[target.id].add(value.value)
    return constants


def _values(node: ast.expr, constants: dict[str, set[str]]) -> set[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.Name):
        return constants.get(node.id, set())
    if isinstance(node, ast.Attribute):
        return constants.get(node.attr, set())
    return set()


def enumerate_refusal_codes() -> dict[str, set[str]]:
    """Every refusal code the package can emit, with ``file:line`` sites.

    Sources: the first positional and ``code``/``reason_code``/``reason``
    keyword of every ``*Refused``/``*Refusal``/``*refuse(d)`` call (string
    literals and module string constants), every non-success
    ``HermesCommandResult`` code, every ``NextAction``/``Fence`` ``code``,
    and :data:`_EXTRA_CODES`.
    """

    trees = {path: ast.parse(path.read_text()) for path in PACKAGE.rglob("*.py")}
    constants = _string_constants(trees)
    found: dict[str, set[str]] = defaultdict(set)
    for path, tree in trees.items():
        where = path.relative_to(PACKAGE)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node)
            candidates: list[ast.expr] = []
            if _REFUSAL_CALL.search(name):
                candidates = node.args[:1] + [
                    keyword.value
                    for keyword in node.keywords
                    if keyword.arg in _CODE_KEYWORDS
                ]
            elif name == "HermesCommandResult":
                candidates = node.args[1:2]
            elif name in ("NextAction", "Fence"):
                candidates = node.args[3:4] + [
                    keyword.value for keyword in node.keywords if keyword.arg == "code"
                ]
            for candidate in candidates:
                for value in _values(candidate, constants):
                    if value in _RESULT_SUCCESS:
                        continue
                    if _CODE.match(value) or name == "HermesCommandResult":
                        found[value].add(f"{where}:{node.lineno}")
    for code in _EXTRA_CODES:
        found[code].add("tests/test_refusals.py:_EXTRA_CODES")
    return found



LAUNCHER = "hermes-orchestrator"
ADOPT_SWITCH = "6" * 64
IDLE_SWITCH = "7" * 64
OTHER = "other"


@pytest.fixture(scope="module")
def enumerated() -> dict[str, set[str]]:
    return enumerate_refusal_codes()


# -- registry ------------------------------------------------------------------


def test_every_enumerated_code_is_registered_or_pending(enumerated) -> None:
    missing = sorted(set(enumerated) - set(REFUSALS) - set(PENDING_CLEAR))
    assert missing == [], {code: sorted(enumerated[code]) for code in missing}


def test_registry_and_pending_are_disjoint_and_not_stale(enumerated) -> None:
    assert set(REFUSALS).isdisjoint(PENDING_CLEAR)
    assert sorted(set(PENDING_CLEAR) - set(enumerated)) == []
    assert sorted(set(REFUSALS) - set(enumerated)) == []


def test_pending_reasons_are_one_line(enumerated) -> None:
    for code, reason in PENDING_CLEAR.items():
        assert reason.strip() and "\n" not in reason, code
    # INFRA-544 report: the registry is small and explicit; the rest wait.
    # main's 101 (INFRA-561, INFRA-546, INFRA-551) plus INFRA-560's
    # invalid_request (101 + 1), plus INFRA-496's sidecar_drifted, INFRA-566's
    # foreign_pull_request_at_head and INFRA-498's mergeability_unknown
    # (102 + 3), plus INFRA-515's four selected-worker refusals (105 + 4),
    # plus correction df7c9fc7's rollout_outranked and
    # worker_replacement_unavailable (109 + 2), minus INFRA-504's removed
    # anchor_identity_mismatch (111 - 1), plus INFRA-570's
    # issue_in_active_cell and superseded_by_invalid (110 + 2), plus
    # INFRA-569's five work park / unpark codes (112 + 5), plus INFRA-516's
    # orchestrator_rollout_in_flight and orchestrator_replacement_unavailable
    # (117 + 2), plus correction 4bdf1d2c's binding_generation_stale and
    # orchestrator_unbound (119 + 2), plus INFRA-483's child_not_found and
    # child_already_completed, the deliberate child-stop CLI settlement's
    # own refusal reasons (121 + 2), plus its child_stop_ambiguous for a
    # fenced or superseded execution (123 + 1), plus INFRA-577's
    # seat_unconfirmed (124 + 1), plus INFRA-582's config_root_unresolved
    # (125 + 1), plus INFRA-578's integration_head_red and its
    # ci-settle --recheck-head refusals not_head, head_unsettled and
    # not_red (126 + 4), plus INFRA-587's five credential/grant codes
    # (130 + 5; an unknown enroll alias reuses the existing
    # destination_unknown_alias, so unknown_account_alias was dropped),
    # plus INFRA-599's five ``next`` codes (135 + 5), plus INFRA-594's
    # four issue-release codes and issue_release_checkout_worked (140 + 5),
    # plus INFRA-592's lost_work_suspected hold, its worktree-restore
    # refusals lost_work_finding_stale and lost_work_restore_failed, and
    # lost_work_path_not_derived, the refusal for a lease whose registered
    # path is not the derived issue path (145 + 4), plus INFRA-589's
    # children_accounting_mismatch for the candidate children-accounting
    # gate (149 + 1), plus INFRA-604's decision_not_pending and three
    # decision_request_* codes (150 + 4), plus INFRA-579's
    # profile_constraint_unsatisfied (154 + 1), its rotation
    # abandon/relaunch codes abandon_required, no_open_attempt,
    # replacement_active and rotation_owner_live, and its
    # template_unresolved (155 + 5), plus its switch_start_has_task
    # switch-clear refusal (160 + 1), plus its switch-clear --thread
    # switch_record_not_found (161 + 1), INFRA-601's correction_share_full
    # packet-reservation refusal (162 + 1), INFRA-610's
    # worktree_reclaim_stuck (163 + 1), INFRA-605's four ``rehearse
    # plan`` codes (164 + 4) and slice C's three milestone store codes
    # (168 + 3), plus slice D's rehearsal_append_tail_failed and
    # rehearsal_run_in_progress (171 + 2), plus the postgres-template
    # rehearsal_store_backend_unavailable (173 + 1), plus
    # rehearsal_refresh_not_integration_head (174 + 1), plus INFRA-615's
    # project archive active_work (175 + 1), plus INFRA-613's
    # activation_ambiguous explain block (176 + 1), plus INFRA-618's
    # four memory write refusals (177 + 4).
    assert len(REFUSALS) == 181
    assert len(PENDING_CLEAR) == len(set(enumerated) - set(REFUSALS))


@pytest.mark.parametrize(
    "code", ("binding_generation_stale", "orchestrator_unbound")
)
def test_orchestrator_replacement_row_codes_render_a_clear(code: str) -> None:
    """Correction 4bdf1d2c packet 2(b): the two codes a replacement row
    settles with before adopting name the generation read and the apply
    that carries it."""

    clear = render_clear(code)
    assert clear
    assert f"{LAUNCHER} roles status" in clear
    assert '"scope": "orchestrator_replacement"' in clear
    assert '"expected_generation": "<generation>"' in clear


def test_the_2026_09_24_cases_are_covered() -> None:
    assert "completion-dispose {issue}" in REFUSALS["undispositioned_residuals"].clear
    assert REFUSALS["adoption_uncertain"].clear == (
        f"{LAUNCHER} account-switch resume --switch-id {{switch_id}}"
    )
    assert REFUSALS["account_switch_in_progress"].clear == (
        REFUSALS["adoption_uncertain"].clear
    )
    for code in ("live_schema_ahead", "live_schema_differs"):
        assert REFUSALS[code].is_retry
        assert "runtime activation" in REFUSALS[code].meaning
    assert "no operator" in REFUSALS["live_schema_ahead"].meaning
    assert "seat_runtime_thread_unavailable" in REFUSALS
    # correction 85b5532d: none of the five stays pending, and the
    # thread/read -32600 split is registered case by case
    for code in (
        "undispositioned_residuals",
        "adoption_uncertain",
        "account_switch_in_progress",
        "live_schema_ahead",
        "live_schema_differs",
        "seat_runtime_thread_unavailable",
        "thread_read_archived",
        "thread_read_not_loaded",
        "thread_read_rejected_unknown",
    ):
        assert code not in PENDING_CLEAR, code
    assert "codex_thread_read_rejected" not in PENDING_CLEAR
    assert "codex_thread_read_rejected" not in REFUSALS


def test_every_pending_clear_names_its_audit_issue() -> None:
    issue = re.compile(r"\b[A-Z][A-Z0-9]+-[0-9]+\b")
    for code, reason in PENDING_CLEAR.items():
        assert issue.search(reason), code
        assert PENDING_CLEAR_AUDIT_ISSUE in reason, code


def test_the_audit_issue_is_a_real_issue_id() -> None:
    assert re.fullmatch(r"[A-Z]+-\d+", PENDING_CLEAR_AUDIT_ISSUE)


_PENDING_BASELINE = Path(__file__).parent / "fixtures" / "refusal_pending_baseline.txt"


def test_pending_clear_only_shrinks() -> None:
    """Ratchet: PENDING_CLEAR may lose codes (INFRA-561 audits them) but never
    gain one. A new refusal code must ship with a registered clear. When a
    code leaves PENDING_CLEAR, delete its line from the baseline file."""

    baseline = set(_PENDING_BASELINE.read_text().split())
    added = sorted(set(PENDING_CLEAR) - baseline)
    assert added == [], f"new uncleared refusal codes; register a clear: {added}"


def _stuck_codes(enumerated: dict[str, set[str]]) -> set[str]:
    """Every code ``derive_next``/``stuck`` can emit: each ``NextAction``/
    ``Fence`` code in explain.py, the open-switch fence codes, and the
    ``unknown_admission_state`` fallback ``stuck_items`` applies."""

    from hermes_orchestrator import explain

    codes = {
        code
        for code, sites in enumerated.items()
        if any(site.startswith("explain.py:") for site in sites)
    }
    return codes | {
        explain.SWITCH_OPEN,
        explain.SWITCH_ADOPTION_UNCERTAIN,
        "unknown_admission_state",
    }


def test_no_stuck_derived_code_stays_pending(enumerated) -> None:
    codes = _stuck_codes(enumerated)
    assert {
        "admission_parked",
        "project_paused",
        "review_blocked",
        "unknown_admission_state",
        "not_in_work_graph",
        "development_without_claim",
        "review_without_wake",
    } <= codes
    for code in sorted(codes):
        assert code in REFUSALS and code not in PENDING_CLEAR, code


def test_review_blocked_is_the_mergers_decision(state, capsys) -> None:
    _repo, state_dir = state
    database = Database.open(state_dir / "state.db")
    try:
        _admit(database, "DEMO-21", "review")
        review_id = _review(
            database, "DEMO-21", "e1" * 20, "blocked", reason="merge_refused:405"
        )
    finally:
        database.close()
    assert REFUSALS["review_blocked"].operator_only
    assert REFUSALS["review_blocked"].decider == "Merger"
    item = _by(_stuck(state, capsys), "DEMO-21")
    settle = f"{LAUNCHER} merge settle --project {PROJECT} --review {review_id}"
    assert item["code"] == "review_blocked"
    assert item["clear"] is None and item["operator_only"] is True
    assert item["operator_clear"] == settle
    assert f"Merger decision: {settle} is Merger-only" in item["reason"]
    code, out, _err = _run(state, capsys, "stuck")
    assert code == 0
    assert f"clear: Merger decision only; on Merger instruction: {settle}" in out
    code, out, err = _run(state, capsys, "explain", "issue", "DEMO-21", "--json")
    assert code == 0, err
    explained = json.loads(out)
    assert explained["next"]["command"] is None
    assert explained["next"]["review_id"] == review_id


def test_unknown_admission_state_is_a_re_read_retry(state, capsys) -> None:
    _repo, state_dir = state
    database = Database.open(state_dir / "state.db")
    try:
        _admit(database, "DEMO-22", "limbo")
    finally:
        database.close()
    item = _by(_stuck(state, capsys), "DEMO-22")
    assert item["code"] == "unknown_admission_state"
    assert item["clear"] == render_clear("unknown_admission_state", issue="DEMO-22")
    assert item["clear"].startswith(RETRY_PREFIX)
    assert item["clear"].endswith("explain issue DEMO-22")


def _concrete(command: str) -> list[str]:
    command = re.sub(r"<([a-z_]+)\|[^>]*>", r"\1", command)
    for placeholder, value in (
        ("<priority>", "2"),
        ("<key=value>", "reason=superseded"),
        ("<daemon_checkout>", "/tmp/checkout"),
        ("<revision>", "3"),
        ("<generation>", "3"),
        # jobs_launcher_unrendered's clear: --uid is int-typed, so the
        # generic <name> -> name fallback below (a bare word) would not
        # parse.
        ("<uid>", "501"),
        # INFRA-515: the profile_retry/profile_revert JSON's rollout_id
        # is an int.
        ("<rollout_id>", "3"),
        # INFRA-618: memory --role is a choice of seat-package roles.
        ("<role>", "implementer"),
    ):
        command = command.replace(placeholder, value)
    command = re.sub(r"<([a-z_]+)>", r"\1", command)
    return shlex.split(command)


def _clear_commands(clear: str) -> list[str]:
    """The launcher commands a rendered ``clear`` names: every backtick span
    holding the launcher, else the text from the launcher up to a trailing
    `` (`` note -- so trailing prose never reaches the parser."""

    head = f"{LAUNCHER} "
    spans = [span for span in re.findall(r"`([^`]*)`", clear) if head in span]
    if spans:
        return [span[span.index(head) :] for span in spans]
    if head not in clear:
        return []
    command = clear[clear.index(head) :]
    return [command.split(" (", 1)[0]]


def _parse_clear_command(command: str) -> object:
    words = _concrete(command)
    assert words[0] == LAUNCHER
    if words[1] == "account-switch":
        return account_switch._build_arg_parser().parse_args(words[2:])
    return cli_module._parser().parse_args(words[1:])


@pytest.mark.parametrize("code", sorted(REFUSALS))
def test_every_registered_clear_parses_or_is_a_retry(code: str) -> None:
    refusal = REFUSALS[code]
    assert refusal.meaning.strip()
    clear = render_clear(
        code,
        issue="DEMO-8",
        project=PROJECT,
        switch_id=SWITCH_ID,
        event="event-DEMO-9",
        pr=109,
    )
    assert clear is not None and "{" not in clear.replace('{"', "")
    commands = _clear_commands(clear)
    if refusal.is_no_action:
        # A no-action clear names no command to run.
        assert commands == []
        return
    if not refusal.is_retry:
        # A command clear starts with the command itself.
        assert clear.startswith(LAUNCHER), clear
        assert commands
    # Every command a clear names -- a retry's included -- must parse.
    for command in commands:
        parsed = _parse_clear_command(command)
        if getattr(parsed, "command", None) == "hermes-command":
            _COMMAND_ADAPTER.validate_python(json.loads(parsed.request_json))


#: The codes INFRA-561 batch 1 moved from PENDING_CLEAR to REFUSALS. Each
#: one's clear is already proven by test_every_registered_clear_parses_or_
#: is_a_retry above; this test is the traceable record of the batch itself.
INFRA_561_BATCH_1_CODES = (
    "abandon_conflict",
    "account_identity_unavailable",
    "alias_reassigned",
    "alias_unbound",
    "already_adopted",
    "children_active",
    "claim_lost",
    "no_owner",
    "not_stalled",
    "owner_stale_entry",
    "owner_unreadable",
    "pull_request_publication_mismatch",
    "queue_lease_inconsistent",
    "restart_in_progress",
    "resume_command_unreadable",
    "seat_generation_stale",
    "seat_is_stalled",
    "seat_not_alive",
    "seat_store_changed_by_login",
    "seat_unbound",
    "source_identity_changed",
    "source_identity_unverified",
    "system_held",
    # Correction b433f4cd packet 3: live-hit pending codes of the ranking.
    "no_active_lead",
    "resume_command_missing",
    "workspace_not_found",
)

#: Uncleared codes this batch investigated but deliberately left pending
#: (a genuinely ambiguous clear, or one that would need a new command).
INFRA_561_BATCH_1_LEFT_PENDING = (
    "resume_command_invalid",
    # Correction b433f4cd packet 3: live-hit codes left pending, each with a
    # per-code reason under 'Acceptance deviation' in the batch notes.
    "reconciliation_required",
    "rejected",
    "session_mismatch",
)


def test_infra_561_batch_1_codes_are_registered() -> None:
    for code in INFRA_561_BATCH_1_CODES:
        assert code in REFUSALS, code
        assert code not in PENDING_CLEAR, code
        # Every batch code's first command word (when it names one) is a
        # real CLI subcommand/intent -- reuses the same parser both
        # ``test_every_registered_clear_parses_or_is_a_retry`` and the
        # CLI itself resolve against.
        clear = render_clear(
            code,
            issue="DEMO-8",
            project=PROJECT,
            switch_id=SWITCH_ID,
            event="event-DEMO-9",
            pr=109,
        )
        assert clear is not None
        for command in _clear_commands(clear):
            _parse_clear_command(command)


def test_infra_561_batch_1_left_pending_codes_stay_pending() -> None:
    for code in INFRA_561_BATCH_1_LEFT_PENDING:
        assert code in PENDING_CLEAR, code
        assert code not in REFUSALS, code
        assert PENDING_CLEAR_AUDIT_ISSUE in PENDING_CLEAR[code], code


# -- INFRA-561 correction b433f4cd ------------------------------------------------


def test_seat_not_alive_is_never_raised_by_the_rotation_its_clear_names(
    enumerated,
) -> None:
    """Packet 1: seat_not_alive's clear is ``seat rotate --cell <cell>``,
    and rotation never raises it -- only restore-channel proves a live
    seat (INFRA-504 retired recover-channel, which used to as well)."""

    assert REFUSALS["seat_not_alive"].clear.endswith("seat rotate --cell <cell>")
    assert "process table could not be read" in REFUSALS["seat_not_alive"].meaning
    files = {
        site.split(":", 1)[0] for site in enumerated["seat_not_alive"]
    } - {"refusals.py"}
    assert files == {"channel_restore.py"}, files
    rotation = (
        Path(hermes_orchestrator.__file__).parent / "lead_rotation.py"
    ).read_text(encoding="utf-8")
    assert "seat_not_alive" not in rotation


def test_the_shared_restart_codes_name_every_command_that_raises_them() -> None:
    """Packet 1: children_active, restart_in_progress, claim_lost and
    resume_command_unreadable are raised by restart-stalled-lead,
    adopt-hooks and restore-channel alike, so the clear re-runs whichever
    one refused; children_active names the child-stop command."""

    for code in (
        "children_active",
        "restart_in_progress",
        "claim_lost",
        "resume_command_unreadable",
    ):
        clear = REFUSALS[code].clear
        assert clear.startswith(RETRY_PREFIX), code
        assert clear.endswith(
            "re-run the same command (restart-stalled-lead, adopt-hooks or "
            "restore-channel)"
        ), code
        assert "restart-stalled-lead <cell>" not in clear, code
    (child_stop,) = _clear_commands(REFUSALS["children_active"].clear)
    parsed = _parse_clear_command(child_stop)
    assert parsed.command == "child-stop"


def test_source_identity_changed_is_an_agent_verify_not_an_operator_reassign(
) -> None:
    """Packet 2: the ordinary clear verifies the account; only the
    alias_reassigned cause of a canonical alias needs the operator."""

    refusal = REFUSALS["source_identity_changed"]
    assert refusal.operator_action is None
    assert not refusal.operator_only
    (command,) = _clear_commands(refusal.clear)
    words = _concrete(command)
    assert words[1:3] == ["account-switch", "verify-account"]
    assert "--reassign" not in words
    parsed = _parse_clear_command(command)
    assert parsed.command == "verify-account"
    assert "on operator instruction only" in refusal.clear


def test_the_m1_to_m5_registry_texts() -> None:
    """Packet 4 (M1-M5): the corrected meanings and clears."""

    no_owner = REFUSALS["no_owner"].meaning
    assert "codex_merger.py ChannelRecoveryRefused" in no_owner
    assert "MERGER_ORDINARY_REASONS" not in no_owner
    assert "no retry clears it" in no_owner
    assert "--kind canonical" in REFUSALS["alias_reassigned"].clear
    assert "seat alias with only legacy" in REFUSALS["alias_unbound"].meaning
    assert "superseded candidate sha" in (
        REFUSALS["queue_lease_inconsistent"].meaning
    )
    for code in ("seat_store_changed_by_login", "already_adopted", "not_stalled"):
        assert REFUSALS[code].clear.startswith(NO_ACTION_PREFIX), code
        assert REFUSALS[code].is_no_action and not REFUSALS[code].is_retry
    mismatch = REFUSALS["pull_request_publication_mismatch"].clear
    assert "`gh pr close <n>`" in mismatch
    assert mismatch.index("gh pr close") < mismatch.index("issue submit")


def test_annotate_skips_a_success_payload() -> None:
    """M4: ``achieved``/``ok`` true is a success, even when its ``reason``
    names a registered code."""

    for payload in (
        {"achieved": True, "reason": "already_adopted"},
        {"ok": True, "reason": "not_stalled"},
    ):
        assert annotate(payload) is payload
    refused = annotate({"achieved": False, "reason": "already_adopted"})
    assert refused["refusal"]["code"] == "already_adopted"


def test_annotate_prefers_the_raise_sites_own_clear() -> None:
    """Packet 1: a payload whose raise site printed its own ``clear``
    carries that one clear in its refusal block, never a second one."""

    site = "`hermes-orchestrator child-stop --session s-1 --child <id>`"
    annotated = annotate({"error": "children_active", "clear": site})
    assert annotated["refusal"]["clear"] == site
    assert annotated["refusal"]["meaning"] == REFUSALS["children_active"].meaning
    no_site = annotate({"error": "children_active", "clear": None})
    assert no_site["refusal"]["clear"] == REFUSALS["children_active"].clear


# -- boundaries: add keys, never rename ------------------------------------------


def test_annotate_adds_a_refusal_key_only() -> None:
    payload = {"refused": "undispositioned_residuals", "issue_id": "DEMO-8"}
    annotated = annotate(payload)
    assert {k: v for k, v in annotated.items() if k != "refusal"} == payload
    assert annotated["refusal"]["code"] == "undispositioned_residuals"
    assert annotated["refusal"]["clear"].startswith(
        f"{LAUNCHER} completion-dispose DEMO-8 --project <project> "
    )
    unregistered = {"refused": "cas_drift"}
    assert annotate(unregistered) is unregistered
    assert annotate([1, 2]) == [1, 2]
    kept = {"reason": "adoption_uncertain", "refusal": "theirs"}
    assert annotate(kept) is kept


def test_print_json_gains_refusal_key(capsys) -> None:
    cli_module._print(
        {"delivery_reason": "seat_runtime_thread_unavailable", "issue_id": "X-1"},
        json_output=True,
        human="",
    )
    printed = json.loads(capsys.readouterr().out)
    assert printed["delivery_reason"] == "seat_runtime_thread_unavailable"
    assert printed["refusal"]["clear"] == (
        f"{LAUNCHER} --repo-root <daemon_checkout> issue submit X-1"
    )
    cli_module._print({"reason": "x"}, json_output=False, human="plain")
    assert capsys.readouterr().out == "plain\n"


class _SwitchOpen(ValueError):
    code = "account_switch_in_progress"


def test_hermes_command_rejection_keeps_reason_and_adds_refusal(
    tmp_path: Path,
) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        queue = QueueService(database, EventStore(database), {PROJECT})

        def resume(_command: object) -> dict[str, object]:
            raise _SwitchOpen("cell fenced by an open account switch")

        def plain(_command: object) -> dict[str, object]:
            raise ValueError("nope")

        service = HermesCommandService(queue, handlers={"resume": resume})
        result = service.execute({"intent": "resume", "project_key": PROJECT})
        assert result.code == "rejected"
        assert result.state["reason"] == "cell fenced by an open account switch"
        assert result.state["refusal"]["code"] == "account_switch_in_progress"
        service = HermesCommandService(queue, handlers={"resume": plain})
        result = service.execute({"intent": "resume", "project_key": PROJECT})
        assert result.state == {"reason": "nope"}
    finally:
        database.close()


def test_live_database_refusals_carry_registered_codes() -> None:
    assert code_of(LiveDatabaseRefused("x")) == "live_schema_differs"
    for code in (
        "live_schema_ahead",
        "live_runtime_identity_unavailable",
        "candidate_code_live_state",
    ):
        assert code_of(LiveDatabaseRefused("x", code=code)) == code
    stale = StaleRuntimeRefused(
        bundled_max=1, database_max=2, database=Path("state.db"), launcher=None
    )
    assert code_of(stale) == "stale_runtime_copy"


def test_main_reports_a_live_database_refusal_as_one_json_line(
    monkeypatch, capsys
) -> None:
    def refuse(_arguments: object) -> int:
        raise LiveDatabaseRefused(
            "live schema is ahead\nretry the same command", code="live_schema_ahead"
        )

    monkeypatch.setattr(cli_module, "_reexec_before_activation_window", lambda _a: None)
    monkeypatch.setattr(cli_module, "_main", refuse)
    assert cli_module.main(["env"]) == 1
    [line] = capsys.readouterr().err.splitlines()
    payload = json.loads(line)
    assert payload["code"] == "live_schema_ahead"
    assert payload["clear"].startswith(RETRY_PREFIX)
    assert payload["detail"] == "live schema is ahead retry the same command"


def test_thread_read_invalid_request_is_split_by_what_is_observable() -> None:
    archived = CodexRequestFailed(
        "thread/read", -32600, "session thr-1 is archived; run codex unarchive"
    )
    assert archived.refusal_code == THREAD_READ_ARCHIVED
    for message in ("thread not loaded: thr-1", "Thread thr-1 not found"):
        not_loaded = CodexRequestFailed("thread/read", -32600, message)
        assert not_loaded.refusal_code == THREAD_READ_NOT_LOADED
    # nothing observable: never guessed as not loaded
    for message in (None, "", "Invalid request", "session thr-1 IS ARCHIVED"):
        unknown = CodexRequestFailed("thread/read", -32600, message)
        assert unknown.refusal_code == THREAD_READ_REJECTED_UNKNOWN
    assert CodexRequestFailed("thread/read", -32601).refusal_code is None
    assert CodexRequestFailed("turn/start", -32600).refusal_code is None
    # every distinguishable case has a registered clear or retry; the
    # seat-runtime case is typed from the channel binding, not the error
    for code in (
        THREAD_READ_ARCHIVED,
        THREAD_READ_NOT_LOADED,
        THREAD_READ_REJECTED_UNKNOWN,
        "seat_runtime_thread_unavailable",
    ):
        assert code in REFUSALS and code not in PENDING_CLEAR
    assert REFUSALS[THREAD_READ_ARCHIVED].is_retry
    assert REFUSALS[THREAD_READ_NOT_LOADED].is_retry
    assert REFUSALS[THREAD_READ_REJECTED_UNKNOWN].is_retry
    assert "thread tools" in REFUSALS[THREAD_READ_REJECTED_UNKNOWN].clear
    assert code_of(archived) == THREAD_READ_ARCHIVED


# -- stuck ---------------------------------------------------------------------


def _switch(db: Database, switch_id: str, cell_id: str, *extra: str) -> None:
    events = EventStore(db)
    with db.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="account_switch.begun",
                aggregate_type="account_switch",
                aggregate_id=switch_id,
                payload={
                    "cell_id": cell_id,
                    "session_id": f"session-{cell_id}",
                    "worker_generation": 1,
                    "source_alias": f"alias-{cell_id}",
                    "destination_alias": "max-z",
                    "nonce": f"n-{switch_id[:4]}",
                },
            ),
        )
        for event_type in extra:
            events.append(
                connection,
                EventInput(
                    event_type=event_type,
                    aggregate_type="account_switch",
                    aggregate_id=switch_id,
                    payload={"seat_alias": f"alias-{cell_id}", "probe": "unavailable"},
                ),
            )


@pytest.fixture
def state(configured_repo: tuple[Path, Path]) -> Iterator[tuple[Path, Path]]:
    repo, state_dir = configured_repo
    database = Database.open(state_dir / "state.db")
    try:
        _seed(database)
        # adoption_uncertain on a claimed (retired) cell: the issue is stuck
        _cell(database, "cell-adopt", "max-h", state="stopped")
        _admit(database, "DEMO-15", "in_development")
        _claim(database, "claim-15", "DEMO-15", "cell-adopt", "development")
        _switch(
            database,
            ADOPT_SWITCH,
            "cell-adopt",
            "account_switch.adoption_uncertain",
        )
        # an open switch on another project's ACTIVE seat that no issue
        # claims: a bare dispatch fence (one active cell per project lane)
        database.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at, lane_role) "
            "VALUES ('cell-idle', ?, 'active', 'max-i', 'session-cell-idle', "
            "?, ?, 'development')",
            (OTHER, STAMP, STAMP),
        )
        database.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, "
            "state, instruction_id, dependency_ready, overlap_risk, "
            "admitted_at, updated_at) VALUES ('OTHER-1', ?, 2, 'done', "
            "'instr-OTHER-1', 1, 0, ?, ?)",
            (OTHER, STAMP, STAMP),
        )
        _switch(database, IDLE_SWITCH, "cell-idle")
    finally:
        database.close()
    yield repo, state_dir


def _run(state: tuple[Path, Path], capsys, *argv: str) -> tuple[int, str, str]:
    repo, state_dir = state
    code = cli_module.main(
        ["--repo-root", str(repo), "--state-dir", str(state_dir), *argv]
    )
    out, err = capsys.readouterr()
    return code, out, err


def _stuck(state, capsys) -> list[dict]:
    code, out, err = _run(state, capsys, "stuck", "--json")
    assert code == 0, err
    return json.loads(out)


def _by(items: list[dict], identity: str) -> dict:
    [item] = [item for item in items if item["identity"] == identity]
    return item


def test_stuck_finds_undispositioned_residuals(state, capsys) -> None:
    item = _by(_stuck(state, capsys), "DEMO-8")
    assert item["code"] == "undispositioned_residuals"
    assert item["meaning"] == REFUSALS["undispositioned_residuals"].meaning
    assert item["clear"].startswith(
        f"{LAUNCHER} completion-dispose DEMO-8 --project demo --disposition "
    )


def test_stuck_finds_adoption_uncertain(state, capsys) -> None:
    item = _by(_stuck(state, capsys), "DEMO-15")
    assert item["code"] == "adoption_uncertain"
    assert item["clear"] == (
        f"{LAUNCHER} account-switch resume --switch-id {ADOPT_SWITCH}"
    )


def test_stuck_finds_the_dispatch_fence(state, capsys) -> None:
    items = _stuck(state, capsys)
    claimed = _by(items, "DEMO-7")
    assert claimed["code"] == "account_switch_in_progress"
    assert claimed["clear"] == (
        f"{LAUNCHER} account-switch resume --switch-id {SWITCH_ID}"
    )
    fence = _by(items, IDLE_SWITCH)
    assert fence["subject"] == "fence"
    assert fence["project_key"] == OTHER
    assert fence["code"] == "account_switch_in_progress"
    assert fence["clear"] == (
        f"{LAUNCHER} account-switch resume --switch-id {IDLE_SWITCH}"
    )
    # a fence an issue already names is not listed twice
    assert [i for i in items if i["identity"] in (SWITCH_ID, ADOPT_SWITCH)] == []


def test_stuck_names_merge_reconcile_and_pending_clears(state, capsys) -> None:
    items = _stuck(state, capsys)
    assert _by(items, "DEMO-9")["code"] == "settlement_failed_after_merge"
    parked = _by(items, "DEMO-6")
    assert parked["code"] == "admission_parked"
    assert parked["operator_only"] is True
    assert parked["clear"] is None and parked["clear_pending"] is None
    assert parked["operator_clear"] == (
        f"{LAUNCHER} hermes-command --json "
        "'{\"intent\": \"retry\", \"issue_id\": \"DEMO-6\"}'"
    )
    for item in items:
        assert item["code"] in REFUSALS or item["code"] in PENDING_CLEAR
        if item["operator_only"]:
            assert item["clear"] is None and item["operator_clear"]
        else:
            assert (item["clear"] is None) == (item["clear_pending"] is not None)


def test_running_the_admission_parked_clear_unblocks_the_issue(
    state, capsys
) -> None:
    parked = _by(_stuck(state, capsys), "DEMO-6")
    argv = shlex.split(parked["operator_clear"])
    assert argv[0] == LAUNCHER
    code, out, err = _run(state, capsys, *argv[1:])
    assert code == 0, (out, err)
    assert all(item["identity"] != "DEMO-6" for item in _stuck(state, capsys))
    _repo, state_dir = state
    database = Database.open(state_dir / "state.db")
    try:
        row = database.execute(
            "SELECT state FROM admitted_issues WHERE issue_id = 'DEMO-6'"
        ).fetchone()
    finally:
        database.close()
    assert row["state"] == "queued"


def test_unclaimed_rework_is_not_stuck_and_names_the_correction(
    state, capsys
) -> None:
    _repo, state_dir = state
    database = Database.open(state_dir / "state.db")
    try:
        _admit(database, "DEMO-16", "in_development")
        _lease(database, "DEMO-16")
        _correction(
            database, "d1" * 16, "DEMO-16", "acknowledged", "feature/demo-16"
        )
    finally:
        database.close()
    assert all(item["identity"] != "DEMO-16" for item in _stuck(state, capsys))
    code, out, err = _run(state, capsys, "explain", "issue", "DEMO-16")
    assert code == 0, err
    assert f"candidate submit DEMO-16 --correction {'d1' * 16}" in out


def test_paused_project_is_operator_only(state, capsys) -> None:
    code, out, err = _run(
        state,
        capsys,
        "hermes-command",
        "--json",
        json.dumps(
            {"intent": "pause", "project_key": PROJECT, "reason": "hold"}
        ),
    )
    assert code == 0, (out, err)
    items = _stuck(state, capsys)
    paused = [item for item in items if item["code"] == "project_paused"]
    assert paused
    resume = render_clear("project_paused", project=PROJECT)
    for item in paused:
        assert item["operator_only"] is True
        assert item["clear"] is None and item["operator_clear"] == resume
    code, out, err = _run(state, capsys, "stuck", "--project", PROJECT)
    assert code == 0, err
    assert f"clear: operator decision only; on operator instruction: {resume}" in out
    assert "\n  clear: " + resume not in out
    code, out, err = _run(state, capsys, "explain", "issue", "DEMO-1")
    assert code == 0, err
    assert "operator decision: resume only on operator instruction" in out
    assert '"intent": "resume"' not in out.split("next:")[-1].splitlines()[0]


def test_stuck_text_and_project_filter(state, capsys) -> None:
    code, out, err = _run(state, capsys, "stuck", "--project", PROJECT)
    assert code == 0, err
    assert "[adoption_uncertain]" in out
    assert f"account-switch resume --switch-id {ADOPT_SWITCH}" in out
    assert "clear: operator decision only; on operator instruction: " in out
    code, out, err = _run(state, capsys, "stuck", "--project", "nothing-here")
    assert code == 0, err
    assert out.strip() == "nothing stuck"


def test_stuck_never_writes(state, capsys) -> None:
    _repo, state_dir = state
    db_path = state_dir / "state.db"

    def snapshot() -> tuple[dict[str, int], dict[str, str]]:
        database = Database.open(db_path)
        try:
            tables = [
                str(row["name"])
                for row in database.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
            counts = {
                table: int(
                    database.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
                )
                for table in tables
            }
        finally:
            database.close()
        files = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(state_dir.glob("state.db*"))
        }
        return counts, files

    before = snapshot()
    for argv in (("stuck",), ("stuck", "--json"), ("stuck", "--project", PROJECT)):
        code, _out, err = _run(state, capsys, *argv)
        assert code == 0, err
    assert snapshot() == before


def test_refusal_payload_shape() -> None:
    assert refusal_payload("cas_drift") is None
    payload = refusal_payload("project_paused", project=PROJECT)
    assert payload is not None
    assert set(payload) == {"code", "meaning", "clear", "operator_only"}
    assert payload["operator_only"] is True
    residual = refusal_payload("undispositioned_residuals")
    assert residual is not None and "operator_only" not in residual
    assert payload["clear"] == (
        f"{LAUNCHER} hermes-command --json "
        "'{\"intent\": \"resume\", \"project_key\": \"demo\"}'"
    )


# -- issue-requeue: the development_without_claim clear -----------------------

ORPHAN = "DEMO-20"


def _orphan(state: tuple[Path, Path], *seed) -> Database:
    """``ORPHAN`` in_development with nothing working it, plus ``seed``."""

    _repo, state_dir = state
    database = Database.open(state_dir / "state.db")
    _admit(database, ORPHAN, "in_development")
    for each in seed:
        each(database)
    return database


def _requeue(state, capsys) -> tuple[int, dict]:
    code, out, err = _run(
        state, capsys, "issue-requeue", "--project", PROJECT, "--issue", ORPHAN,
        "--json",
    )
    return code, json.loads(out or err)


def _writes(database: Database) -> tuple[str, int, int]:
    row = database.execute(
        "SELECT state, updated_at FROM admitted_issues WHERE issue_id = ?",
        (ORPHAN,),
    ).fetchone()
    events = database.execute(
        "SELECT count(*) FROM events WHERE aggregate_id = ?", (ORPHAN,)
    ).fetchone()[0]
    total = database.execute("SELECT count(*) FROM events").fetchone()[0]
    return f"{row['state']}@{row['updated_at']}", int(events), int(total)


def test_issue_requeue_is_the_registered_clear_and_unblocks_the_orphan(
    state, capsys
) -> None:
    database = _orphan(state)
    try:
        item = _by(_stuck(state, capsys), ORPHAN)
        assert item["code"] == "development_without_claim"
        assert item["operator_only"] is False
        assert item["clear"] == (
            f"{LAUNCHER} issue requeue --project {PROJECT} --issue {ORPHAN}"
        )
        argv = shlex.split(item["clear"])
        code, out, err = _run(state, capsys, *argv[1:], "--json")
        assert code == 0, (out, err)
        payload = json.loads(out)
        assert payload["changed"] is True and payload["state"] == "queued"
        row = database.execute(
            "SELECT state, priority, instruction_id FROM admitted_issues "
            "WHERE issue_id = ?",
            (ORPHAN,),
        ).fetchone()
        assert tuple(row) == ("queued", 2, f"instr-{ORPHAN}")
        [event] = database.execute(
            "SELECT event_type, actor, payload_json FROM events "
            "WHERE aggregate_id = ?",
            (ORPHAN,),
        ).fetchall()
        assert event["event_type"] == "issue.transitioned"
        assert event["actor"] == "issue-requeue"
        assert json.loads(event["payload_json"])["to"] == "queued"
        assert all(i["identity"] != ORPHAN for i in _stuck(state, capsys))
    finally:
        database.close()


def test_issue_requeue_replay_is_a_no_op(state, capsys) -> None:
    database = _orphan(state)
    try:
        assert _requeue(state, capsys)[0] == 0
        before = _writes(database)
        code, payload = _requeue(state, capsys)
        assert code == 0
        assert payload["changed"] is False and payload["event_id"] is None
        assert _writes(database) == before
    finally:
        database.close()


def _reclaiming_lease(database: Database) -> None:
    _lease(database, ORPHAN)
    database.execute(
        "UPDATE worktree_leases SET state = 'reclaiming' WHERE issue_id = ?",
        (ORPHAN,),
    )


def _live_process(database: Database) -> None:
    _lease(database, ORPHAN)
    database.execute(
        "INSERT INTO process_leases(lease_id, project_key, kind, pid, pgid, "
        "cwd, create_time, state, acquired_at, updated_at) VALUES "
        "('proc-20', ?, 'codex', 4242, 4242, ?, 1.0, 'active', ?, ?)",
        (PROJECT, f"/wt/{ORPHAN}/sub", STAMP, STAMP),
    )


def _live_assignment(database: Database) -> None:
    database.execute(
        "INSERT INTO lead_assignments(assignment_id, schema_version, "
        "project_key, issue_id, cell_id, session_id, profile_alias, "
        "instruction_id, queue_transition, state, created_at, updated_at) "
        "VALUES ('asg-20', 1, ?, ?, 'cell-dev', 'session-cell-dev', 'max-a', "
        "'instr-DEMO-20', 'in_development', 'published', ?, ?)",
        (PROJECT, ORPHAN, STAMP, STAMP),
    )


def _live_packet(database: Database) -> None:
    database.execute(
        "INSERT INTO subagent_packets(packet_id, issue_id, project_key, "
        "cell_id, session_id, generation, model_tier, effort, "
        "allowed_files_json, worktree, depends_on_json, red_test, "
        "verification_json, invariants, resource_note, state, created_at, "
        "updated_at) VALUES ('pkt-20', ?, ?, 'cell-dev', 'session-cell-dev', "
        "1, 'sonnet', 'medium', '[]', '/wt', '[]', 't', '[]', 'i', 'r', "
        "'reserved', ?, ?)",
        (ORPHAN, PROJECT, STAMP, STAMP),
    )


def _live_child(database: Database) -> None:
    _live_packet(database)
    database.execute(
        "UPDATE subagent_packets SET tool_use_id = 'tool-20' "
        "WHERE packet_id = 'pkt-20'"
    )
    database.execute(
        "INSERT INTO lead_children(session_id, child_id, state, started_at, "
        "tool_use_id) VALUES ('session-cell-dev', 'child-20', 'started', ?, "
        "'tool-20')",
        (STAMP,),
    )


def _live_correction(database: Database) -> None:
    _lease(database, ORPHAN)
    _correction(database, "d2" * 16, ORPHAN, "pending", "feature/demo-20")


def _open_review(database: Database) -> None:
    _review(database, ORPHAN, "c3" * 20, "pending")


def _active_work_node(database: Database) -> None:
    database.execute(
        "INSERT INTO work_nodes(node_id, schema_version, project_key, kind, "
        "issue_id, title, state, created_at, updated_at) VALUES "
        "('roadmap:demo-20', 1, ?, 'roadmap', ?, 'demo 20', 'running', ?, ?)",
        (PROJECT, ORPHAN, STAMP, STAMP),
    )


def _ci_repair_wake(database: Database) -> None:
    _lease(database, ORPHAN)
    database.execute(
        "INSERT INTO ci_repair_wakes(project_key, merge_sha, repository, "
        "pr_number, candidate_branch, candidate_sha, packet_json, state, "
        "created_at, updated_at) VALUES (?, ?, 'owner/demo', 7, "
        "'feature/demo-20', ?, '{}', 'pending', ?, ?)",
        (PROJECT, "e4" * 20, "f5" * 20, STAMP, STAMP),
    )


def _ci_repair_custody(database: Database) -> None:
    _lease(database, ORPHAN)
    database.execute(
        "INSERT INTO ci_repair_custody(project_key, custody_id, repository, "
        "pr_number, branch, base_branch, head_sha, aggregate_pr_number, "
        "aggregate_designation_revision, origin_merge_sha, "
        "unresolved_merge_sha, lineage_chain_json, state, merger_thread_id, "
        "merger_generation, bound_at, bound_by, updated_at) VALUES "
        "(?, 'custody-20', 'owner/demo', 8, 'feature/demo-20', 'main', ?, 6, "
        "1, ?, ?, '[]', 'accepting', 'thr-merger', 1, ?, 'merger', ?)",
        (PROJECT, "a6" * 20, "b7" * 20, "c8" * 20, STAMP, STAMP),
    )


@pytest.mark.parametrize(
    ("seed", "reason"),
    [
        (_reclaiming_lease, "requeue_live_lease"),
        (_live_process, "requeue_process_active"),
        (_live_assignment, "requeue_live_assignment"),
        (_live_packet, "requeue_live_packet"),
        (_live_child, "requeue_live_child"),
        (_live_correction, "requeue_unresolved_correction"),
        (lambda db: _wake(db, ORPHAN, "d9" * 20), "requeue_candidate_wake_pending"),
        (_open_review, "requeue_review_open"),
        (_active_work_node, "requeue_work_node_active"),
        (_ci_repair_wake, "requeue_ci_repair_wake"),
        (_ci_repair_custody, "requeue_ci_repair_custody"),
        (
            lambda db: _claim(db, "claim-20", ORPHAN, "cell-dev", "development"),
            "requeue_live_claim",
        ),
    ],
)
def test_issue_requeue_refuses_live_work_with_zero_writes(
    state, capsys, seed, reason: str
) -> None:
    database = _orphan(state, seed)
    try:
        before = _writes(database)
        code, payload = _requeue(state, capsys)
        assert code == 1
        assert payload["refused"] == reason
        assert payload["refusal"]["code"] == reason
        assert _writes(database) == before
    finally:
        database.close()


def test_issue_requeue_refuses_an_issue_not_in_development(state, capsys) -> None:
    code, _out, err = _run(
        state, capsys, "issue-requeue", "--project", PROJECT, "--issue", "DEMO-4",
    )
    assert code == 1
    assert "requeue_issue_not_in_development" in err


def _other_branch_correction(database: Database) -> None:
    _lease(database, ORPHAN)
    _correction(database, "e3" * 16, ORPHAN, "pending", "feature/demo-20-old")


def _process_outside_checkout(database: Database) -> None:
    _lease(database, ORPHAN)
    database.execute(
        "INSERT INTO process_leases(lease_id, project_key, kind, pid, pgid, "
        "cwd, create_time, state, acquired_at, updated_at) VALUES "
        "('proc-21', ?, 'codex', 4243, 4243, '/wt/DEMO-200', 1.0, 'active', "
        "?, ?)",
        (PROJECT, STAMP, STAMP),
    )


@pytest.mark.parametrize(
    "seed",
    [
        lambda db: _lease(db, ORPHAN),
        _other_branch_correction,
        _process_outside_checkout,
    ],
)
def test_issue_requeue_allows_an_attachable_lease(state, capsys, seed) -> None:
    """An active/checkpointed lease is not live work: target-issue
    reattaches it. Neither is another branch's correction nor a process
    outside the checkout."""

    database = _orphan(state, seed)
    try:
        code, payload = _requeue(state, capsys)
        assert code == 0, payload
        assert payload["changed"] is True
        assert database.execute(
            "SELECT state FROM worktree_leases WHERE issue_id = ?", (ORPHAN,)
        ).fetchone()[0] == "active"
    finally:
        database.close()


def test_issue_requeue_competing_writers_exactly_one_wins(state) -> None:
    import threading

    from hermes_orchestrator.issue_requeue import requeue_orphaned_issue

    database = _orphan(state)
    database.close()
    _repo, state_dir = state
    barrier = threading.Barrier(2)
    results: list[object] = []

    def race() -> None:
        own = Database.open(state_dir / "state.db")
        try:
            barrier.wait()
            results.append(
                requeue_orphaned_issue(
                    own, EventStore(own), project_key=PROJECT, issue_id=ORPHAN
                )
            )
        finally:
            own.close()

    threads = [threading.Thread(target=race) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(result.changed for result in results) == [False, True]
    database = Database.open(state_dir / "state.db")
    try:
        assert database.execute(
            "SELECT count(*) FROM events WHERE aggregate_id = ? "
            "AND event_type = 'issue.transitioned'",
            (ORPHAN,),
        ).fetchone()[0] == 1
    finally:
        database.close()


# -- review_without_wake: a new candidate is the clear ------------------------


def test_review_without_wake_clears_by_a_new_commit_and_candidate_submit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hermes_orchestrator.codex_queue import CodexQueueDelivery
    from tests.test_cli import (
        _bound_candidate_lane,
        _git,
        _rev_parse,
        _submit_flow,
        base_arguments,
        invoke,
    )
    from tests.test_codex_queue import (
        FakeQueueProcessFactory,
        FakeQueueRpc,
        make_merger,
        stored_channel,
    )

    configured, repository, lane_path = _bound_candidate_lane(tmp_path)
    _repo_root, state_dir = configured
    # the REAL durable wake path (CodexQueueDelivery over CodexMerger),
    # registering its wake rows in the same state.db explain reads
    database = Database.open(state_dir / "state.db")
    stored_channel(database)
    factory = FakeQueueProcessFactory()
    factory.rpc = FakeQueueRpc()
    deliverer = CodexQueueDelivery(
        channels=make_merger(database),
        manifest_root=state_dir / "manifests",
        process_factory=factory,
        rpc_factory=lambda: factory.rpc,
    )
    monkeypatch.setattr(
        cli_module,
        "_open_merge_flow",
        lambda _settings, _runtime: _submit_flow(repository, state_dir, deliverer),
    )

    def submit() -> None:
        result = invoke(
            [*base_arguments(configured), "candidate", "submit", "ENG-9", "--json"]
        )
        assert result.exit_code == 0, result.output

    def stuck() -> list[dict]:
        result = invoke([*base_arguments(configured), "stuck", "--json"])
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)

    try:
        submit()
        first = _rev_parse(lane_path, "HEAD")
        # the stuck shape: admission in review, its only wake closed
        # without a live verdict
        database.execute(
            "UPDATE wake_deliveries SET state = 'completed' WHERE issue_id = 'ENG-9'"
        )
        database.execute(
            "UPDATE admitted_issues SET state = 'review' WHERE issue_id = 'ENG-9'"
        )
        item = _by(stuck(), "ENG-9")
        assert item["code"] == "review_without_wake"
        assert item["clear"] == render_clear("review_without_wake", issue="ENG-9")
        # the same sha cannot re-arm (one wake per project/status/sha)
        invoke([*base_arguments(configured), "candidate", "submit", "ENG-9"])
        assert _by(stuck(), "ENG-9")["code"] == "review_without_wake"
        # the registered clear: push a new commit, then candidate submit
        (lane_path / "again.py").write_text("again = 1\n", encoding="utf-8")
        _git(lane_path, "add", "again.py")
        _git(lane_path, "commit", "-m", "new candidate")
        _git(lane_path, "push", "origin", "feature/eng-9")
        assert _rev_parse(lane_path, "HEAD") != first
        submit()
        assert all(entry["identity"] != "ENG-9" for entry in stuck())
        explained = invoke(
            [*base_arguments(configured), "explain", "issue", "ENG-9", "--json"]
        )
        assert explained.exit_code == 0, explained.output
        assert '"in_review"' in explained.stdout
    finally:
        database.close()


@pytest.mark.parametrize("admitted", [state.value for state in IssueState])
def test_every_admitted_issue_derives_a_graph_node(state, admitted) -> None:
    """``not_in_work_graph`` is registered as a re-read retry, not a
    command: the graph derives an issue node for EVERY admitted_issues row
    of the project, whatever its state, so a queued admission without one
    exists only between explain's graph snapshot and its admissions read.
    """

    _repo, state_dir = state
    database = Database.open(state_dir / "state.db")
    _admit(database, ORPHAN, admitted)
    graph, _selection = graph_snapshot(
        database, PROJECT, now=datetime.fromisoformat(STAMP), slot_limit=1
    )
    assert ORPHAN in {
        node.issue_id for node in graph.nodes if node.kind == "issue"
    }
    clear = REFUSALS["not_in_work_graph"].clear
    assert clear.startswith(RETRY_PREFIX)
    assert clear.endswith("explain issue {issue}")


def test_abandon_required_clear_is_handoff_scoped() -> None:
    """INFRA-579 round 4: the machine-emitted abandon names the handoff, so
    a stale copy refuses ``no_open_attempt`` instead of abandoning a LATER
    rotation; the registered-but-pid-unmatched stop is described too."""

    refusal = REFUSALS["abandon_required"]
    assert refusal.clear.endswith(
        "rotate-lead --cell <cell> --abandon --handoff <handoff>"
    )
    assert "never matched its cmux surface" in refusal.meaning


def test_correction_share_full_is_registered_with_a_parsing_work_graph_clear(
    enumerated,
) -> None:
    """INFRA-601 correction 62e69fab packet 4: packet reservation's
    ``correction_share_full`` refusal is registered (not pending), is a
    retry once the waiting work binds, and names a ``work-graph show``
    command the real CLI parses for the project."""

    from hermes_orchestrator.packet_admission import CORRECTION_SHARE_FULL

    assert CORRECTION_SHARE_FULL == "correction_share_full"
    assert CORRECTION_SHARE_FULL in enumerated
    assert CORRECTION_SHARE_FULL not in PENDING_CLEAR
    refusal = REFUSALS[CORRECTION_SHARE_FULL]
    assert refusal.is_retry and refusal.decider == "operator"
    clear = render_clear(CORRECTION_SHARE_FULL, project=PROJECT)
    assert clear is not None
    [command] = _clear_commands(clear)
    assert command == f"{LAUNCHER} work-graph show --project {PROJECT}"
    parsed = _parse_clear_command(command)
    assert parsed.project == PROJECT
    payload = refusal_payload(CORRECTION_SHARE_FULL, project=PROJECT)
    assert payload == {
        "code": CORRECTION_SHARE_FULL,
        "meaning": refusal.meaning,
        "clear": clear,
    }
