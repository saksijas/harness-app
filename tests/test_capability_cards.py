"""INFRA-545: the capability registry and its generated command cards.

The cards are checked into ``prompts/``; the staleness test regenerates
them from the registry, the real argparse parser and the HermesCommand
models, and fails when a checked-in card differs. Fix a failure with
``uv run python -m hermes_orchestrator.capabilities --write``.
"""

from __future__ import annotations

import importlib.util
import inspect
import re
import sys
from pathlib import Path

import pytest

from hermes_orchestrator import capabilities as caps
from hermes_orchestrator import cli, review_holds, seat_packages
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.hermes_tools import _ALLOWED_INTENTS, HermesCommandService
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.refusals import PENDING_CLEAR, REFUSALS

REPO_ROOT = Path(__file__).resolve().parents[1]
PROMPTS = REPO_ROOT / "prompts"

#: Launch-contract sizes on origin/main d8a640a4, before INFRA-545
#: (``tools/launch_contract_tokens.py --ref d8a640a4``). Builder and
#: Reviewer launch contracts must stay below them.
BASELINE_CHARS = {
    "claude-lead.md": 21_466,
    "claude-merger.md": 31_229,
    "codex-merger.md": 27_212,
}

#: INFRA-546 raised this from 40 to 44 for the Coordinator's compound
#: commands (``work add``, ``settle``, ``tell``, ``seat-state``); the card
#: was exactly at the old budget. INFRA-571 raised it to 45 for the
#: Coordinator's ``request_coordinator_restart`` intent (its boundary
#: restart has no other sanctioned channel); again exactly at budget.
#: INFRA-569 raised it to 47 for the operator hold pair (``work park``,
#: ``work unpark``); again exactly at budget. INFRA-594 raised it to 48
#: for ``issue-release``, the supported release of an idle claimed or
#: assigned issue (the only other route was a hand edit of the claim and
#: assignment rows); again exactly at budget.
MAX_CARD_LINES = 48


def _load_token_tool():
    path = REPO_ROOT / "tools" / "launch_contract_tokens.py"
    spec = importlib.util.spec_from_file_location("launch_contract_tokens", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_checked_in_cards_are_current() -> None:
    stale = caps.stale_prompts(REPO_ROOT)
    assert stale == [], (
        "stale command cards; run `uv run python -m "
        f"hermes_orchestrator.capabilities --write`: {stale}"
    )
    assert caps.main(["--check", "--repo-root", str(REPO_ROOT)]) == 0


def test_check_reports_a_stale_card(tmp_path: Path) -> None:
    (tmp_path / "prompts").mkdir()
    for name in caps.CARD_TARGETS:
        text = (PROMPTS / name).read_text(encoding="utf-8")
        (tmp_path / "prompts" / name).write_text(text, encoding="utf-8")
    lead = tmp_path / "prompts" / "claude-lead.md"
    lead.write_text(
        lead.read_text(encoding="utf-8").replace("-- ", "-- stale ", 1),
        encoding="utf-8",
    )
    assert caps.stale_prompts(tmp_path) == [lead]
    assert caps.main(["--check", "--repo-root", str(tmp_path)]) == 1
    assert caps.main(["--write", "--repo-root", str(tmp_path)]) == 0
    assert caps.stale_prompts(tmp_path) == []


def test_every_registry_command_exists() -> None:
    parser = cli._parser()
    models = caps.intent_models()
    for capability in caps.CAPABILITIES:
        intent = capability.intent
        if intent is not None:
            assert intent in models, capability.command
        else:
            # raises when the subcommand path is not in the parser
            caps.find_parser(parser, capability.command)
        assert capability.roles <= set(caps.CARD_ROLES), capability.command


def test_every_card_refusal_code_is_enumerated() -> None:
    for capability in caps.CAPABILITIES:
        for code in capability.refusals:
            assert code in REFUSALS or code in PENDING_CLEAR, (
                capability.command,
                code,
            )


def test_omitted_flags_exist_on_their_command() -> None:
    parser = cli._parser()
    for capability in caps.CAPABILITIES:
        if not capability.omit:
            continue
        sub = caps.find_parser(parser, capability.command)
        flags = {
            option for action in sub._actions for option in action.option_strings
        }
        assert set(capability.omit) <= flags, capability.command


@pytest.mark.parametrize("name", sorted(caps.CARD_TARGETS))
def test_every_launched_prompt_carries_its_role_card(name: str) -> None:
    role = caps.CARD_TARGETS[name]
    text = (PROMPTS / name).read_text(encoding="utf-8")
    card = caps.card_of(text)
    assert card is not None, name
    assert text.startswith(card), f"{name}: the card must open the prompt"
    assert card == caps.render_card(role)
    assert f"role={role};" in card.splitlines()[0]


@pytest.mark.parametrize("role", caps.CARD_ROLES)
def test_card_is_short(role: str) -> None:
    lines = caps.render_card(role).splitlines()
    assert len(lines) <= MAX_CARD_LINES, (role, len(lines))
    assert all(len(line) <= 400 for line in lines), role


def test_every_role_has_a_card_target() -> None:
    assert set(caps.CARD_TARGETS.values()) == set(caps.CARD_ROLES)


def test_coordinator_contract_names_the_read_commands() -> None:
    for name in ("claude-coordinator.md", "hermes-orchestrator.md"):
        text = (PROMPTS / name).read_text(encoding="utf-8")
        prose = caps.strip_card(text)
        for command in ("explain", "stuck", "work-context", "board"):
            assert f"`{command}" in prose, (name, command)
        card = caps.card_of(text)
        assert card is not None
        for command in ("explain", "stuck", "work-context", "board"):
            assert f"`{command}" in card, (name, command)
        assert "sqlite3 -readonly" in prose, name


def test_builder_card_keeps_the_scratch_worktree_and_target_issue_line() -> None:
    lead = caps.strip_card((PROMPTS / "claude-lead.md").read_text(encoding="utf-8"))
    assert "`target-issue`" in lead
    assert "`scratch-worktree add`" in lead
    card = caps.render_card("implementer")
    assert "`issue claim" in card
    assert "`tools scratch-worktree add" in card


@pytest.mark.parametrize("name", sorted(BASELINE_CHARS))
def test_builder_and_reviewer_launch_contracts_shrank(name: str) -> None:
    tool = _load_token_tool()
    contract = tool.launch_contract(name)
    assert len(contract) < BASELINE_CHARS[name], (name, len(contract))


def _entry(command: str) -> caps.Capability:
    (found,) = [c for c in caps.CAPABILITIES if c.command == command]
    return found


def test_every_launched_prompt_file_is_a_card_target() -> None:
    # Correction f3c66959 packet 8: a prompt either launch table resolves
    # must carry its role's card, so a new runtime prompt cannot launch
    # without one.
    pairs = {(name, role) for role, name in seat_packages._PROMPT_FILES.items()}
    pairs |= {
        (name, role) for (role, _), name in seat_packages._RUNTIME_PROMPT_FILES.items()
    }
    for name, role in pairs:
        assert caps.CARD_TARGETS.get(name) == role, (name, role)


def test_every_carded_intent_is_allowed() -> None:
    carded = {c.intent for c in caps.CAPABILITIES if c.intent is not None}
    assert carded <= _ALLOWED_INTENTS, carded - _ALLOWED_INTENTS


def test_token_tool_reuses_the_card_targets() -> None:
    tool = _load_token_tool()
    assert tool.PROMPTS is caps.CARD_TARGETS
    assert tool.REVIEW_CONTRACT_ROLES is seat_packages.REVIEW_CONTRACT_ROLES


def test_aggregate_hold_codes_belong_to_review_reassess() -> None:
    # Correction f3c66959 packet 2: only ``ReviewHolds._reprove`` raises
    # them, and only ``reassess`` calls it; ``aggregate-pr integrate``
    # never does.
    codes = ("aggregate_revision_drift", "aggregate_publication_pending")
    reprove = inspect.getsource(review_holds.ReviewHolds._reprove)
    reassess = inspect.getsource(review_holds.ReviewHolds.reassess)
    assert all(code in reprove for code in codes)
    assert "self._reprove(" in reassess
    assert set(codes) <= set(_entry("review-reassess").refusals)
    assert not set(codes) & set(_entry("merge aggregate integrate").refusals)


def test_operator_instruction_required_belongs_to_queue_issue(
    tmp_path: Path,
) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        service = HermesCommandService(
            QueueService(database, EventStore(database), {"demo"})
        )
        queued = service.execute(
            {"intent": "queue_issue", "issue_id": "ENG-9", "project_key": "demo"}
        )
        retried = service.execute({"intent": "retry", "issue_id": "ENG-9"})
    finally:
        database.close()
    assert queued.code == "operator_instruction_required"
    assert retried.code != "operator_instruction_required"
    assert "operator_instruction_required" not in _entry(
        f"{caps.LEGACY_INTENT_COMMAND} retry"
    ).refusals


def test_card_marks_refusal_codes_without_a_clear() -> None:
    card = caps.render_card("merger")
    assert "run its `refusal.clear`." not in card
    assert "a `*` code has none" in card
    assert "hold_conflict*" in card  # an unaudited INFRA-561 code
    for capability in caps.CAPABILITIES:
        for code in capability.refusals:
            assert caps.has_clear(code) == (code not in PENDING_CLEAR)


def test_card_says_which_commands_have_no_json_flag() -> None:
    card = caps.render_card("merger")
    (line,) = [x for x in card.splitlines() if x.startswith("- W `review submit")]
    assert "(no `--json`)" in line


def test_coordinator_card_shows_nested_intent_shapes() -> None:
    card = caps.render_card("orchestrator")
    (raise_line,) = [
        x for x in card.splitlines() if "`raise_operator_decision {" in x
    ]
    assert "options=[{label tradeoffs},...]1+" in raise_line
    assert "[urgency=0-3]" in raise_line
    assert "[facts=[str,...]]" in raise_line
    assert "`accept_packet {packet_id evidence={str:str}}`" in card
    assert "`reprioritize {issue_id priority=1-4 [requested_by]}`" in card


#: Intents the Coordinator runs through a CLI subcommand instead.
CLI_FORMS = {"queue_issue": "queue-add"}


def test_every_intent_named_in_coordinator_prose_is_carded() -> None:
    # Correction f3c66959 packet 6: a Coordinator prompt never names an
    # intent its card does not carry.
    for name in ("claude-coordinator.md", "hermes-orchestrator.md"):
        text = (PROMPTS / name).read_text(encoding="utf-8")
        card = caps.card_of(text)
        assert card is not None
        carded = set(re.findall(r"`([a-z_]+) \{", card)) | set(
            re.findall(r"`([a-z_]+)`", card)
        )
        named = set(re.findall(r"`([a-z]+(?:_[a-z]+)+)`", caps.strip_card(text)))
        missing = {n for n in named & _ALLOWED_INTENTS if n not in carded}
        # An intent the prose runs through its CLI form is carded as that.
        for intent, command in CLI_FORMS.items():
            if intent in missing and f"`{command} " in card:
                missing.discard(intent)
        assert not missing, (name, missing)
