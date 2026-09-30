"""INFRA-618 slice 1 (INFRA-630): the capped per-role operator memory
file, its commit-on-write, and its injection into every seat and child
prompt.

Entry points: ``cli.main([... "memory", "write" | "show", ...])`` for the
write, ``SeatPackageBinder`` (what ``runtime.open_runtime`` composes) for
the seat package, and ``cli.main([... "subagent-gate", ...])`` -- the
production PreToolUse hook -- for the child brief.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.cli import main
from hermes_orchestrator.config import Settings, load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.launch_packages import render_instructions_document
from hermes_orchestrator.operator_memory import (
    MEMORY_CAP_CHARS,
    MEMORY_HEADER,
    MEMORY_SECTIONS,
    template,
)
from hermes_orchestrator.role_packages import RolePackageStore
from hermes_orchestrator.seat_packages import (
    REVIEW_CONTRACT_MARKER,
    REVIEW_CONTRACT_PROMPT_FILE,
)
from tests.test_review_contract import (
    _binder,
    _brief_contract_events,
    _marked_agent_payload,
    _orchestrator_config_root,
    _packet_row,
    _real_admission,
    _run_subagent_gate_cli,
    _seed_admitted_issue,
    _seed_packet,
    _seed_running_lead,
)

MEMORY = (
    "# Builder memory\n\n"
    "## Rules\n\n- Never run ruff format on tracked files.\n\n"
    "## Facts\n\n- The live db is state.db.\n\n"
    "## Patterns\n\n- Extend the existing mechanism.\n\n"
    "## Inbox\n\n- remember: foreground pytest only.\n"
)


@pytest.fixture
def production(tmp_path: Path) -> Iterator[tuple[Settings, Database, Path]]:
    """The review-contract tests' config root: the real shipped prompts."""

    repo_root, state_dir = _orchestrator_config_root(tmp_path)
    settings = load_settings(repo_root, state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(state_dir / "state.db")
    try:
        yield settings, database, state_dir
    finally:
        database.close()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ("git", *args), cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _init_config_repo(repo: Path) -> None:
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")


def _memory_cli(
    settings: Settings, state_dir: Path, *args: str, stdin: str = ""
) -> tuple[int, dict[str, Any]]:
    saved_in, saved_out = sys.stdin, sys.stdout
    captured = io.StringIO()
    sys.stdin, sys.stdout = io.StringIO(stdin), captured
    try:
        code = main(
            [
                "--repo-root",
                str(settings.repo_root),
                "--state-dir",
                str(state_dir),
                "memory",
                *args,
                "--json",
            ]
        )
    finally:
        sys.stdin, sys.stdout = saved_in, saved_out
    return code, json.loads(captured.getvalue().strip().splitlines()[-1])


def _write(
    settings: Settings, state_dir: Path, role: str, text: str, *extra: str
) -> tuple[int, dict[str, Any]]:
    return _memory_cli(
        settings,
        state_dir,
        "write",
        "--role",
        role,
        "--file",
        "-",
        *extra,
        stdin=text,
    )


def _instructions(snapshot: Any) -> str:
    return str(json.loads(snapshot.canonical_json)["instructions"])


def test_seat_instructions_carry_the_memory_under_the_header_and_rehash(
    production: tuple[Settings, Database, Path],
) -> None:
    """Normal success + follow-on: a committed write changes the package
    every seat role resolves, and the launch document carries it."""

    settings, database, state_dir = production
    _init_config_repo(settings.repo_root)
    binder = _binder(settings, RolePackageStore(database))
    before = {
        role: binder.preview_snapshot("demo", role)
        for role in ("implementer", "merger")
    }

    for role in ("implementer", "merger"):
        code, payload = _write(settings, state_dir, role, MEMORY)
        assert code == 0, payload
        head = _git(settings.repo_root, "rev-parse", "HEAD").strip()
        assert payload["commit"] == head

    for role in ("implementer", "merger"):
        after = binder.preview_snapshot("demo", role)
        assert after is not None
        assert after.content_hash != before[role].content_hash
        instructions = _instructions(after)
        assert f"{MEMORY_HEADER}\n\n{MEMORY.strip()}" in instructions
        # Composed last, after the packaged review contract.
        assert instructions.index(REVIEW_CONTRACT_MARKER) < instructions.index(
            MEMORY_HEADER
        )
        document = render_instructions_document(
            instructions, goal="", required_skills=(), optional_skills=()
        )
        assert MEMORY.strip() in document
    # The orchestrator (no project) reads the role-wide file too.
    code, _ = _write(settings, state_dir, "orchestrator", MEMORY)
    assert code == 0


def test_a_project_file_replaces_the_role_wide_one_for_that_project(
    production: tuple[Settings, Database, Path],
) -> None:
    settings, database, state_dir = production
    _init_config_repo(settings.repo_root)
    binder = _binder(settings, RolePackageStore(database))
    assert _write(settings, state_dir, "implementer", MEMORY)[0] == 0
    project_text = MEMORY.replace("foreground pytest only", "demo only")
    code, payload = _write(
        settings, state_dir, "implementer", project_text, "--project", "demo"
    )
    assert code == 0, payload
    assert payload["path"].endswith("config/memory/demo/implementer.md")
    instructions = _instructions(binder.preview_snapshot("demo", "implementer"))
    assert "demo only" in instructions
    assert "foreground pytest only" not in instructions
    code, payload = _write(
        settings, state_dir, "implementer", MEMORY, "--project", "nope"
    )
    assert code == 1 and payload["refused"] == "unknown_project"


def test_the_child_brief_carries_the_memory_through_the_subagent_gate(
    production: tuple[Settings, Database, Path],
    tmp_path: Path,
) -> None:
    """A lead launched before the memory existed: its next managed child
    brief, through the production hook, carries the memory block."""

    settings, database, state_dir = production
    _init_config_repo(settings.repo_root)
    binder = _binder(settings, RolePackageStore(database))
    _seed_running_lead(database)
    _seed_admitted_issue(database, "INFRA-304")
    launched = binder.bind_seat("cell-demo", 1, "demo", "implementer")
    assert launched is not None
    store = RolePackageStore(database)
    launched_snapshot = store.snapshot(launched.content_hash)
    assert MEMORY_HEADER not in _instructions(launched_snapshot)

    assert _write(settings, state_dir, "implementer", MEMORY)[0] == 0

    freeze_dir = state_dir / "freezes"
    freeze_dir.mkdir(parents=True)
    worktree = tmp_path / "worktree-1"
    worktree.mkdir()
    packet_id = _seed_packet(database, worktree, 1)
    brief = "Implement the packet exactly as briefed."
    code, stdout = _run_subagent_gate_cli(
        settings,
        state_dir,
        freeze_dir,
        _marked_agent_payload(packet_id, brief, "toolu_child_1"),
    )
    assert code == 0
    prompt = json.loads(stdout.strip().splitlines()[-1])["hookSpecificOutput"][
        "updatedInput"
    ]["prompt"]
    assert prompt.startswith(brief)
    assert f"{MEMORY_HEADER}\n\n{MEMORY.strip()}" in prompt


def test_an_over_cap_write_is_refused_with_zero_writes(
    production: tuple[Settings, Database, Path],
) -> None:
    settings, _database, state_dir = production
    _init_config_repo(settings.repo_root)
    assert _write(settings, state_dir, "merger", MEMORY)[0] == 0
    path = settings.repo_root / "config" / "memory" / "merger.md"
    head = _git(settings.repo_root, "rev-parse", "HEAD")

    over = MEMORY + "- x" * MEMORY_CAP_CHARS
    code, payload = _write(settings, state_dir, "merger", over)
    assert code == 1
    assert payload["refused"] == "memory_over_cap"
    assert payload["refusal"]["code"] == "memory_over_cap"
    assert path.read_text(encoding="utf-8") == MEMORY
    assert _git(settings.repo_root, "rev-parse", "HEAD") == head
    assert _git(settings.repo_root, "status", "--porcelain") == ""

    # Exactly at the cap is accepted.
    at_cap = MEMORY + "x" * (MEMORY_CAP_CHARS - len(MEMORY) - 1) + "\n"
    assert len(at_cap) == MEMORY_CAP_CHARS
    assert _write(settings, state_dir, "merger", at_cap)[0] == 0


def test_a_text_without_the_fixed_sections_is_refused_with_zero_writes(
    production: tuple[Settings, Database, Path],
) -> None:
    settings, _database, state_dir = production
    _init_config_repo(settings.repo_root)
    head = _git(settings.repo_root, "rev-parse", "HEAD")
    for text in (
        "## Rules\n\n## Facts\n\n## Inbox\n",
        "## Facts\n\n## Rules\n\n## Patterns\n\n## Inbox\n",
        MEMORY + "\n## Inbox\n",
    ):
        code, payload = _write(settings, state_dir, "implementer", text)
        assert code == 1
        assert payload["refused"] == "memory_sections_invalid"
    assert not (settings.repo_root / "config" / "memory").exists()
    assert _git(settings.repo_root, "rev-parse", "HEAD") == head


def test_a_config_root_outside_git_is_refused_with_zero_writes(
    production: tuple[Settings, Database, Path],
) -> None:
    settings, _database, state_dir = production
    code, payload = _write(settings, state_dir, "implementer", MEMORY)
    assert code == 1
    assert payload["refused"] == "memory_repo_unavailable"
    assert not (settings.repo_root / "config" / "memory").exists()


def test_replay_writes_nothing_and_an_interrupted_write_is_committed_on_replay(
    production: tuple[Settings, Database, Path],
) -> None:
    """Duplicate/replay and interrupted external action: the commit
    covers exactly the memory path, never other staged work."""

    settings, _database, state_dir = production
    repo = settings.repo_root
    _init_config_repo(repo)
    (repo / "unrelated.txt").write_text("staged elsewhere\n", encoding="utf-8")
    _git(repo, "add", "unrelated.txt")

    code, first = _write(settings, state_dir, "implementer", MEMORY)
    assert code == 0 and first["written"] is True
    assert _git(repo, "show", "--name-only", "--format=", "HEAD").split() == [
        "config/memory/implementer.md"
    ]
    assert "A  unrelated.txt" in _git(repo, "status", "--porcelain")

    code, replay = _write(settings, state_dir, "implementer", MEMORY)
    assert code == 0
    assert replay["written"] is False and replay["commit"] is None
    assert _git(repo, "rev-parse", "HEAD").strip() == first["commit"]

    # A crash after the file write, before the commit.
    edited = MEMORY.replace("foreground", "foreground-only")
    (repo / "config" / "memory" / "implementer.md").write_text(edited, encoding="utf-8")
    code, recovered = _write(settings, state_dir, "implementer", edited)
    assert code == 0
    assert recovered["written"] is False
    assert recovered["commit"] == _git(repo, "rev-parse", "HEAD").strip()
    assert recovered["commit"] != first["commit"]


def test_no_memory_file_composes_no_block_and_show_prints_the_template(
    production: tuple[Settings, Database, Path],
) -> None:
    settings, database, state_dir = production
    binder = _binder(settings, RolePackageStore(database))
    for role in ("implementer", "merger"):
        snapshot = binder.preview_snapshot("demo", role)
        assert snapshot is not None
        assert MEMORY_HEADER not in _instructions(snapshot)
    # An empty file is the same as no file.
    memory_dir = settings.repo_root / "config" / "memory"
    memory_dir.mkdir(parents=True)
    empty_before = binder.preview_snapshot("demo", "merger")
    (memory_dir / "merger.md").write_text("\n", encoding="utf-8")
    assert binder.preview_snapshot("demo", "merger").content_hash == (
        empty_before.content_hash
    )

    code, payload = _memory_cli(settings, state_dir, "show", "--role", "implementer")
    assert code == 0
    assert payload["path"] is None
    assert payload["text"] == template()
    assert payload["cap"] == MEMORY_CAP_CHARS
    for section in MEMORY_SECTIONS:
        assert section in payload["text"]


@pytest.mark.parametrize("role", ("implementer", "merger"))
def test_show_prints_the_file_the_seat_reads(
    production: tuple[Settings, Database, Path], role: str
) -> None:
    settings, _database, state_dir = production
    _init_config_repo(settings.repo_root)
    assert _write(settings, state_dir, role, MEMORY)[0] == 0
    code, payload = _memory_cli(
        settings, state_dir, "show", "--role", role, "--project", "demo"
    )
    assert code == 0
    assert payload["text"] == MEMORY
    assert payload["chars"] == len(MEMORY)


def _lead_with_memory(
    production: tuple[Settings, Database, Path], tmp_path: Path
) -> tuple[Any, Path]:
    """A lead launched before the memory existed, then a committed
    memory write: its binder and freeze dir."""

    settings, database, state_dir = production
    _init_config_repo(settings.repo_root)
    binder = _binder(settings, RolePackageStore(database))
    _seed_running_lead(database)
    _seed_admitted_issue(database, "INFRA-304")
    assert binder.bind_seat("cell-demo", 1, "demo", "implementer") is not None
    assert _write(settings, state_dir, "implementer", MEMORY)[0] == 0
    freeze_dir = state_dir / "freezes"
    freeze_dir.mkdir(parents=True)
    return binder, freeze_dir


def _contracted_brief(settings: Settings) -> str:
    contract = (settings.repo_root / "prompts" / REVIEW_CONTRACT_PROMPT_FILE).read_text(
        encoding="utf-8"
    )
    return f"Implement the packet exactly as briefed.\n\n{contract}"


def _packet(database: Database, tmp_path: Path, index: int) -> str:
    worktree = tmp_path / f"worktree-{index}"
    worktree.mkdir()
    return _seed_packet(database, worktree, index)


def test_a_brief_carrying_the_contract_is_still_given_the_memory_once(
    production: tuple[Settings, Database, Path],
    tmp_path: Path,
) -> None:
    """Critique finding 1: a lead that pasted the contract into its brief
    -- the common case -- still gets the memory block through the
    production hook, the contract is not appended a second time, and a
    brief that carries both is dispatched byte for byte."""

    settings, database, state_dir = production
    _, freeze_dir = _lead_with_memory(production, tmp_path)
    brief = _contracted_brief(settings)
    assert MEMORY_HEADER not in brief

    code, stdout = _run_subagent_gate_cli(
        settings,
        state_dir,
        freeze_dir,
        _marked_agent_payload(_packet(database, tmp_path, 1), brief, "toolu_1"),
    )
    assert code == 0
    prompt = json.loads(stdout.strip().splitlines()[-1])["hookSpecificOutput"][
        "updatedInput"
    ]["prompt"]
    assert prompt.startswith(brief.rstrip())
    assert prompt.count(REVIEW_CONTRACT_MARKER) == 1
    assert prompt.count(MEMORY_HEADER) == 1
    assert prompt.rstrip().endswith(f"{MEMORY_HEADER}\n\n{MEMORY.strip()}")
    assert len(_brief_contract_events(database)) == 1

    # A brief carrying both: admitted unchanged, nothing journaled.
    code, stdout = _run_subagent_gate_cli(
        settings,
        state_dir,
        freeze_dir,
        _marked_agent_payload(_packet(database, tmp_path, 2), prompt, "toolu_2"),
    )
    assert code == 0
    assert "hookSpecificOutput" not in stdout
    assert len(_brief_contract_events(database)) == 1


def test_an_unrewritable_contracted_brief_without_the_memory_is_refused(
    production: tuple[Settings, Database, Path],
    tmp_path: Path,
) -> None:
    """Critique finding 1, the ``_BriefContractUnrewritable`` path: with
    no way to rewrite the input, a contracted brief missing the memory is
    refused naming the memory block, reserving nothing; the retry that
    carries it is admitted."""

    from hermes_orchestrator.cli import subagent_gate

    settings, database, _state_dir = production
    binder, freeze_dir = _lead_with_memory(production, tmp_path)
    packet_id = _packet(database, tmp_path, 1)
    before = _packet_row(database, packet_id)
    admission = _real_admission(settings, database, freeze_dir)

    def _deliver(
        *, session_id: str, packet_id: str, connection: Any, transform: Any
    ) -> Any:
        return binder.deliver_brief_contract(
            database,
            session_id,
            packet_id=packet_id,
            connection=connection,
            transform=transform,
        )

    brief = _contracted_brief(settings)
    code, message = subagent_gate(
        freeze_dir,
        _marked_agent_payload(packet_id, brief, "toolu_refused"),
        admission=admission,
        deliver_contract=_deliver,
        respond=None,
    )
    assert code == 2
    assert MEMORY_HEADER in message and f"packet:{packet_id}" in message
    assert _packet_row(database, packet_id) == before
    assert _brief_contract_events(database) == []

    corrected = f"{brief}\n\n{MEMORY_HEADER}\n\n{MEMORY.strip()}\n"
    code, message = subagent_gate(
        freeze_dir,
        _marked_agent_payload(packet_id, corrected, "toolu_retry"),
        admission=admission,
        deliver_contract=_deliver,
        respond=None,
    )
    assert (code, message) == (0, "")
    assert _packet_row(database, packet_id)[:2] == ("reserved", "toolu_retry")


def test_an_over_cap_or_malformed_file_on_disk_is_not_injected(
    production: tuple[Settings, Database, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Critique finding 5: a hand-edited file is validated on read. An
    80 KB file (or one missing its sections) composes no block, and the
    stderr warning is printed once, not on every resolution."""

    settings, database, _state_dir = production
    binder = _binder(settings, RolePackageStore(database))
    baseline = binder.preview_snapshot("demo", "implementer").content_hash
    memory_dir = settings.repo_root / "config" / "memory"
    memory_dir.mkdir(parents=True)
    path = memory_dir / "implementer.md"
    path.write_text(MEMORY + "- y\n" * 20_000, encoding="utf-8")
    assert path.stat().st_size >= 80_000
    capsys.readouterr()
    for _ in range(2):
        snapshot = binder.preview_snapshot("demo", "implementer")
        assert MEMORY_HEADER not in _instructions(snapshot)
        assert snapshot.content_hash == baseline
    warned = capsys.readouterr().err
    assert warned.count("memory_over_cap") == 1

    path.write_text("## Rules\n\n- only rules\n", encoding="utf-8")
    assert MEMORY_HEADER not in _instructions(
        binder.preview_snapshot("demo", "implementer")
    )
    assert "memory_sections_invalid" in capsys.readouterr().err


def test_the_write_reports_its_branch_and_refuses_detached_head_and_a_merge(
    production: tuple[Settings, Database, Path],
) -> None:
    """Critique finding 3: the result names the branch the commit landed
    on; a detached HEAD and a merge in progress are refused, typed,
    before the file is written."""

    settings, _database, state_dir = production
    repo = settings.repo_root
    _init_config_repo(repo)
    branch = _git(repo, "symbolic-ref", "--short", "HEAD").strip()
    code, payload = _write(settings, state_dir, "implementer", MEMORY)
    assert code == 0 and payload["branch"] == branch
    path = repo / "config" / "memory" / "implementer.md"
    edited = MEMORY.replace("foreground", "detached")

    _git(repo, "checkout", "-q", "--detach")
    code, payload = _write(settings, state_dir, "implementer", edited)
    assert code == 1 and payload["refused"] == "memory_repo_unavailable"
    assert "detached HEAD" in payload["detail"]
    assert path.read_text(encoding="utf-8") == MEMORY
    _git(repo, "checkout", "-q", branch)

    # A real conflicted merge in progress.
    (repo / "conflict.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "conflict.txt")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "other")
    (repo / "conflict.txt").write_text("other\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "other")
    _git(repo, "checkout", "-q", branch)
    (repo / "conflict.txt").write_text("mine\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "mine")
    merge = subprocess.run(
        ("git", "merge", "other"), cwd=repo, capture_output=True, text=True
    )
    assert merge.returncode != 0
    head = _git(repo, "rev-parse", "HEAD")
    code, payload = _write(settings, state_dir, "implementer", edited)
    assert code == 1 and payload["refused"] == "memory_repo_unavailable"
    assert "a merge in progress" in payload["detail"]
    assert path.read_text(encoding="utf-8") == MEMORY
    assert _git(repo, "rev-parse", "HEAD") == head


def test_a_missing_git_identity_is_refused_before_the_file_is_written(
    production: tuple[Settings, Database, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, _database, state_dir = production
    repo = settings.repo_root
    _init_config_repo(repo)
    _git(repo, "config", "--unset", "user.email")
    _git(repo, "config", "--unset", "user.name")
    _git(repo, "config", "user.useConfigOnly", "true")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        "EMAIL",
    ):
        monkeypatch.delenv(name, raising=False)
    code, payload = _write(settings, state_dir, "implementer", MEMORY)
    assert code == 1 and payload["refused"] == "memory_repo_unavailable"
    assert "git identity" in payload["detail"]
    assert not (repo / "config" / "memory").exists()


def test_a_held_index_lock_is_a_typed_refusal_that_leaves_the_file_unchanged(
    production: tuple[Settings, Database, Path],
) -> None:
    """Critique finding 4: a git failure after the file was replaced is a
    typed refusal, the previous bytes are restored (zero writes), and
    the same text replayed once the lock is gone converges."""

    settings, _database, state_dir = production
    repo = settings.repo_root
    _init_config_repo(repo)
    assert _write(settings, state_dir, "implementer", MEMORY)[0] == 0
    path = repo / "config" / "memory" / "implementer.md"
    head = _git(repo, "rev-parse", "HEAD")
    lock = repo / ".git" / "index.lock"
    lock.write_text("", encoding="utf-8")
    edited = MEMORY.replace("foreground", "locked")

    code, payload = _write(settings, state_dir, "implementer", edited)
    assert code == 1
    assert payload["refused"] == "memory_commit_failed"
    assert "restored" in payload["detail"]
    assert path.read_text(encoding="utf-8") == MEMORY
    assert _git(repo, "rev-parse", "HEAD") == head

    # A brand-new file under the lock leaves nothing behind either.
    code, payload = _write(
        settings, state_dir, "merger", MEMORY, "--project", "demo"
    )
    assert code == 1 and payload["refused"] == "memory_commit_failed"
    assert not (repo / "config" / "memory" / "demo").exists()
    assert not (repo / "config" / "memory" / "merger.md").exists()

    lock.unlink()
    assert _git(repo, "status", "--porcelain") == ""
    code, payload = _write(settings, state_dir, "implementer", edited)
    assert code == 0 and payload["written"] is True
    assert payload["commit"] == _git(repo, "rev-parse", "HEAD").strip()
    assert path.read_text(encoding="utf-8") == edited
