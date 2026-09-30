"""INFRA-582 slice 1: every CLI command anchors on ``paths.resolve``.

Each test drives the real entry point, ``cli.main``, with ``HOME`` set to
a temp dir that holds an installed launcher (``<state>/bin/hermes-
orchestrator``) whose ``PROJECT=`` line names a temp config root, and the
cwd an unrelated empty directory -- the reported failure mode, where
``Path.cwd()`` used to be taken as the config root.
"""

from __future__ import annotations

import argparse
import json
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator import account_switch, cli, paths
from hermes_orchestrator.config import load_settings
from hermes_orchestrator.hook_install import stable_launcher_path
from hermes_orchestrator.profiles import AccountRegistry, load_launch_profiles
from hermes_orchestrator.refusals import REFUSALS

_PATH_ENV = (
    "HARNESS_STATE_DIR",
    "HERMES_STATE_DIR",
    "HARNESS_CONFIG_ROOT",
    "HERMES_CONFIG_ROOT",
)


def _write_config_root(root: Path, *, alias: str) -> Path:
    """A config checkout: projects.yaml plus seat/account registries whose
    one canonical account alias is ``alias``."""

    config = root / "config"
    config.mkdir(parents=True)
    project_repo = root / "project-repo"
    project_repo.mkdir()
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  polysizer:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {project_repo}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/polysizer\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    seat_dir = root / f".claude-seat-{alias}"
    seat_dir.mkdir()
    stored = root / "canonical" / alias
    stored.mkdir(parents=True)
    (config / "profiles.yaml").write_text(
        f"profiles:\n  - {{alias: {alias}, config_dir: {seat_dir}}}\n",
        encoding="utf-8",
    )
    (config / "accounts.yaml").write_text(
        f"accounts:\n  - {{alias: {alias}, config_dir: {stored}}}\n",
        encoding="utf-8",
    )
    (config / "seats.yaml").write_text(
        f"enabled: true\nseat_root: {root / 'seats'}\n", encoding="utf-8"
    )
    return root


def _install_launcher(state_dir: Path, config_root: Path) -> Path:
    """The rendered-bootstrap shape ``_launcher_config_root`` reads."""

    launcher = stable_launcher_path(state_dir)
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text(
        "#!/bin/sh\n"
        f'PROJECT="{config_root}"\n'
        'exec uv run --project "$PROJECT" hermes-orchestrator "$@"\n',
        encoding="utf-8",
    )
    return launcher


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.state_dir = self.home / ".local" / "share" / "hermes-orchestrator"
        self.state_dir.mkdir(parents=True)
        self.config_root = _write_config_root(tmp_path / "config-root", alias="max-a")
        self.cwd = tmp_path / "unrelated-cwd"
        self.cwd.mkdir()


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    built = World(tmp_path)
    for name in _PATH_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(built.home))
    monkeypatch.chdir(built.cwd)
    return built


def _run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = cli.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


# -- the parser-leaf sweep ----------------------------------------------------


def _leaves(
    parser: argparse.ArgumentParser, path: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], argparse.ArgumentParser]]:
    subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not subs:
        yield path, parser
        return
    for action in subs:
        seen: set[int] = set()
        for name, child in action.choices.items():
            if id(child) in seen:  # an alias of a sibling
                continue
            seen.add(id(child))
            yield from _leaves(child, (*path, name))


_CANDIDATES = ("INFRA-1", "1", "0" * 40, "{}", "x")


def _value(action: argparse.Action) -> str:
    if action.choices is not None:
        return str(next(iter(action.choices)))
    convert = action.type
    for candidate in _CANDIDATES:
        if convert is None:
            return candidate
        try:
            convert(candidate)  # type: ignore[operator]
        except (argparse.ArgumentTypeError, TypeError, ValueError):
            continue
        return candidate
    raise AssertionError(f"no synthesized value parses for {action.dest}")


def _synthesized_argv(
    path: tuple[str, ...], leaf: argparse.ArgumentParser
) -> list[str]:
    """``path`` plus values for every required option and positional, and
    ``--json`` where the leaf takes it."""

    options: list[str] = []
    positionals: list[str] = []
    in_required_group: set[int] = set()
    for group in leaf._mutually_exclusive_groups:
        if group.required and group._group_actions:
            chosen = group._group_actions[0]
            in_required_group.add(id(chosen))
    for action in leaf._actions:
        if isinstance(action, argparse._HelpAction):
            continue
        if not action.option_strings:
            if action.nargs in (None, "+"):
                positionals.append(_value(action))
            elif isinstance(action.nargs, int):
                positionals.extend(_value(action) for _ in range(action.nargs))
            continue
        flag = action.option_strings[-1]
        wanted = action.required or id(action) in in_required_group
        if flag == "--json" and action.nargs == 0:
            wanted = True
        if not wanted:
            continue
        if action.nargs == 0:
            options.append(flag)
        else:
            options.append(f"{flag}={_value(action)}")
    return [*path, *options, *positionals]


class _Resolved(Exception):
    def __init__(self, resolved: paths.ResolvedPaths) -> None:
        super().__init__("resolved")
        self.resolved = resolved


#: Leaves that deliberately run before any path resolution: the INFRA-587
#: credential wrapper runs with ``--state-dir`` alone and never reads the
#: config root (its own test pins that it never refuses
#: ``config_root_unresolved``).
_BEFORE_RESOLUTION = {("seat-credential-exec",)}


def test_every_parser_leaf_resolves_to_the_launcher_root(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No leaf reaches dispatch with a cwd-derived or unresolved config
    root. Dispatch stops right after resolution: this sweep proves the
    anchor, never runs a command's effects (``claude-launch``,
    ``runtime-exec``, keychain and launchd commands among them)."""

    _install_launcher(world.state_dir, world.config_root)
    parser = cli._parser()
    monkeypatch.setattr(cli, "_parser", lambda: parser)
    real_resolve = paths.resolve_paths

    def stop_after_resolving(**kwargs: Any) -> paths.ResolvedPaths:
        resolved = real_resolve(**kwargs)
        # The one accessor every config-reading command goes through.
        resolved.require_config_root()
        raise _Resolved(resolved)

    monkeypatch.setattr(paths, "resolve_paths", stop_after_resolving)
    leaves = list(_leaves(parser))
    assert len(leaves) > 100
    failures: list[str] = []
    for path, leaf in leaves:
        if path in _BEFORE_RESOLUTION:
            continue
        argv = _synthesized_argv(path, leaf)
        try:
            code = cli.main(argv)
        except _Resolved as stopped:
            resolved = stopped.resolved
            if (
                resolved.config_root != Path(str(world.config_root))
                or resolved.config_root_source != "launcher"
                or resolved.state_dir != world.state_dir
            ):
                failures.append(f"{argv}: {resolved}")
            continue
        except SystemExit as error:
            failures.append(f"{argv}: argparse exit {error.code}")
            continue
        err = capsys.readouterr().err
        failures.append(f"{argv}: returned {code} before resolving: {err[-300:]}")
    capsys.readouterr()
    assert failures == []


def test_settings_loading_commands_run_from_an_unrelated_cwd(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Real dispatch, no stop: commands that load settings answer from the
    launcher's root, and any refusal they print is a registered code."""

    _install_launcher(world.state_dir, world.config_root)
    for argv in (
        ["init", "--json"],
        ["board", "--json"],
        ["stuck", "--json"],
        ["roles", "status", "--json"],
    ):
        code, out, err = _run(argv, capsys)
        assert "settings_load_refused" not in err, (argv, err)
        assert "config_root_unresolved" not in err, (argv, err)
        for stream in (out, err):
            for line in stream.splitlines():
                try:
                    document = json.loads(line)
                except ValueError:
                    continue
                refusal = (
                    document.get("refusal") if isinstance(document, dict) else None
                )
                if isinstance(refusal, dict):
                    assert refusal.get("code") in REFUSALS, (argv, refusal)
        assert code in (0, 1), (argv, code, err)
    # ``init`` created the state database where rules 1-3 put it.
    assert (world.state_dir / "state.db").is_file()


# -- env ----------------------------------------------------------------------


def test_env_reports_the_launcher_config_root(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    _install_launcher(world.state_dir, world.config_root)
    code, out, _err = _run(["env", "--json"], capsys)
    assert code == 0
    report = json.loads(out)
    assert report["config_root"] == str(world.config_root)
    assert report["state_dir"] == str(world.state_dir.resolve())
    assert report["launcher_exists"] is True


def test_env_answers_with_no_config_root_at_all(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """``env`` is the clear of ``config_root_unresolved``: it never refuses."""

    code, out, _err = _run(["env", "--json"], capsys)
    assert code == 0
    assert json.loads(out)["config_root"] is None


# -- the reported defect: account-switch resume ------------------------------


def _recording_factory(seen: list[Path]):
    """The production composition's configuration half, with no keychain,
    cmux or Claude process: the same ``load_settings`` + ``accounts.yaml``
    load under the FORWARDED ``--repo-root``, then the alias lookup that
    failed in the report."""

    def factory(args: argparse.Namespace) -> object:
        settings = load_settings(args.repo_root, args.state_dir)
        seen.append(settings.repo_root)
        registry = load_launch_profiles(
            settings.repo_root / "config" / "profiles.yaml"
        ).registry
        accounts = AccountRegistry.load_optional(
            settings.repo_root / "config" / "accounts.yaml", seats=registry
        )

        class Switch:
            async def resume(self, switch_id: str) -> object:
                accounts.get("canonical", "max-a")
                raise ValueError(f"unknown account switch {switch_id}")

        return Switch()

    return factory


def test_account_switch_resume_from_an_unrelated_cwd(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_launcher(world.state_dir, world.config_root)
    seen: list[Path] = []
    monkeypatch.setattr(account_switch, "_default_factory", _recording_factory(seen))

    code, out, err = _run(["account-switch", "resume", "--switch-id", "a" * 64], capsys)

    assert "unknown canonical account alias" not in out + err
    assert seen == [world.config_root.resolve()]
    receipt = json.loads(out)
    assert receipt["reason"] == "unknown_switch"
    assert code == 1


def test_account_switch_resume_detects_a_wrong_root(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Control: forwarded a root whose accounts.yaml lacks the alias, the
    same composition fails exactly as reported -- so the test above
    would catch the defect."""

    other = _write_config_root(tmp_path / "other-root", alias="max-z")
    seen: list[Path] = []
    monkeypatch.setattr(account_switch, "_default_factory", _recording_factory(seen))

    _code, out, err = _run(
        ["--repo-root", str(other), "account-switch", "resume", "--switch-id", "a"],
        capsys,
    )

    assert "unknown canonical account alias" in out + err


# -- precedence ---------------------------------------------------------------


def _loaded_config_root(
    capsys: pytest.CaptureFixture[str],
    before: list[str],
    after: tuple[str, ...] = (),
) -> Path:
    """The config root ``init --json`` handed ``load_settings`` (real
    dispatch; ``init`` writes only the temp state database)."""

    captured: list[Path] = []
    real = cli.load_settings

    def recording(repo_root: Path, state_dir: Path | None = None) -> Any:
        captured.append(Path(repo_root))
        return real(repo_root, state_dir)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cli, "load_settings", recording)
        cli.main([*before, "init", "--json", *after])
    # A second ``init`` on the default (live-shaped) state dir refuses
    # later, at Database.open; the root was already handed over by then.
    err = capsys.readouterr().err
    assert "config_root_unresolved" not in err, err
    assert len(captured) == 1, captured
    return captured[0]


def test_explicit_flag_beats_env_and_launcher(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_launcher(world.state_dir, world.config_root)
    env_root = _write_config_root(tmp_path / "env-root", alias="max-e")
    flag_root = _write_config_root(tmp_path / "flag-root", alias="max-f")
    monkeypatch.setenv("HARNESS_CONFIG_ROOT", str(env_root))

    assert _loaded_config_root(capsys, ["--repo-root", str(flag_root)]) == flag_root
    # ... and after the subcommand, too.
    assert _loaded_config_root(capsys, [], ("--repo-root", str(flag_root))) == flag_root


def test_env_beats_launcher_and_legacy_spelling_is_read(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _install_launcher(world.state_dir, world.config_root)
    env_root = _write_config_root(tmp_path / "env-root", alias="max-e")

    monkeypatch.setenv("HERMES_CONFIG_ROOT", str(env_root))
    assert _loaded_config_root(capsys, []) == env_root

    preferred = _write_config_root(tmp_path / "preferred-root", alias="max-p")
    monkeypatch.setenv("HARNESS_CONFIG_ROOT", str(preferred))
    assert _loaded_config_root(capsys, []) == preferred

    monkeypatch.delenv("HARNESS_CONFIG_ROOT")
    monkeypatch.delenv("HERMES_CONFIG_ROOT")
    assert _loaded_config_root(capsys, []) == world.config_root


def test_state_dir_flag_and_env_choose_the_launcher(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Rule 4 reads the launcher of the state dir rules 1-3 chose."""

    _install_launcher(world.state_dir, world.config_root)
    other_state = tmp_path / "other-state"
    other_root = _write_config_root(tmp_path / "other-root", alias="max-o")
    _install_launcher(other_state, other_root)

    assert _loaded_config_root(capsys, ["--state-dir", str(other_state)]) == other_root
    monkeypatch.setenv("HARNESS_STATE_DIR", str(other_state))
    assert _loaded_config_root(capsys, []) == other_root
    code, out, _err = _run(["env", "--json"], capsys)
    assert code == 0
    assert json.loads(out)["state_dir"] == str(other_state.resolve())


# -- rule 5 and the refusal ---------------------------------------------------


def test_no_launcher_uses_a_primary_config_checkout_cwd(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(world.config_root)
    assert _loaded_config_root(capsys, []) == world.config_root


def _assert_unresolved(code: int, err: str) -> None:
    assert code == cli.SETTINGS_LOAD_REFUSED_EXIT
    lines = err.strip().splitlines()
    assert len(lines) == 1, err
    refusal = json.loads(lines[0])
    assert refusal["code"] == "config_root_unresolved"
    assert refusal["code"] in REFUSALS
    assert refusal["clear"] == "hermes-orchestrator env"


def test_no_launcher_and_a_cwd_without_config_refuses(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _out, err = _run(["roles", "validate", "--json"], capsys)
    _assert_unresolved(code, err)
    assert "holds no config/projects.yaml" in err


def test_no_launcher_and_a_linked_worktree_cwd_refuses(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    primary = tmp_path / "primary"
    primary.mkdir()
    git = ["git", "-C", str(primary)]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    subprocess.run(
        [
            *git,
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "user.name=t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "root",
        ],
        check=True,
    )
    linked = tmp_path / "linked"
    subprocess.run([*git, "worktree", "add", "-q", str(linked)], check=True)
    _write_config_root(linked / "inner", alias="max-w")
    (linked / "config").mkdir()
    (linked / "config" / "projects.yaml").write_text(
        (linked / "inner" / "config" / "projects.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    assert (linked / ".git").is_file()
    monkeypatch.chdir(linked)

    code, _out, err = _run(["roles", "validate", "--json"], capsys)

    _assert_unresolved(code, err)
    assert "is a linked git worktree" in err


def test_resolve_reads_flags_before_and_after_the_subcommand(world: World) -> None:
    """The pre-argparse reader (INFRA-536 re-exec) spells the same rule."""

    _install_launcher(world.state_dir, world.config_root)
    before = paths.resolve(["--state-dir", "/s1", "board"], environ={})
    after = paths.resolve(["board", "--state-dir=/s2", "--repo-root", "/r"], environ={})
    after_dashdash = paths.resolve(["tool", "--", "--state-dir", "/s3"], environ={})
    assert before.state_dir == Path("/s1") and before.state_dir_source == "flag"
    assert after.state_dir == Path("/s2")
    assert after.config_root == Path("/r") and after.config_root_source == "flag"
    assert after_dashdash.state_dir == world.state_dir
    assert after_dashdash.config_root == world.config_root
