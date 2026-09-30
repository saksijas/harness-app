from pathlib import Path

import pytest


@pytest.fixture
def configured_repo(tmp_path: Path) -> tuple[Path, Path]:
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
        "mode: observe\nmax_unresolved_ci_merges: 2\n",
        encoding="utf-8",
    )
    # INFRA-214: the lead launch path now fails closed on an
    # unresolvable prompt asset (a missing prompt must never reach
    # Claude as a bad argument), so a configured repo carries the
    # prompts a real checkout carries.
    prompts = tmp_path / "prompts"
    prompts.mkdir(exist_ok=True)
    for name in (
        "claude-lead.md",
        "claude-harness.md",
        "codex-merger.md",
        "claude-merger.md",
    ):
        (prompts / name).write_text(f"# {name}\n", encoding="utf-8")
    return tmp_path, tmp_path / "state"



@pytest.fixture(autouse=True)
def _no_live_kernel_pressure(monkeypatch: pytest.MonkeyPatch) -> None:
    """INFRA-477: the child-launch hold reads the kernel's memory-pressure
    level live when no daemon sample is fresh. No test may depend on the
    pressure of the host it runs on: the live read reports nothing unless
    a test injects a level."""

    from hermes_orchestrator import resources

    monkeypatch.setattr(resources, "live_os_memory_pressure", lambda: None)


@pytest.fixture(autouse=True)
def _no_live_launchd_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """INFRA-595: ``explain``/``board`` read launchd's own view of the
    daemon job (``launchctl print``) for the crash-loop block. No test may
    depend on this host's real daemon job -- this dev host runs the actual
    production ``hermes-orchestrator`` under launchd, so the unpatched call
    would read live production state and could flip test assertions on the
    ambient job status. The default reports nothing (a test of the block
    injects ``_daemon_launchd_status`` itself)."""

    from hermes_orchestrator import cli

    monkeypatch.setattr(cli, "_daemon_launchd_status", lambda: None)


@pytest.fixture(autouse=True)
def _fast_provider_acknowledgement(monkeypatch: pytest.MonkeyPatch) -> None:
    """INFRA-215: the two production compositions request a 10 x 2 s
    provider-acknowledgement window. Tests keep the attempt count (retry
    behaviour stays exercised) but inject a zero delay so no test sleeps."""

    from hermes_orchestrator import cli, runtime

    monkeypatch.setattr(cli, "ACKNOWLEDGE_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(runtime, "ACKNOWLEDGE_DELAY_SECONDS", 0.0)


@pytest.fixture(autouse=True)
def _no_real_github(monkeypatch: pytest.MonkeyPatch) -> None:
    """INFRA-403: no test may ever reach the real GitHub.

    The production merge flow routes the merge through the ``gh`` CLI when
    one is installed, and ``gh`` is authenticated on developer hosts. So:
    the composition finds no ``gh`` by default (a test of the selection
    patches ``resolve_gh_executable`` itself); a ``GhCliMergeTransport``
    built without an injected runner fails instead of spawning a process;
    and an httpx request that would leave this host fails instead of
    opening a socket (``httpx.MockTransport`` and loopback are untouched).
    """

    import httpx

    from hermes_orchestrator import gh_merge_transport, merge_flow

    def refuse_gh(*args: object, **kwargs: object) -> None:
        raise AssertionError(f"a test tried to run the real gh CLI: {args!r}")

    real_handle = httpx.HTTPTransport.handle_request

    def refuse_network(
        self: httpx.HTTPTransport, request: httpx.Request
    ) -> httpx.Response:
        if request.url.host not in ("127.0.0.1", "localhost", "::1"):
            raise AssertionError(
                f"a test tried a real network call: {request.method} {request.url}"
            )
        return real_handle(self, request)

    monkeypatch.setattr(merge_flow, "resolve_gh_executable", lambda base_env: None)
    monkeypatch.setattr(gh_merge_transport, "_spawn", refuse_gh)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse_network)


@pytest.fixture(autouse=True)
def _no_real_claude_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """INFRA-433: ``verify-account`` reads ``claude --version`` once per
    verification. No test may spawn the real client: the default reader
    answers nothing (a test of the read injects ``version_command``)."""

    from hermes_orchestrator import account_switch

    monkeypatch.setattr(
        account_switch, "_run_version_command", lambda argv, env: None
    )


#: INFRA-433 re-critique M4: executables no test may ever spawn for real.
_REAL_CREDENTIAL_EXECUTABLES = frozenset({"claude", "security"})


def _real_credential_executable(argv: object, env: object = None) -> str | None:
    """The refused executable name when ``argv`` would run the REAL
    ``claude`` or ``security`` -- a bare name found on ``PATH`` or any
    path outside the temporary directory. A fake ``claude`` a test
    writes under its own ``tmp_path`` is allowed."""

    import os
    import shlex
    import tempfile

    if isinstance(argv, (str, bytes, os.PathLike)):
        text = os.fsdecode(argv)
        try:
            parts = shlex.split(text)
        except ValueError:
            parts = text.split()
        first = parts[0] if parts else ""
    else:
        try:
            first = os.fsdecode(next(iter(argv)))  # type: ignore[call-overload]
        except (StopIteration, TypeError):
            return None
    name = os.path.basename(first)
    if name not in _REAL_CREDENTIAL_EXECUTABLES:
        return None
    if os.sep in first:
        resolved = first
    else:
        # Searched by hand: tests monkeypatch ``shutil.which`` itself.
        search = env if isinstance(env, dict) else os.environ
        resolved = next(
            (
                candidate
                for folder in str(search.get("PATH") or os.defpath).split(os.pathsep)
                if folder
                for candidate in (os.path.join(folder, first),)
                if os.path.isfile(candidate) and os.access(candidate, os.X_OK)
            ),
            "",
        )
        if not resolved:
            return None  # not found anywhere: the spawn cannot run it
    real = os.path.realpath(resolved)
    for root in {tempfile.gettempdir(), "/tmp", "/private/tmp"}:
        base = os.path.realpath(root)
        if real == base or real.startswith(base + os.sep):
            return None
    return name


@pytest.fixture(autouse=True)
def _no_real_claude_or_security_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    """INFRA-433 re-critique M4: no test may spend a real ``claude`` turn
    or add/delete a real keychain item, whatever it composes (a default
    ``ClaudePromptTurnIdentity()`` or ``SecurityCommandCredentialStore()``
    included). ``subprocess.run``/``Popen`` (which ``run``,
    ``check_output`` and asyncio's own subprocess transport all go
    through), ``asyncio.create_subprocess_exec`` and every ``os.exec*``
    refuse the real executables before anything is spawned."""

    import asyncio
    import asyncio.subprocess as asyncio_subprocess
    import os
    import subprocess

    def refuse(argv: object, env: object = None) -> None:
        name = _real_credential_executable(argv, env)
        if name is not None:
            raise AssertionError(
                f"a test tried to spawn the real {name!r} (INFRA-433 guard)"
            )

    real_popen = subprocess.Popen

    class GuardedPopen(real_popen):  # type: ignore[misc, valid-type]
        def __init__(self, args: object, *rest: object, **kwargs: object) -> None:
            refuse(kwargs.get("executable") or args, kwargs.get("env"))
            super().__init__(args, *rest, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(subprocess, "Popen", GuardedPopen)

    real_create = asyncio.create_subprocess_exec

    async def guarded_create(program: object, *args: object, **kwargs: object):
        refuse([program, *args], kwargs.get("env"))
        return await real_create(program, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", guarded_create)
    monkeypatch.setattr(asyncio_subprocess, "create_subprocess_exec", guarded_create)

    for exec_name in (
        "execv", "execve", "execvp", "execvpe", "execl", "execle", "execlp", "execlpe"
    ):
        real_exec = getattr(os, exec_name, None)
        if real_exec is None:
            continue

        def guarded_exec(
            file: object,
            *args: object,
            _real: object = real_exec,
            _name: str = exec_name,
        ) -> object:
            env = args[-1] if _name.endswith("e") and args else None
            refuse([file], env)
            return _real(file, *args)  # type: ignore[operator]

        monkeypatch.setattr(os, exec_name, guarded_exec)


@pytest.fixture(autouse=True)
def _seat_process_proven(monkeypatch: pytest.MonkeyPatch) -> None:
    """INFRA-255 correction 2ce744d2: every in-process test sidecar is
    the pytest process itself, whose real lineage names no seat session,
    so the hub's live seat-process proof would refuse every fake
    registration in the suite. Treat the peer as the seat by default;
    tests that exercise the proof inject an explicit ``seat_proof`` (the
    hub resolves this default at call time, so explicit always wins)
    or call ``seat_process_proof`` directly with a fake lineage reader.
    """

    from hermes_orchestrator import channel_hub

    monkeypatch.setattr(
        channel_hub, "_default_seat_proof", lambda peer_pid, session_id, anchor: True
    )


@pytest.fixture(autouse=True)
def _suite_wide_text_identity_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    """INFRA-371 correction 18656c91 (P0, the minted physical identity):
    ``WorktreeLeases.register``/``register_in`` and ``SubagentPackets.
    create``'s write-boundary default (:func:`hermes_orchestrator.
    graph_lifecycle.compute_worktree_identity`) now REFUSES typed
    (``WorktreeIdentityUnprovable``) for a path that does not exist at
    all, rather than falling back to any kind of identity for that
    case. Many suites across this whole tree register leases or plan
    packets against fake, never-materialized worktree paths (``/repo/
    demo-eng-9`` and similar) that predate this correction; without a
    seam every one of them would now raise at the write boundary
    instead of getting a stable, deterministic identity to assert on.

    This is the SAME ``_text_identity_seam`` pattern already applied
    locally in ``tests/test_worktrees.py``, ``tests/test_subagent_
    packets.py``, ``tests/test_packet_admission_graph.py``, ``tests/
    test_cells.py``, ``tests/test_execution_occupancy.py`` and ``tests/
    test_lead_children.py``, applied ONCE here for every other module
    in the suite rather than duplicated file by file (the codebase's
    own convention for a production behavior change that many
    pre-existing suites would otherwise need identical, repetitive
    per-module patching for -- see ``_fast_provider_acknowledgement``/
    ``_seat_process_proven`` above). A module with its OWN
    ``_text_identity_seam`` fixture of the same name shadows this one
    (no double-patching); a test that needs the REAL write-boundary
    behavior still opts out explicitly by constructing its own
    ``WorktreeLeases``/``SubagentPackets`` with an explicit
    ``worktree_identity=...`` override, which this monkeypatch of the
    module-level DEFAULT never touches."""

    from hermes_orchestrator import subagent_packets as subagent_packets_module
    from hermes_orchestrator import worktrees as worktrees_module
    from tests.test_project_work_graph import text_worktree_identity

    monkeypatch.setattr(
        worktrees_module, "compute_worktree_identity", text_worktree_identity
    )
    monkeypatch.setattr(
        subagent_packets_module, "compute_worktree_identity", text_worktree_identity
    )
