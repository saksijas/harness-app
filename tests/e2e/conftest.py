"""INFRA-580: fixtures for end-to-end CLI scenarios.

``e2e`` gives each test a fresh :class:`~tests.e2e.harness.E2EHarness`:
a disposable config root and project repository, a state directory whose
``state.db`` is a copy of ONE migrated template database built per
session (migrations dominate per-test cost), and the recording boundary
fakes of ``tests/e2e/fakes.py``. ``e2e_factory`` builds more than one
(the determinism check runs a scenario twice).
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

import pytest

from tests.e2e import fakes as boundary
from tests.e2e.harness import E2EHarness


@pytest.fixture(scope="session")
def e2e_template_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One migrated database per session, built by the real ``init``."""

    from hermes_orchestrator.cli import main

    root = tmp_path_factory.mktemp("e2e-template")
    config = root / "config"
    config.mkdir()
    (config / "projects.yaml").write_text("projects: {}\n", encoding="utf-8")
    (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    state = root / "state"
    with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as err:
        code = main(["--repo-root", str(root), "--state-dir", str(state), "init"])
    assert code == 0, err.getvalue()
    # Fold the WAL into the main file so a plain copy is the whole database.
    import sqlite3

    connection = sqlite3.connect(state / "state.db")
    try:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()
    return state / "state.db"


@pytest.fixture
def e2e_factory(
    tmp_path: Path, e2e_template_db: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str], E2EHarness]:
    installed = boundary.install(monkeypatch)

    def build(name: str = "run") -> E2EHarness:
        installed.reset(origin=tmp_path / name / "origin.git")
        return E2EHarness.create(
            tmp_path / name, template_db=e2e_template_db, fakes=installed
        )

    return build


@pytest.fixture
def e2e(e2e_factory: Callable[[str], E2EHarness]) -> E2EHarness:
    return e2e_factory("run")
