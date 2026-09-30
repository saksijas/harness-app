"""INFRA-296 correction 77c0baea packet 6.

``VerificationClassification.heavy_rss_gib``/``light_rss_gib`` used
``gt=0`` alone, which validated ``float("inf")``. That value then hit
``ClassificationBounds.from_policy`` (``int(float(classification.
heavy_rss_gib) * _GIB)``) and raised an unhandled ``OverflowError``,
disabling both ``command-permit run`` and ``command-permit report``.

The fix lives entirely in ``hermes_orchestrator.config``
(``VerificationClassification`` now declares ``allow_inf_nan=False`` on
both fields), so this module proves the composition at the
``ClassificationBounds.from_policy`` boundary: finite boundary values
built through the pydantic model convert cleanly to bytes, and a
non-finite value is now rejected as a typed ``pydantic.ValidationError``
at model construction -- before it can ever reach ``from_policy`` and
its byte conversion.

Caveat: this correction's sibling packets are concurrently editing
``src/hermes_orchestrator/command_permits.py``,
``src/hermes_orchestrator/cli.py``, ``tests/test_command_permits.py``
and ``tests/test_cli.py``. This packet owns only ``config.py``,
``test_config.py`` and this file, so the ``command-permit report`` CLI
path is deliberately NOT exercised here -- it depends on ``cli.py``,
which is under rework by a sibling child in this same correction. The
composition is instead driven at the ``ClassificationBounds.from_policy``
boundary, which is the exact point the original bug manifested
(``OverflowError`` during byte conversion) and is reachable without
touching any file outside this packet's ownership.
"""

from __future__ import annotations

import math
import sys
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path

import pytest
from pydantic import ValidationError

from hermes_orchestrator.command_permits import _GIB, ClassificationBounds
from hermes_orchestrator.config import _MAX_RSS_GIB, VerificationClassification


@pytest.mark.parametrize(
    ("light_rss_gib", "heavy_rss_gib"),
    [
        # Smallest sensible positive light bound, paired with a much
        # larger heavy bound -- exercises the low end of the byte
        # conversion without underflowing to zero bytes.
        (1e-6, 1e6),
        # Equal-scale bounds: heavy == light is a valid boundary (the
        # ordering validator only forbids heavy < light).
        (1.0, 1.0),
        # A "largest sensible" finite pair, well inside int range after
        # multiplying by _GIB, but far past the old defaults.
        (500.0, 1000.0),
        # The policy defaults themselves.
        (1.0, 2.0),
    ],
)
def test_from_policy_composes_finite_boundary_values(
    light_rss_gib: float, heavy_rss_gib: float
) -> None:
    classification = VerificationClassification.model_validate(
        {
            "light_rss_gib": light_rss_gib,
            "light_process_cap": 8,
            "heavy_rss_gib": heavy_rss_gib,
            "min_light_runs": 1,
        }
    )

    bounds = ClassificationBounds.from_policy(classification)

    assert bounds.light_rss_bytes == int(light_rss_gib * _GIB)
    assert bounds.heavy_rss_bytes == int(heavy_rss_gib * _GIB)
    assert bounds.light_process_cap == 8
    # Both bounds must be ordinary finite Python ints reachable by the
    # run/report code path -- no OverflowError, no float leaking through.
    assert isinstance(bounds.light_rss_bytes, int)
    assert isinstance(bounds.heavy_rss_bytes, int)


@pytest.mark.parametrize(
    "non_finite",
    [float("inf"), float("-inf"), float("nan")],
)
@pytest.mark.parametrize("field", ["light_rss_gib", "heavy_rss_gib"])
def test_non_finite_classification_never_reaches_from_policy(
    field: str, non_finite: float
) -> None:
    """The configuration boundary must refuse the non-finite value at
    model construction, so ``ClassificationBounds.from_policy`` (and its
    byte conversion) is never even called with it.

    Before this correction, ``VerificationClassification(heavy_rss_gib=
    float('inf'))`` validated successfully and the failure only
    surfaced later as an unhandled ``OverflowError`` inside
    ``from_policy``. Now the rejection happens here, as a typed
    ``pydantic.ValidationError``, before any conversion is attempted.
    """

    with pytest.raises(ValidationError):
        VerificationClassification.model_validate({field: non_finite})

    # Sanity check on the *old* failure mode: confirm that had the
    # non-finite value slipped through, from_policy would indeed have
    # overflowed converting it to bytes. This documents why finiteness
    # must be enforced before this point, without weakening the
    # assertion above (the model_validate call already raised).
    if math.isinf(non_finite):
        with pytest.raises(OverflowError):
            int(non_finite * _GIB)


# --- INFRA-296 correction 4e219aa4 packet 5: bound huge finite values -----
#
# ``allow_inf_nan=False`` (above) only rejects NaN and the two
# infinities. A huge but technically finite value -- ``1e300``,
# ``1e308`` -- still validated under that fix alone, and then
# overflowed this exact ``float(value) * _GIB`` conversion to ``inf``,
# where ``int(inf)`` raised the same unhandled ``OverflowError``.
# ``VerificationClassification`` now also declares ``le=_MAX_RSS_GIB``
# on both fields, closing that gap at the configuration boundary.


@pytest.mark.parametrize("huge_finite", [1e300, 1e308])
@pytest.mark.parametrize("field", ["light_rss_gib", "heavy_rss_gib"])
def test_huge_finite_classification_never_reaches_from_policy(
    field: str, huge_finite: float
) -> None:
    with pytest.raises(ValidationError):
        VerificationClassification.model_validate({field: huge_finite})

    # Sanity check on the *old* failure mode: confirm that had the huge
    # finite value slipped through, from_policy would indeed have
    # overflowed converting it to bytes.
    with pytest.raises(OverflowError):
        int(huge_finite * _GIB)


def test_maximum_boundary_value_composes_through_from_policy_without_overflow() -> (
    None
):
    """The accepted ceiling (``_MAX_RSS_GIB``) must convert cleanly
    through ``ClassificationBounds.from_policy`` -- the exact point the
    original bug manifested."""

    classification = VerificationClassification.model_validate(
        {
            "light_rss_gib": _MAX_RSS_GIB,
            "light_process_cap": 8,
            "heavy_rss_gib": _MAX_RSS_GIB,
            "min_light_runs": 1,
        }
    )

    bounds = ClassificationBounds.from_policy(classification)

    assert bounds.light_rss_bytes == _MAX_RSS_GIB * _GIB
    assert bounds.heavy_rss_bytes == _MAX_RSS_GIB * _GIB
    assert isinstance(bounds.light_rss_bytes, int)
    assert isinstance(bounds.heavy_rss_bytes, int)


def test_first_value_above_the_boundary_is_rejected() -> None:
    with pytest.raises(ValidationError):
        VerificationClassification.model_validate(
            {"light_rss_gib": _MAX_RSS_GIB + 1}
        )
    with pytest.raises(ValidationError):
        VerificationClassification.model_validate(
            {"heavy_rss_gib": _MAX_RSS_GIB + 1}
        )


# --- Real CLI composition at the accepted boundary -------------------------
#
# This packet owns only config.py/test_config.py/this file; cli.py,
# command_permits.py, tests/test_cli.py and tests/test_command_permits.py
# are under concurrent rework by a sibling packet of this same
# correction. Rather than edit or import from tests/test_cli.py (out of
# scope), the small amount of CLI-invocation scaffolding it uses is
# replicated here so this packet can independently prove that
# ``command-permit run``/``report`` complete, end to end, when the
# policy configures ``verification_classification`` at the accepted
# boundary values -- without ever touching a file this packet does not
# own.


@dataclass(frozen=True)
class _CliResult:
    exit_code: int
    stdout: str
    stderr: str


def _invoke_cli(arguments: list[str]) -> _CliResult:
    from hermes_orchestrator.cli import main

    stdout = StringIO()
    stderr = StringIO()
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = main(arguments)
    except SystemExit as error:
        exit_code = int(error.code)
    return _CliResult(exit_code, stdout.getvalue(), stderr.getvalue())


def _configured_repo_at_the_boundary(tmp_path: Path) -> tuple[Path, Path]:
    """The same minimal repo/config layout ``tests/conftest.py``'s
    ``configured_repo`` fixture builds, but with a
    ``verification_classification`` policy pinned at ``_MAX_RSS_GIB``
    (the accepted boundary this correction adds) rather than the
    fixture's untouched defaults."""

    config = tmp_path / "config"
    config.mkdir()
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {tmp_path}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text(
        "mode: observe\n"
        "max_unresolved_ci_merges: 2\n"
        "throughput:\n"
        "  verification_classification:\n"
        f"    light_rss_gib: {_MAX_RSS_GIB}\n"
        f"    heavy_rss_gib: {_MAX_RSS_GIB}\n",
        encoding="utf-8",
    )
    prompts = tmp_path / "prompts"
    prompts.mkdir(exist_ok=True)
    for name in ("claude-lead.md", "claude-harness.md", "codex-merger.md"):
        (prompts / name).write_text(f"# {name}\n", encoding="utf-8")
    return tmp_path, tmp_path / "state"


def test_command_permit_run_completes_at_the_boundary(tmp_path: Path) -> None:
    """``command-permit run`` composes ``ClassificationBounds.from_policy``
    from the policy on every invocation (cli.py, unmodified by this
    packet). Before this correction's ``le=_MAX_RSS_GIB`` bound, a
    policy this large would still have validated under ``allow_inf_nan=
    False`` alone and then raised ``OverflowError`` from inside that
    composition, failing this command closed."""

    repo_root, state_dir = _configured_repo_at_the_boundary(tmp_path)

    result = _invoke_cli(
        [
            "--repo-root",
            str(repo_root),
            "--state-dir",
            str(state_dir),
            "command-permit",
            "run",
            "--class",
            "typecheck",
            "--",
            sys.executable,
            "-c",
            "pass",
        ]
    )

    assert result.exit_code == 0, result.stderr


def test_command_permit_report_completes_at_the_boundary(tmp_path: Path) -> None:
    """``command-permit report`` composes the same
    ``ClassificationBounds.from_policy`` boundary to render its
    ``bounds`` section; it must complete rather than raise
    ``OverflowError`` when the policy sits at ``_MAX_RSS_GIB``."""

    repo_root, state_dir = _configured_repo_at_the_boundary(tmp_path)

    run_result = _invoke_cli(
        [
            "--repo-root",
            str(repo_root),
            "--state-dir",
            str(state_dir),
            "command-permit",
            "run",
            "--class",
            "typecheck",
            "--",
            sys.executable,
            "-c",
            "pass",
        ]
    )
    assert run_result.exit_code == 0, run_result.stderr

    report_result = _invoke_cli(
        [
            "--repo-root",
            str(repo_root),
            "--state-dir",
            str(state_dir),
            "command-permit",
            "report",
            "--json",
        ]
    )

    assert report_result.exit_code == 0, report_result.stderr
    assert '"light_rss_bytes"' in report_result.stdout
