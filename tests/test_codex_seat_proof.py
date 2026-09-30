"""Codex seats slice 3: the seat-root proof accepts a managed Codex root."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.process_identity import ProcessCandidate
from hermes_orchestrator.seat_capacity import prove_seat_root
from tests.test_cmux_surfaces import SESSION
from tests.test_seat_capacity import (
    _authorize_default_seat,
    _which_for,
    seed_cell,
    seed_profile_lease,
)

NATIVE = "01a0ee35-6849-7351-912d-2b945ff3e760"
BYPASS = "--dangerously-bypass-approvals-and-sandbox"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def trusted_codex(tmp_path: Path) -> Path:
    path = tmp_path / "vendor" / "bin" / "codex"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xcf\xfa\xed\xfe")
    return path


def _prove(
    database: Database,
    *,
    argv: tuple[str, ...],
    env: dict[str, str],
    home: Path,
    cwd: Path,
    trusted_codex: Path,
    trusted_claude: Path,
) -> object:
    return prove_seat_root(
        database,
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        generation=1,
        root=ProcessCandidate(pid=4242, ppid=1, argv=argv, cwd=str(cwd)),
        profile_dirs=lambda alias: home if alias == "max-a" else None,
        environ=lambda pid: env,
        which=_which_for(trusted_claude),
        codex_executable=lambda: str(trusted_codex),
    )


def test_codex_root_proves_on_codex_home_and_every_other_axis(
    database: Database, tmp_path: Path, trusted_codex: Path
) -> None:
    home = tmp_path / "codex-a"
    cwd = tmp_path / "worktree"
    cwd.mkdir()
    seed_cell(database)
    seed_profile_lease(database)
    _authorize_default_seat(database, seat_cwd=cwd)
    trusted_claude = tmp_path / "claude-bin" / "claude"
    codex_argv = (str(trusted_codex), "-p", f"harness-{SESSION}", BYPASS)

    def prove(**overrides: object) -> object:
        values: dict[str, object] = {
            "argv": codex_argv,
            "env": {"CODEX_HOME": str(home)},
            "home": home,
            "cwd": cwd,
            "trusted_codex": trusted_codex,
            "trusted_claude": trusted_claude,
        }
        values.update(overrides)
        return _prove(database, **values)  # type: ignore[arg-type]

    assert prove() is not None
    assert prove(argv=(*codex_argv, "resume", NATIVE)) is not None
    # Wrong account directory, or only the Claude variable set.
    assert prove(env={"CODEX_HOME": str(tmp_path / "codex-b")}) is None
    assert prove(env={"CLAUDE_CONFIG_DIR": str(home)}) is None
    # A route-changing key still refuses.
    assert prove(env={"CODEX_HOME": str(home), "AWS_PROFILE": "x"}) is None
    # Not the trusted binary: another path, a bare name, a same-named
    # script run by an interpreter.
    other = tmp_path / "elsewhere" / "codex"
    other.parent.mkdir()
    other.write_bytes(b"x")
    assert prove(argv=(str(other), *codex_argv[1:])) is None
    assert prove(argv=("codex", *codex_argv[1:])) is None
    assert prove(argv=("/usr/bin/python3", str(trusted_codex), *codex_argv[1:])) is None
    # Wrong cwd.
    assert prove(cwd=tmp_path) is None
