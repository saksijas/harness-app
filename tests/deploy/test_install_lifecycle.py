"""Install/serve-enable/uninstall/status plans stay fail-closed and fake-driven."""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import shlex
import subprocess
from pathlib import Path, PurePosixPath

import pytest

from hermes_orchestrator import cli
from hermes_orchestrator.deploy import lifecycle
from hermes_orchestrator.deploy.launchd import (
    HARNESS_FILENAME,
    PHOTON_LABEL,
    UnsafeServiceSpec,
    photon_inventory,
    render_harness,
    render_plist,
    standard_inventory,
)
from hermes_orchestrator.deploy.lifecycle import (
    ExecutionReport,
    RunResult,
    execute_plan,
    plan_install,
    plan_status,
    plan_uninstall,
    render_artifacts,
)
from hermes_orchestrator.deploy.tailscale import (
    funnel_status_argv,
    serve_enable_argv,
    serve_reset_argv,
    serve_status_argv,
)

BINARY = PurePosixPath("/opt/hermes/bin/hermes-orchestrator")
CONFIG_REPO = PurePosixPath("/opt/hermes/config")
STATE_DIR = PurePosixPath("/opt/hermes/state")
LOG_DIR = PurePosixPath("/opt/hermes/logs")
RENDERED = PurePosixPath("/opt/hermes/rendered")
AGENTS_DIR = PurePosixPath("/opt/hermes/launch-agents")
UID = 501
LABELS = (
    "com.josystem.hermes-orchestrator",
    "com.josystem.hermes-operations",
)
ABSENT_SERVE = "null"
ACTIVE_SERVE = json.dumps(
    {
        "Web": {
            "host.tailnet.ts.net:443": {
                "Handlers": {"/": {"Proxy": "http://127.0.0.1:8787"}}
            }
        },
        "AllowFunnel": {"host.tailnet.ts.net:443": False},
    }
)
FUNNEL_SERVE = json.dumps({"AllowFunnel": {"host.tailnet.ts.net:443": True}})
FOREIGN_SERVE = json.dumps(
    {
        "Web": {
            "host.tailnet.ts.net:443": {
                "Handlers": {"/": {"Proxy": "http://127.0.0.1:8787"}}
            },
            "host.tailnet.ts.net:8443": {
                "Handlers": {"/": {"Proxy": "http://127.0.0.1:9999"}}
            },
        }
    }
)
FORBIDDEN_ARTIFACT_TERMS = (
    "token",
    "password",
    "api_key",
    "secret",
    "keychain",
    "signing",
)

# plan_install layout: 2 entrypoint probes, 2 plutil probes, 2 plist-absent
# probes, 2 label-absent probes, serve pre, funnel, then install/bootstrap
# per service in dependency order.
INSTALL_MUTATE_INDICES = (10, 11, 12, 13)

# INFRA-341: a writable-in-tests target distinct from BINARY/AGENTS_DIR so
# harness-launcher probes never collide with the bootstrap's own scripted
# shasum calls on the same argv.
HARNESS_TARGET = PurePosixPath("/Users/you/.local/bin/harness")
HARNESS_IDENTITY = "b" * 64


def _inventory():
    return standard_inventory(
        binary=BINARY,
        config_repo=CONFIG_REPO,
        state_dir=STATE_DIR,
        log_dir=LOG_DIR,
    )


def _install_plan():
    return plan_install(
        _inventory(),
        rendered_dir=RENDERED,
        launch_agents_dir=AGENTS_DIR,
        uid=UID,
        console_port=8787,
    )


def _serve_plan():
    return lifecycle.plan_serve_enable(console_port=8787)


class FakeRunner:
    """Records every argv; replays scripted results, defaulting to success."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.scripts: dict[tuple[str, ...], list[RunResult]] = {}

    def script(self, argv: tuple[str, ...], *results: RunResult) -> None:
        self.scripts.setdefault(argv, []).extend(results)

    def run(self, argv, *, timeout: float) -> RunResult:
        assert timeout > 0
        call = tuple(argv)
        self.calls.append(call)
        queued = self.scripts.get(call)
        if queued:
            return queued.pop(0)
        return RunResult(returncode=0, stdout="", stderr="")


class PoisonedRunner:
    """Fails the test if any command is ever executed."""

    def run(self, argv, *, timeout: float) -> RunResult:
        raise AssertionError(f"live runner invoked: {argv!r}")


class FilesystemRunner:
    """Models cp/rm/test/launchctl against a real tmp filesystem in Python.

    No subprocess is ever spawned: file commands act on real tmp paths and
    launchctl acts on an internal loaded-labels set. ``partial_cp_dst``
    injects a cp that writes half the bytes then fails; ``fail_bootstrap``
    injects a bootstrap that loads the label then fails.

    ``loaded_paths`` maps a loaded label to the plist path it was
    bootstrapped from, mirrored in ``launchctl print`` output. A label in
    ``loaded_labels`` without a path models an operator-managed job: it
    prints a foreign backing path.
    """

    def __init__(
        self,
        *,
        loaded_labels: set[str] | None = None,
        loaded_paths: dict[str, str] | None = None,
        partial_cp_dst: str | None = None,
        fail_bootstrap: str | None = None,
    ) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.loaded_paths: dict[str, str] = dict(loaded_paths or {})
        self.loaded: set[str] = set(loaded_labels or ()) | set(self.loaded_paths)
        self.partial_cp_dst = partial_cp_dst
        self.fail_bootstrap = fail_bootstrap
        self.scripts: dict[tuple[str, ...], list[RunResult]] = {}
        self.on_call = None

    def script(self, argv: tuple[str, ...], *results: RunResult) -> None:
        self.scripts.setdefault(argv, []).extend(results)

    def run(self, argv, *, timeout: float) -> RunResult:
        assert timeout > 0
        call = tuple(argv)
        self.calls.append(call)
        if self.on_call is not None:
            self.on_call(call)
        queued = self.scripts.get(call)
        if queued:
            return queued.pop(0)
        if call[0] == "test" and call[1] == "-e":
            exists = Path(call[2]).exists()
            return RunResult(returncode=0 if exists else 1, stdout="", stderr="")
        if call[0] == "cp":
            data = Path(call[1]).read_bytes()
            if call[2] == self.partial_cp_dst:
                Path(call[2]).write_bytes(data[: len(data) // 2])
                return RunResult(returncode=1, stdout="", stderr="short write")
            Path(call[2]).write_bytes(data)
            return RunResult(returncode=0, stdout="", stderr="")
        if call[0] == "rm":
            force = "-f" in call[1:]
            target = Path(call[-1])
            if not target.exists():
                if force:
                    return RunResult(returncode=0, stdout="", stderr="")
                return RunResult(
                    returncode=1, stdout="", stderr="No such file or directory"
                )
            target.unlink()
            return RunResult(returncode=0, stdout="", stderr="")
        if call == ("true",):
            return RunResult(returncode=0, stdout="", stderr="")
        if call == ("false",):
            return RunResult(returncode=1, stdout="", stderr="")
        if call[0] == "launchctl" and call[1] == "print":
            label = call[2].rsplit("/", 1)[-1]
            if label not in self.loaded:
                return RunResult(returncode=113, stdout="", stderr="")
            path = self.loaded_paths.get(
                label, f"/Library/OperatorManaged/{label}.plist"
            )
            return RunResult(
                returncode=0,
                stdout=f"state = running\n\tpath = {path}\n",
                stderr="",
            )
        if call[0] == "launchctl" and call[1] == "bootstrap":
            label = Path(call[3]).stem
            self.loaded.add(label)
            self.loaded_paths[label] = call[3]
            if label == self.fail_bootstrap:
                return RunResult(returncode=1, stdout="", stderr="denied")
            return RunResult(returncode=0, stdout="", stderr="")
        if call[0] == "launchctl" and call[1] == "bootout":
            label = call[2].rsplit("/", 1)[-1]
            self.loaded.discard(label)
            self.loaded_paths.pop(label, None)
            return RunResult(returncode=0, stdout="", stderr="")
        if call[:3] == ("shasum", "-a", "256"):
            target = Path(call[3])
            if not target.exists():
                return RunResult(
                    returncode=1, stdout="", stderr="No such file or directory"
                )
            digest = hashlib.sha256(target.read_bytes()).hexdigest()
            return RunResult(returncode=0, stdout=f"{digest}  {target}\n", stderr="")
        raise AssertionError(f"unhandled argv: {call!r}")


def _happy_install_runner() -> FakeRunner:
    runner = FakeRunner()
    runner.script(
        serve_status_argv(),
        RunResult(returncode=0, stdout=ABSENT_SERVE, stderr=""),
    )
    runner.script(
        funnel_status_argv(),
        RunResult(returncode=0, stdout="No serve config", stderr=""),
    )
    # The unscripted FakeRunner default of rc=0 means "exists"/"loaded" for
    # the absence probes, so the happy path scripts both as absent.
    for label in LABELS:
        runner.script(
            ("test", "-e", str(AGENTS_DIR / f"{label}.plist")),
            RunResult(returncode=1, stdout="", stderr=""),
        )
        runner.script(
            ("launchctl", "print", f"gui/{UID}/{label}"),
            RunResult(returncode=113, stdout="", stderr="not found"),
        )
    # The bootstrap target is absent on a clean install.
    runner.script(
        ("shasum", "-a", "256", str(BINARY)),
        RunResult(returncode=1, stdout="", stderr="No such file"),
    )
    # The CLI always computes a harness target (BINARY.parent / "harness")
    # and includes it in every real install/uninstall/status plan
    # (INFRA-341); absent on a clean install exactly like the bootstrap.
    runner.script(
        ("shasum", "-a", "256", str(BINARY.parent / HARNESS_FILENAME)),
        RunResult(returncode=1, stdout="", stderr="No such file"),
    )
    return runner


def _happy_serve_runner() -> FakeRunner:
    runner = FakeRunner()
    runner.script(
        serve_status_argv(),
        RunResult(returncode=0, stdout=ABSENT_SERVE, stderr=""),
        RunResult(returncode=0, stdout=ACTIVE_SERVE, stderr=""),
    )
    runner.script(
        funnel_status_argv(),
        RunResult(returncode=0, stdout="No serve config", stderr=""),
    )
    return runner


def _mutate_calls(runner: FakeRunner) -> list[tuple[str, ...]]:
    mutates = [
        call
        for call in runner.calls
        if call[0] in {"cp", "rm"}
        or (call[0] == "launchctl" and call[1] in {"bootstrap", "bootout"})
    ]
    if serve_enable_argv(8787) in runner.calls:
        mutates.append(serve_enable_argv(8787))
    if serve_reset_argv() in runner.calls:
        mutates.append(serve_reset_argv())
    return mutates


def test_install_plan_is_pinned_unchanged() -> None:
    """Regression pin: plan_install's exact structure (including the
    ``guarded_by=None``, ``journal_identity=None``, and now
    ``derived_resources`` every step carries) must never shift while
    plan_uninstall's ordering and identity classification are corrected.
    The digest below was recomputed for INFRA-235's ``derived_resources``
    field addition to ``CommandStep`` (each ``mutate_bootstrap`` step now
    names its service's two log paths as durable ownership evidence),
    which changes every step's repr even though plan_install's own
    argv/kind/code content is byte-identical.
    """
    digest = hashlib.sha256(repr(_install_plan()).encode()).hexdigest()
    assert digest == "aff794a6951485f6ea4f0377c5f29b47bb2e4435f501d423c6729155c0c3dea9"


def test_install_plan_codes_probe_before_mutate() -> None:
    steps = _install_plan()
    assert [step.code for step in steps] == [
        "probe_entrypoint",
        "probe_entrypoint",
        "probe_plutil_lint",
        "probe_plutil_lint",
        "probe_plist_absent",
        "probe_plist_absent",
        "probe_label_absent",
        "probe_label_absent",
        "probe_serve_state_pre",
        "probe_funnel_state",
        "mutate_install_plist",
        "mutate_bootstrap",
        "mutate_install_plist",
        "mutate_bootstrap",
    ]
    kinds = [step.kind for step in steps]
    first_mutate = kinds.index("mutate")
    assert all(kind == "probe" for kind in kinds[:first_mutate])
    assert [index for index, kind in enumerate(kinds) if kind == "mutate"] == list(
        INSTALL_MUTATE_INDICES
    )


def test_install_plan_argv_details_and_compensations() -> None:
    steps = _install_plan()
    probes = [step for step in steps if step.code == "probe_entrypoint"]
    assert [step.argv for step in probes] == [
        (str(BINARY), "runtime-exec", "--help"),
        (str(BINARY), "serve-console", "--help"),
    ]
    lints = [step.argv for step in steps if step.code == "probe_plutil_lint"]
    assert lints == [
        ("plutil", "-lint", str(RENDERED / f"{label}.plist")) for label in LABELS
    ]
    absences = [step.argv for step in steps if step.code == "probe_plist_absent"]
    assert absences == [
        ("test", "-e", str(AGENTS_DIR / f"{label}.plist")) for label in LABELS
    ]
    loaded = [step.argv for step in steps if step.code == "probe_label_absent"]
    assert loaded == [("launchctl", "print", f"gui/{UID}/{label}") for label in LABELS]
    for step in steps:
        if step.kind == "probe":
            assert step.compensation_argv is None
            assert step.compensation_code is None
            assert step.reconcile_argv is None
            assert step.reconcile_code is None
            assert step.resource is None
    installs = [step for step in steps if step.code == "mutate_install_plist"]
    assert [step.argv for step in installs] == [
        ("cp", str(RENDERED / f"{label}.plist"), str(AGENTS_DIR / f"{label}.plist"))
        for label in LABELS
    ]
    assert [step.compensation_argv for step in installs] == [
        ("rm", str(AGENTS_DIR / f"{label}.plist")) for label in LABELS
    ]
    assert all(step.compensation_code == "compensate_remove_plist" for step in installs)
    assert [step.reconcile_argv for step in installs] == [
        ("test", "-e", str(AGENTS_DIR / f"{label}.plist")) for label in LABELS
    ]
    assert all(step.reconcile_code == "reconcile_install_plist" for step in installs)
    assert [step.resource for step in installs] == [
        str(AGENTS_DIR / f"{label}.plist") for label in LABELS
    ]
    bootstraps = [step for step in steps if step.code == "mutate_bootstrap"]
    assert [step.argv for step in bootstraps] == [
        (
            "launchctl",
            "bootstrap",
            f"gui/{UID}",
            str(AGENTS_DIR / f"{label}.plist"),
        )
        for label in LABELS
    ]
    assert [step.compensation_argv for step in bootstraps] == [
        ("launchctl", "bootout", f"gui/{UID}/{label}") for label in LABELS
    ]
    assert all(step.compensation_code == "compensate_bootout" for step in bootstraps)
    assert [step.reconcile_argv for step in bootstraps] == [
        ("launchctl", "print", f"gui/{UID}/{label}") for label in LABELS
    ]
    assert all(step.reconcile_code == "reconcile_bootstrap" for step in bootstraps)
    assert [step.resource for step in bootstraps] == [
        f"gui/{UID}/{label}" for label in LABELS
    ]


def test_install_plan_has_no_serve_mutation() -> None:
    codes = {step.code for step in _install_plan()}
    assert "mutate_serve_enable" not in codes
    assert "probe_serve_state_post" not in codes


def test_install_plan_with_suffixed_inventory_targets_suffixed_resources_only() -> None:
    suffixed_labels = tuple(f"{label}-proof" for label in LABELS)
    inventory = standard_inventory(
        binary=BINARY,
        config_repo=CONFIG_REPO,
        state_dir=STATE_DIR,
        log_dir=LOG_DIR,
        label_suffix="-proof",
    )
    steps = plan_install(
        inventory,
        rendered_dir=RENDERED,
        launch_agents_dir=AGENTS_DIR,
        uid=UID,
        console_port=8787,
    )
    plist_names = [f"{label}.plist" for label in suffixed_labels]
    loaded = [step.argv for step in steps if step.code == "probe_label_absent"]
    assert loaded == [
        ("launchctl", "print", f"gui/{UID}/{label}") for label in suffixed_labels
    ]
    absences = [step.argv for step in steps if step.code == "probe_plist_absent"]
    assert absences == [("test", "-e", str(AGENTS_DIR / name)) for name in plist_names]
    installs = [step for step in steps if step.code == "mutate_install_plist"]
    assert [step.resource for step in installs] == [
        str(AGENTS_DIR / name) for name in plist_names
    ]
    bootstraps = [step for step in steps if step.code == "mutate_bootstrap"]
    assert [step.resource for step in bootstraps] == [
        f"gui/{UID}/{label}" for label in suffixed_labels
    ]
    # The original unsuffixed labels/plist names never appear anywhere in
    # the plan: this attempt probes and mutates the suffixed fleet only.
    for step in steps:
        for token in step.argv:
            for original_label in LABELS:
                assert token != original_label
                assert f"{original_label}.plist" not in token


def test_serve_enable_plan_shape() -> None:
    steps = _serve_plan()
    assert [step.code for step in steps] == [
        "probe_serve_state_pre",
        "probe_funnel_state",
        "mutate_serve_enable",
        "probe_serve_state_post",
    ]
    assert [step.kind for step in steps] == ["probe", "probe", "mutate", "probe"]
    assert steps[0].argv == serve_status_argv()
    assert steps[1].argv == funnel_status_argv()
    assert steps[2].argv == serve_enable_argv(8787)
    assert steps[2].compensation_argv == serve_reset_argv()
    assert steps[2].compensation_code == "compensate_serve_reset"
    assert steps[3].argv == serve_status_argv()


def _uninstall_plan(**overrides):
    kwargs = dict(
        launch_agents_dir=AGENTS_DIR,
        uid=UID,
        console_port=8787,
        rendered_dir=RENDERED,
    )
    kwargs.update(overrides)
    return plan_uninstall(_inventory(), **kwargs)


def test_uninstall_plan_probes_all_precede_serve_reset_mutation() -> None:
    steps = _uninstall_plan()
    assert [step.code for step in steps] == [
        "probe_plist_exists",
        "probe_plist_identity",
        "probe_label_state",
        "probe_log_exists",
        "probe_log_exists",
        "probe_plist_exists",
        "probe_plist_identity",
        "probe_label_state",
        "probe_log_exists",
        "probe_log_exists",
        "mutate_serve_reset",
        "mutate_bootout",
        "mutate_remove_plist",
        "mutate_remove_log",
        "mutate_remove_log",
        "mutate_bootout",
        "mutate_remove_plist",
        "mutate_remove_log",
        "mutate_remove_log",
        "mutate_remove_journal",
    ]
    kinds = [step.kind for step in steps]
    first_mutate = kinds.index("mutate")
    assert all(kind == "probe" for kind in kinds[:first_mutate])
    # manage_serve defaults True: mutate_serve_reset is the first mutation,
    # placed after every probe.
    assert steps[first_mutate].code == "mutate_serve_reset"
    assert steps[first_mutate].argv == serve_reset_argv()
    label_probes = [step for step in steps if step.code == "probe_label_state"]
    assert [step.argv for step in label_probes] == [
        ("launchctl", "print", f"gui/{UID}/{label}") for label in reversed(LABELS)
    ]
    # guarded_by pairs each bootout with its own label-ownership probe by
    # the same resource, and no journal evidence was passed in this
    # plan-shape helper: journal_identity is unset (missing evidence).
    assert all(step.journal_identity is None for step in label_probes)
    bootouts = [step for step in steps if step.code == "mutate_bootout"]
    assert [step.argv for step in bootouts] == [
        ("launchctl", "bootout", f"gui/{UID}/{label}") for label in reversed(LABELS)
    ]
    assert [step.guarded_by for step in bootouts] == ["probe_label_state"] * 2
    assert [step.resource for step in bootouts] == [
        step.resource for step in label_probes
    ]
    removals = [step.argv for step in steps if step.code == "mutate_remove_plist"]
    assert removals == [
        ("rm", "-f", str(AGENTS_DIR / f"{label}.plist")) for label in reversed(LABELS)
    ]
    identities = [
        step.identity for step in steps if step.code == "probe_plist_identity"
    ]
    assert identities == [
        hashlib.sha256(render_plist(spec)).hexdigest()
        for spec in reversed(_inventory())
    ]
    # Missing journal evidence for a present bootstrap or plist: neither
    # the plist's nor the log's identity probe has any journal claim to
    # compare against.
    assert all(
        step.journal_identity is None
        for step in steps
        if step.code in {"probe_plist_identity", "probe_log_exists"}
    )
    log_probes = [step for step in steps if step.code == "probe_log_exists"]
    assert [step.argv for step in log_probes] == [
        ("test", "-e", str(log_path))
        for spec in reversed(_inventory())
        for log_path in spec.log_paths
    ]
    # Each log's identity is its own service's plist identity (two log
    # probes per service, matching identities' one-per-service order), the
    # value its journal ownership entry must match.
    assert [step.identity for step in log_probes] == [
        identity for identity in identities for _ in range(2)
    ]
    log_removals = [step for step in steps if step.code == "mutate_remove_log"]
    assert [step.resource for step in log_removals] == [
        str(log_path) for spec in reversed(_inventory()) for log_path in spec.log_paths
    ]
    assert [step.guarded_by for step in log_removals] == ["probe_log_exists"] * 4
    journal_step = steps[-1]
    assert journal_step.argv == (
        "rm",
        "-f",
        str(RENDERED / "install-journal.json"),
    )
    # No bootstrap_target: this plan never touches any bootstrap file.
    assert all("bootstrap" not in step.code for step in steps)


def test_status_plan_is_read_only() -> None:
    steps = plan_status(_inventory(), uid=UID, console_port=8787)
    assert all(step.kind == "probe" for step in steps)
    assert [step.code for step in steps] == [
        "probe_service_status",
        "probe_service_status",
        "probe_log_absent",
        "probe_log_absent",
        "probe_log_absent",
        "probe_log_absent",
        "probe_serve_state_pre",
        "probe_funnel_state",
    ]
    prints = [step.argv for step in steps if step.code == "probe_service_status"]
    assert prints == [("launchctl", "print", f"gui/{UID}/{label}") for label in LABELS]
    log_probes = [step.argv for step in steps if step.code == "probe_log_absent"]
    assert log_probes == [
        ("test", "-e", str(log_path))
        for spec in _inventory()
        for log_path in spec.log_paths
    ]
    # bootstrap_target/rendered_dir omitted: neither informational probe
    # appears at all.
    assert "probe_bootstrap_absent" not in {step.code for step in steps}
    assert "probe_journal_absent" not in {step.code for step in steps}


def test_status_plan_with_bootstrap_and_rendered_dir_probes_absence() -> None:
    steps = plan_status(
        _inventory(),
        uid=UID,
        console_port=8787,
        bootstrap_target=BINARY,
        rendered_dir=RENDERED,
    )
    assert [step.code for step in steps] == [
        "probe_service_status",
        "probe_service_status",
        "probe_bootstrap_absent",
        "probe_log_absent",
        "probe_log_absent",
        "probe_log_absent",
        "probe_log_absent",
        "probe_journal_absent",
        "probe_serve_state_pre",
        "probe_funnel_state",
    ]
    bootstrap_step = next(
        step for step in steps if step.code == "probe_bootstrap_absent"
    )
    assert bootstrap_step.argv == ("shasum", "-a", "256", str(BINARY))
    journal_step = next(step for step in steps if step.code == "probe_journal_absent")
    assert journal_step.argv == (
        "test",
        "-e",
        str(RENDERED / "install-journal.json"),
    )


def test_manage_serve_default_true_plans_are_byte_identical_to_omitted() -> None:
    inventory = _inventory()
    install_kwargs = dict(
        rendered_dir=RENDERED,
        launch_agents_dir=AGENTS_DIR,
        uid=UID,
        console_port=8787,
    )
    assert plan_install(inventory, **install_kwargs) == plan_install(
        inventory, manage_serve=True, **install_kwargs
    )
    uninstall_kwargs = dict(
        launch_agents_dir=AGENTS_DIR,
        uid=UID,
        console_port=8787,
        rendered_dir=RENDERED,
    )
    assert plan_uninstall(inventory, **uninstall_kwargs) == plan_uninstall(
        inventory, manage_serve=True, **uninstall_kwargs
    )
    assert plan_status(inventory, uid=UID, console_port=8787) == plan_status(
        inventory, uid=UID, console_port=8787, manage_serve=True
    )


def test_manage_serve_false_install_plan_never_touches_tailscale() -> None:
    steps = plan_install(
        _inventory(),
        rendered_dir=RENDERED,
        launch_agents_dir=AGENTS_DIR,
        uid=UID,
        console_port=8787,
        manage_serve=False,
    )
    codes = {step.code for step in steps}
    assert "probe_serve_state_pre" not in codes
    assert "probe_funnel_state" not in codes
    assert all(step.argv[0] != "tailscale" for step in steps)
    # Every other probe, including the bootstrap-state check, is unaffected.
    assert "probe_entrypoint" in codes
    assert "probe_plutil_lint" in codes
    assert "probe_plist_absent" in codes
    assert "probe_label_absent" in codes
    assert [step.code for step in steps if step.kind == "mutate"] == [
        "mutate_install_plist",
        "mutate_bootstrap",
        "mutate_install_plist",
        "mutate_bootstrap",
    ]


def test_manage_serve_false_uninstall_plan_has_no_serve_reset() -> None:
    steps = _uninstall_plan(manage_serve=False)
    assert [step.code for step in steps] == [
        "probe_plist_exists",
        "probe_plist_identity",
        "probe_label_state",
        "probe_log_exists",
        "probe_log_exists",
        "probe_plist_exists",
        "probe_plist_identity",
        "probe_label_state",
        "probe_log_exists",
        "probe_log_exists",
        "mutate_bootout",
        "mutate_remove_plist",
        "mutate_remove_log",
        "mutate_remove_log",
        "mutate_bootout",
        "mutate_remove_plist",
        "mutate_remove_log",
        "mutate_remove_log",
        "mutate_remove_journal",
    ]
    assert all(step.argv[0] != "tailscale" for step in steps)
    bootouts = [step.argv for step in steps if step.code == "mutate_bootout"]
    assert bootouts == [
        ("launchctl", "bootout", f"gui/{UID}/{label}") for label in reversed(LABELS)
    ]


def test_manage_serve_false_status_plan_never_touches_tailscale() -> None:
    steps = plan_status(_inventory(), uid=UID, console_port=8787, manage_serve=False)
    assert [step.code for step in steps] == [
        "probe_service_status",
        "probe_service_status",
        "probe_log_absent",
        "probe_log_absent",
        "probe_log_absent",
        "probe_log_absent",
    ]
    assert all(step.argv[0] != "tailscale" for step in steps)


def test_manage_serve_false_execute_install_records_no_tailscale_call(
    tmp_path: Path,
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    runner = _fs_runner(rendered)
    steps = plan_install(
        _inventory(),
        rendered_dir=PurePosixPath(rendered),
        launch_agents_dir=PurePosixPath(agents),
        uid=UID,
        console_port=8787,
        manage_serve=False,
    )
    report = execute_plan(steps, runner, console_port=8787)
    assert report.completed is True
    assert all(call[0] != "tailscale" for call in runner.calls)


def test_execute_stops_on_entrypoint_probe_failure_without_mutation() -> None:
    runner = _happy_install_runner()
    runner.script(
        (str(BINARY), "serve-console", "--help"),
        RunResult(returncode=2, stdout="", stderr="unknown command"),
    )
    report = execute_plan(_install_plan(), runner, console_port=8787)
    assert isinstance(report, ExecutionReport)
    assert report.completed is False
    assert report.refusal_code == "probe_entrypoint"
    assert _mutate_calls(runner) == []
    assert report.compensations == ()
    assert report.residual_codes == ()


def test_execute_stops_on_plutil_failure_without_mutation() -> None:
    runner = _happy_install_runner()
    runner.script(
        ("plutil", "-lint", str(RENDERED / f"{LABELS[0]}.plist")),
        RunResult(returncode=1, stdout="", stderr="broken"),
    )
    report = execute_plan(_install_plan(), runner, console_port=8787)
    assert report.completed is False
    assert report.refusal_code == "probe_plutil_lint"
    assert _mutate_calls(runner) == []
    assert report.compensations == ()


def test_execute_stops_when_serve_state_unavailable() -> None:
    runner = _happy_install_runner()
    runner.scripts[serve_status_argv()] = [
        RunResult(returncode=1, stdout="", stderr="tailscaled not running")
    ]
    report = execute_plan(_install_plan(), runner, console_port=8787)
    assert report.completed is False
    assert report.refusal_code == "serve_state_unavailable"
    assert _mutate_calls(runner) == []
    assert report.compensations == ()


def test_execute_stops_when_funnel_enabled() -> None:
    runner = _happy_install_runner()
    runner.scripts[serve_status_argv()] = [
        RunResult(returncode=0, stdout=FUNNEL_SERVE, stderr="")
    ]
    report = execute_plan(_install_plan(), runner, console_port=8787)
    assert report.completed is False
    assert report.refusal_code == "funnel_enabled"
    assert _mutate_calls(runner) == []
    assert report.compensations == ()


def test_execute_stops_when_funnel_state_uncertain() -> None:
    runner = _happy_install_runner()
    runner.scripts[funnel_status_argv()] = [
        RunResult(returncode=0, stdout="# Funnel on:\nhttps://x", stderr="")
    ]
    report = execute_plan(_install_plan(), runner, console_port=8787)
    assert report.completed is False
    assert report.refusal_code == "funnel_state_uncertain"
    assert _mutate_calls(runner) == []
    assert report.compensations == ()


@pytest.mark.parametrize("fail_index", INSTALL_MUTATE_INDICES)
def test_install_mutate_failure_compensates_in_exact_reverse_order(
    fail_index: int,
) -> None:
    plan = _install_plan()
    fail_step = plan[fail_index]
    assert fail_step.kind == "mutate"
    runner = _happy_install_runner()
    runner.script(fail_step.argv, RunResult(returncode=1, stdout="", stderr="denied"))
    report = execute_plan(plan, runner, console_port=8787)
    # The reconcile probe is unscripted (rc=0), so the failed mutation is
    # deemed partially applied and its own compensation runs first.
    rolled_back = [
        fail_step,
        *reversed([step for step in plan[:fail_index] if step.kind == "mutate"]),
    ]
    assert runner.calls == (
        [step.argv for step in plan[: fail_index + 1]]
        + [fail_step.reconcile_argv]
        + [step.compensation_argv for step in rolled_back]
    )
    assert report.completed is False
    assert report.refusal_code == fail_step.code
    assert report.records[-1] == (fail_step.reconcile_code, 0)
    assert report.compensations == tuple(
        (step.compensation_code, 0) for step in rolled_back
    )
    assert report.residual_codes == ()


def test_serve_enable_mutate_failure_has_nothing_to_compensate() -> None:
    plan = _serve_plan()
    runner = _happy_serve_runner()
    runner.script(
        serve_enable_argv(8787),
        RunResult(returncode=1, stdout="", stderr="denied"),
    )
    report = execute_plan(plan, runner, console_port=8787)
    assert report.completed is False
    assert report.refusal_code == "mutate_serve_enable"
    assert runner.calls == [step.argv for step in plan[:3]]
    assert report.compensations == ()
    assert report.residual_codes == ()


def test_unsafe_post_enable_state_triggers_serve_reset_before_report() -> None:
    plan = _serve_plan()
    runner = FakeRunner()
    runner.script(
        serve_status_argv(),
        RunResult(returncode=0, stdout=ABSENT_SERVE, stderr=""),
        RunResult(returncode=0, stdout=FOREIGN_SERVE, stderr=""),
    )
    runner.script(
        funnel_status_argv(),
        RunResult(returncode=0, stdout="No serve config", stderr=""),
    )
    report = execute_plan(plan, runner, console_port=8787)
    assert report.completed is False
    assert report.refusal_code == "foreign_exposure"
    assert serve_enable_argv(8787) in runner.calls
    assert runner.calls[-1] == serve_reset_argv()
    assert runner.calls == [step.argv for step in plan] + [serve_reset_argv()]
    assert report.compensations == (("compensate_serve_reset", 0),)
    assert report.residual_codes == ()


def _bootstrap_script() -> str:
    """The exact bootstrap the CLI would render for these spec flags."""
    import argparse

    return cli._deploy_bootstrap_script(
        argparse.Namespace(config_repo=CONFIG_REPO, service_state_dir=STATE_DIR)
    )


def _cli_harness_script(binary: str, *, console_port: int = 8787) -> str:
    """The exact harness launcher the CLI would render for these spec
    flags (INFRA-341): the CLI always includes a harness target/identity
    in every real install/uninstall/status plan, so any fixture that
    drives those through ``cli._deploy_*`` must render this file too."""
    import argparse

    return cli._deploy_harness_script(
        argparse.Namespace(binary=binary, console_port=console_port)
    )


def _fs_binary(rendered: Path) -> str:
    """A writable bootstrap-install target beside the rendered dir."""
    bin_dir = rendered.parent / "bin"
    bin_dir.mkdir(exist_ok=True)
    return str(bin_dir / "hermes-orchestrator")


def _fs_dirs(tmp_path: Path) -> tuple[Path, Path]:
    """Create rendered artifacts and an empty launch-agents dir on disk."""
    rendered = tmp_path / "rendered"
    agents = tmp_path / "agents"
    agents.mkdir()
    # Rendered from the SAME inventory the CLI plan builds for these
    # flags, so the artifacts' identities are the plan's identities.
    render_artifacts(
        _fs_inventory(rendered),
        rendered,
        console_port=8787,
        bootstrap=_bootstrap_script(),
        harness=_cli_harness_script(_fs_binary(rendered)),
    )
    return rendered, agents


def _fs_inventory(rendered: Path):
    """The inventory the CLI plan builds for these tmp-rooted flags.

    The binary path is embedded in every rendered plist, so the plist
    identities of this plan and of ``_second_attempt``'s CLI plan agree:
    an interrupted attempt is recoverable only by the SAME render.
    """
    return standard_inventory(
        binary=PurePosixPath(_fs_binary(rendered)),
        config_repo=CONFIG_REPO,
        state_dir=STATE_DIR,
        log_dir=LOG_DIR,
    )


def _fs_install_plan(rendered: Path, agents: Path):
    return plan_install(
        _fs_inventory(rendered),
        rendered_dir=PurePosixPath(rendered),
        launch_agents_dir=PurePosixPath(agents),
        uid=UID,
        console_port=8787,
    )


def _fs_runner(rendered: Path, **kwargs) -> FilesystemRunner:
    runner = FilesystemRunner(**kwargs)
    runner.script(
        serve_status_argv(),
        RunResult(returncode=0, stdout=ABSENT_SERVE, stderr=""),
    )
    runner.script(
        funnel_status_argv(),
        RunResult(returncode=0, stdout="No serve config", stderr=""),
    )
    for label, subcommand in zip(
        LABELS, ("runtime-exec", "serve-console"), strict=True
    ):
        runner.script(
            (str(BINARY), subcommand, "--help"),
            RunResult(returncode=0, stdout="usage", stderr=""),
        )
        runner.script(
            (_fs_binary(rendered), subcommand, "--help"),
            RunResult(returncode=0, stdout="usage", stderr=""),
        )
        # The CLI plan probes the rendered bootstrap's entry points.
        runner.script(
            (str(rendered / "hermes-bootstrap"), subcommand, "--help"),
            RunResult(returncode=0, stdout="usage", stderr=""),
        )
        runner.script(
            ("plutil", "-lint", str(rendered / f"{label}.plist")),
            RunResult(returncode=0, stdout="OK", stderr=""),
        )
    return runner


def test_real_plan_refuses_preexisting_plist_before_any_mutation(
    tmp_path: Path,
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    seeded = b"operator-managed bytes that must survive untouched"
    preexisting = agents / f"{LABELS[0]}.plist"
    preexisting.write_bytes(seeded)
    runner = _fs_runner(rendered)
    report = execute_plan(_fs_install_plan(rendered, agents), runner, console_port=8787)
    assert report.completed is False
    assert report.refusal_code == "plist_preexisting"
    assert _mutate_calls(runner) == []
    assert preexisting.read_bytes() == seeded
    assert report.compensations == ()
    assert report.residual_codes == ()


def test_real_plan_refuses_already_loaded_label_without_mutation(
    tmp_path: Path,
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    runner = _fs_runner(rendered, loaded_labels={LABELS[0]})
    report = execute_plan(_fs_install_plan(rendered, agents), runner, console_port=8787)
    assert report.completed is False
    assert report.refusal_code == "label_already_loaded"
    assert _mutate_calls(runner) == []
    for label in LABELS:
        assert not (agents / f"{label}.plist").exists()
    assert report.compensations == ()


def test_real_plan_partial_cp_is_reconciled_and_removed(tmp_path: Path) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    failed_dst = str(agents / f"{LABELS[1]}.plist")
    runner = _fs_runner(rendered, partial_cp_dst=failed_dst)
    report = execute_plan(_fs_install_plan(rendered, agents), runner, console_port=8787)
    assert report.completed is False
    assert report.refusal_code == "mutate_install_plist"
    # cp truncated the destination before failing; the reconcile probe saw
    # it, so its removal ran first, then the first service rolled back too.
    assert runner.calls.count(("test", "-e", failed_dst)) == 2
    assert ("reconcile_install_plist", 0) in report.records
    assert report.compensations == (
        ("compensate_remove_plist", 0),
        ("compensate_bootout", 0),
        ("compensate_remove_plist", 0),
    )
    assert not Path(failed_dst).exists()
    assert not (agents / f"{LABELS[0]}.plist").exists()
    assert LABELS[0] not in runner.loaded
    assert report.residual_codes == ()


def test_real_plan_partial_bootstrap_boots_out_only_its_own_label(
    tmp_path: Path,
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    foreign = "com.example.foreign"
    runner = _fs_runner(rendered, loaded_labels={foreign}, fail_bootstrap=LABELS[1])
    report = execute_plan(_fs_install_plan(rendered, agents), runner, console_port=8787)
    assert report.completed is False
    assert report.refusal_code == "mutate_bootstrap"
    assert ("reconcile_bootstrap", 0) in report.records
    # The partially loaded job was booted out; the foreign job never was.
    assert LABELS[1] not in runner.loaded
    assert foreign in runner.loaded
    for call in runner.calls:
        if call[:2] == ("launchctl", "bootout"):
            assert all(foreign not in part for part in call)
    assert report.compensations == (
        ("compensate_bootout", 0),
        ("compensate_remove_plist", 0),
        ("compensate_bootout", 0),
        ("compensate_remove_plist", 0),
    )
    for label in LABELS:
        assert not (agents / f"{label}.plist").exists()


def test_journal_persists_ownership_evidence_write_ahead(tmp_path: Path) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = tmp_path / "install-journal.json"
    failed_dst = str(agents / f"{LABELS[1]}.plist")
    runner = _fs_runner(rendered, partial_cp_dst=failed_dst)
    snapshots: list[tuple[str, list[dict[str, str]]]] = []

    def _snapshot(call: tuple[str, ...]) -> None:
        # Observed from inside the mutating command: the claim must already
        # be durable on disk before the mutation executes.
        if call[0] == "cp":
            snapshots.append((call[2], json.loads(journal_path.read_text())))

    runner.on_call = _snapshot
    report = execute_plan(
        _fs_install_plan(rendered, agents),
        runner,
        console_port=8787,
        journal=lifecycle.FileMutationJournal(journal_path),
    )
    assert report.completed is False
    first_dst = str(agents / f"{LABELS[0]}.plist")
    assert [dst for dst, _ in snapshots] == [first_dst, failed_dst]
    assert snapshots[0][1] == [
        {"code": "mutate_install_plist", "resource": first_dst, "state": "claimed"}
    ]
    # By the second cp, the first service's mutations were persisted as
    # applied and the failing one as claimed: enough evidence to recover
    # safely from an interruption at any point.
    second_states = {
        (entry["code"], entry["resource"]): entry["state"] for entry in snapshots[1][1]
    }
    assert second_states == {
        ("mutate_install_plist", first_dst): "applied",
        ("mutate_bootstrap", f"gui/{UID}/{LABELS[0]}"): "applied",
        ("mutate_install_plist", failed_dst): "claimed",
    }
    final_states = {
        (entry["code"], entry["resource"]): entry["state"]
        for entry in json.loads(journal_path.read_text())
    }
    assert final_states == {
        ("mutate_install_plist", first_dst): "compensated",
        ("mutate_bootstrap", f"gui/{UID}/{LABELS[0]}"): "compensated",
        ("mutate_install_plist", failed_dst): "compensated",
    }
    blob = journal_path.read_bytes().lower()
    for term in FORBIDDEN_ARTIFACT_TERMS:
        assert term.encode() not in blob, term


def test_rollback_failure_reports_residual_and_keeps_original_refusal() -> None:
    plan = _install_plan()
    runner = _happy_install_runner()
    # The second service's install fails (and reconciles as applied, so its
    # own removal runs first); rolling back the first service's bootstrap
    # fails too and must be reported as residual.
    fail_step = plan[INSTALL_MUTATE_INDICES[2]]
    assert fail_step.code == "mutate_install_plist"
    runner.script(fail_step.argv, RunResult(returncode=1, stdout="", stderr="denied"))
    bootout_compensation = ("launchctl", "bootout", f"gui/{UID}/{LABELS[0]}")
    runner.script(
        bootout_compensation, RunResult(returncode=1, stdout="", stderr="busy")
    )
    report = execute_plan(plan, runner, console_port=8787)
    assert report.completed is False
    assert report.refusal_code == "mutate_install_plist"
    assert report.compensations == (
        ("compensate_remove_plist", 0),
        ("compensate_bootout", 1),
        ("compensate_remove_plist", 0),
    )
    assert report.residual_codes == ("compensate_bootout",)
    # No later plan step ran after the refusal.
    later_bootstrap = plan[INSTALL_MUTATE_INDICES[3]]
    assert later_bootstrap.argv not in runner.calls
    assert runner.calls == [
        step.argv for step in plan[: INSTALL_MUTATE_INDICES[2] + 1]
    ] + [
        fail_step.reconcile_argv,
        ("rm", str(AGENTS_DIR / f"{LABELS[1]}.plist")),
        bootout_compensation,
        ("rm", str(AGENTS_DIR / f"{LABELS[0]}.plist")),
    ]


def test_execute_install_happy_path_runs_full_ordered_sequence() -> None:
    runner = _happy_install_runner()
    report = execute_plan(_install_plan(), runner, console_port=8787)
    assert report.completed is True
    assert report.refusal_code is None
    assert runner.calls == [step.argv for step in _install_plan()]
    assert [code for code, _ in report.records] == [
        step.code for step in _install_plan()
    ]
    assert report.compensations == ()
    assert report.residual_codes == ()


def test_execute_serve_enable_happy_path() -> None:
    runner = _happy_serve_runner()
    report = execute_plan(_serve_plan(), runner, console_port=8787)
    assert report.completed is True
    assert report.refusal_code is None
    assert runner.calls == [step.argv for step in _serve_plan()]
    assert report.compensations == ()
    assert report.residual_codes == ()


def test_render_artifacts_writes_exactly_expected_files(tmp_path: Path) -> None:
    output = tmp_path / "rendered"
    paths = render_artifacts(_inventory(), output, console_port=8787)
    expected = {
        *(f"{label}.plist" for label in LABELS),
        "hermes-newsyslog.conf",
        "serve-plan.json",
        "OPERATOR.md",
    }
    assert {path.name for path in paths} == expected
    assert {path.name for path in output.iterdir()} == expected
    for label in LABELS:
        parsed = plistlib.loads((output / f"{label}.plist").read_bytes())
        assert parsed["Label"] == label
    serve_plan = json.loads((output / "serve-plan.json").read_text())
    assert serve_plan["backend"] == "http://127.0.0.1:8787"
    assert serve_plan["enable"] == [
        "tailscale",
        "serve",
        "--bg",
        "--yes",
        "http://127.0.0.1:8787",
    ]
    assert serve_plan["enable"] == list(serve_enable_argv(8787))
    assert serve_plan["status"] == list(serve_status_argv())
    assert serve_plan["reset"] == list(serve_reset_argv())
    assert serve_plan["funnel_status"] == list(funnel_status_argv())
    for path in paths:
        blob = path.read_bytes().lower()
        for term in FORBIDDEN_ARTIFACT_TERMS:
            assert term.encode() not in blob, (path.name, term)


def test_runbook_is_complete_ordered_activation_guide(tmp_path: Path) -> None:
    output = tmp_path / "rendered"
    render_artifacts(_inventory(), output, console_port=8787)
    runbook = (output / "OPERATOR.md").read_text()
    ordered_phrases = [
        "remote-auth-init",
        "deploy-render",
        "deploy-install",
        "curl http://127.0.0.1:8787/healthz",
        "curl -i http://127.0.0.1:8787/api/status",
        "deploy-serve-enable",
        "tailscale serve --bg --yes http://127.0.0.1:8787",
        "tailscale serve status --json",
        "MagicDNS",
        "tailscale serve reset",
        "deploy-uninstall",
    ]
    indices = [runbook.index(phrase) for phrase in ordered_phrases]
    assert indices == sorted(indices)
    assert "Funnel must never be enabled" in runbook
    assert "tailscale serve reset" in runbook
    assert "tailscale serve --bg --yes http://127.0.0.1:8787" in runbook
    assert "401" in runbook
    assert "deploy-status" in runbook
    assert "launchctl print" in runbook
    assert "displayed exactly once" in runbook
    assert "secure credential manager" in runbook
    lowered = runbook.lower()
    for term in FORBIDDEN_ARTIFACT_TERMS:
        assert term not in lowered, term


def test_remote_access_doc_matches_render_runbook() -> None:
    doc_path = Path(__file__).parents[2] / "docs/operations/remote-access.md"
    expected = lifecycle.render_runbook(
        lifecycle.canonical_inventory(),
        console_port=8787,
        banner=lifecycle.GENERATED_DOC_BANNER,
    )
    assert doc_path.read_text() == expected


def _spec_flags(rendered: Path) -> list[str]:
    return [
        "--binary",
        str(BINARY),
        "--config-repo",
        str(CONFIG_REPO),
        "--service-state-dir",
        str(STATE_DIR),
        "--log-dir",
        str(LOG_DIR),
        "--rendered-dir",
        str(rendered),
        "--launch-agents-dir",
        str(AGENTS_DIR),
        "--uid",
        str(UID),
    ]


def test_cli_deploy_spec_has_no_gateway_port(tmp_path: Path, capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli._parser().parse_args(
            ["deploy-install", *_spec_flags(tmp_path), "--gateway-port", "8788"]
        )
    assert excinfo.value.code == 2
    capsys.readouterr()


def test_cli_deploy_render_writes_artifacts(tmp_path: Path, capsys) -> None:
    output = tmp_path / "out"
    code = cli.main(
        [
            "deploy-render",
            "--output-dir",
            str(output),
            "--binary",
            str(BINARY),
            "--config-repo",
            str(CONFIG_REPO),
            "--service-state-dir",
            str(STATE_DIR),
            "--log-dir",
            str(LOG_DIR),
        ]
    )
    assert code == 0
    assert (output / "OPERATOR.md").exists()
    listed = json.loads(capsys.readouterr().out)
    assert sorted(listed["artifacts"]) == sorted(
        str(output / name)
        for name in (
            *(f"{label}.plist" for label in LABELS),
            "hermes-bootstrap",
            "harness",
            "hermes-newsyslog.conf",
            "serve-plan.json",
            "OPERATOR.md",
        )
    )


def test_cli_deploy_render_with_label_suffix_names_and_labels_plists(
    tmp_path: Path, capsys
) -> None:
    output = tmp_path / "out"
    code = cli.main(
        [
            "deploy-render",
            "--output-dir",
            str(output),
            "--binary",
            str(BINARY),
            "--config-repo",
            str(CONFIG_REPO),
            "--service-state-dir",
            str(STATE_DIR),
            "--log-dir",
            str(LOG_DIR),
            "--label-suffix=-proof",
        ]
    )
    assert code == 0
    suffixed_labels = tuple(f"{label}-proof" for label in LABELS)
    listed = json.loads(capsys.readouterr().out)
    expected_plist_paths = {str(output / f"{label}.plist") for label in suffixed_labels}
    assert expected_plist_paths <= set(listed["artifacts"])
    for label in suffixed_labels:
        parsed = plistlib.loads((output / f"{label}.plist").read_bytes())
        assert parsed["Label"] == label
    for original_label in LABELS:
        assert not (output / f"{original_label}.plist").exists()


def test_cli_deploy_install_dry_run_prints_plan_only(tmp_path: Path, capsys) -> None:
    code = cli.main(["deploy-install", *_spec_flags(tmp_path)])
    assert code == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["executed"] is False
    assert [step["code"] for step in plan["plan"]][:2] == [
        "probe_entrypoint",
        "probe_entrypoint",
    ]
    assert all(step["argv"] for step in plan["plan"])


def test_cli_deploy_install_with_label_suffix_disables_manage_serve(
    tmp_path: Path, capsys
) -> None:
    code = cli.main(["deploy-install", *_spec_flags(tmp_path), "--label-suffix=-proof"])
    assert code == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["manage_serve"] is False
    codes = {step["code"] for step in plan["plan"]}
    assert "probe_serve_state_pre" not in codes
    assert "probe_funnel_state" not in codes
    assert all(step["argv"][0] != "tailscale" for step in plan["plan"])


def test_cli_deploy_install_without_suffix_keeps_manage_serve_true(
    tmp_path: Path, capsys
) -> None:
    code = cli.main(["deploy-install", *_spec_flags(tmp_path)])
    assert code == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["manage_serve"] is True
    codes = {step["code"] for step in plan["plan"]}
    assert "probe_serve_state_pre" in codes
    assert "probe_funnel_state" in codes


# ---------------------------------------------------------------------------
# INFRA-179: the opt-in Photon fleet (--fleet photon) is a single-service
# install that never owns or observes Tailscale serve state.


def test_cli_deploy_install_fleet_photon_targets_photon_job_only(
    tmp_path: Path, capsys
) -> None:
    code = cli.main(["deploy-install", *_spec_flags(tmp_path), "--fleet", "photon"])
    assert code == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["executed"] is False
    assert plan["manage_serve"] is False
    assert plan["labels"] == [PHOTON_LABEL]
    codes = {step["code"] for step in plan["plan"]}
    assert "probe_serve_state_pre" not in codes
    assert "probe_funnel_state" not in codes
    for step in plan["plan"]:
        assert step["argv"][0] != "tailscale"
        for token in step["argv"]:
            assert "com.josystem.hermes-orchestrator" not in token
            assert "com.josystem.hermes-operations" not in token


def test_cli_deploy_render_fleet_photon_writes_single_photon_plist(
    tmp_path: Path, capsys
) -> None:
    output = tmp_path / "out"
    code = cli.main(
        [
            "deploy-render",
            "--output-dir",
            str(output),
            "--binary",
            str(BINARY),
            "--config-repo",
            str(CONFIG_REPO),
            "--service-state-dir",
            str(STATE_DIR),
            "--log-dir",
            str(LOG_DIR),
            "--fleet",
            "photon",
        ]
    )
    assert code == 0
    listed = json.loads(capsys.readouterr().out)
    plist_names = [
        Path(path).name for path in listed["artifacts"] if path.endswith(".plist")
    ]
    assert plist_names == [f"{PHOTON_LABEL}.plist"]
    for label in LABELS:
        assert not (output / f"{label}.plist").exists()
    parsed = plistlib.loads((output / f"{PHOTON_LABEL}.plist").read_bytes())
    assert parsed["Label"] == PHOTON_LABEL
    assert "photon-gateway" in parsed["ProgramArguments"]
    assert "--enable-commands" in parsed["ProgramArguments"]


def test_cli_deploy_install_fleet_photon_custom_sidecar_port_flows_through(
    tmp_path: Path, capsys
) -> None:
    # The install/uninstall/status plan JSON never carries the full
    # ProgramArguments (its probes reference only the entry point, the
    # plist path, and the label) so the custom sidecar port is verified
    # against the rendered plist instead, via deploy-render.
    output = tmp_path / "out"
    code = cli.main(
        [
            "deploy-render",
            "--output-dir",
            str(output),
            "--binary",
            str(BINARY),
            "--config-repo",
            str(CONFIG_REPO),
            "--service-state-dir",
            str(STATE_DIR),
            "--log-dir",
            str(LOG_DIR),
            "--fleet",
            "photon",
            "--sidecar-port",
            "8795",
        ]
    )
    assert code == 0
    capsys.readouterr()
    parsed = plistlib.loads((output / f"{PHOTON_LABEL}.plist").read_bytes())
    arguments = parsed["ProgramArguments"]
    windows = [arguments[i : i + 2] for i in range(len(arguments) - 1)]
    assert ["--sidecar-port", "8795"] in windows


def test_cli_deploy_uninstall_and_status_fleet_photon_never_touch_serve(
    tmp_path: Path, capsys
) -> None:
    for command in ("deploy-uninstall", "deploy-status"):
        code = cli.main([command, *_spec_flags(tmp_path), "--fleet", "photon"])
        assert code == 0
        plan = json.loads(capsys.readouterr().out)
        assert plan["manage_serve"] is False
        assert all(step["argv"][0] != "tailscale" for step in plan["plan"])


def test_cli_deploy_fleet_standard_default_unchanged(tmp_path: Path, capsys) -> None:
    code = cli.main(["deploy-install", *_spec_flags(tmp_path), "--fleet", "standard"])
    assert code == 0
    with_flag = json.loads(capsys.readouterr().out)
    code = cli.main(["deploy-install", *_spec_flags(tmp_path)])
    assert code == 0
    without_flag = json.loads(capsys.readouterr().out)
    assert with_flag == without_flag


def test_cli_deploy_serve_enable_dry_run_prints_plan_only(capsys) -> None:
    code = cli.main(["deploy-serve-enable"])
    assert code == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["executed"] is False
    assert [step["code"] for step in plan["plan"]] == [
        "probe_serve_state_pre",
        "probe_funnel_state",
        "mutate_serve_enable",
        "probe_serve_state_post",
    ]


def test_cli_dry_run_never_touches_injected_runner(tmp_path: Path, capsys) -> None:
    handlers = {
        "deploy-install": cli._deploy_install,
        "deploy-uninstall": cli._deploy_uninstall,
        "deploy-status": cli._deploy_status,
    }
    for command, handler in handlers.items():
        args = cli._parser().parse_args([command, *_spec_flags(tmp_path)])
        assert handler(args, runner=PoisonedRunner()) == 0
        capsys.readouterr()
    args = cli._parser().parse_args(["deploy-serve-enable"])
    assert cli._deploy_serve_enable(args, runner=PoisonedRunner()) == 0
    capsys.readouterr()


def test_cli_deploy_install_execute_uses_injected_runner(
    tmp_path: Path, capsys
) -> None:
    runner = _happy_install_runner()
    args = cli._parser().parse_args(
        ["deploy-install", *_spec_flags(tmp_path), "--execute"]
    )
    assert cli._deploy_install(args, runner=runner) == 0
    assert serve_enable_argv(8787) not in runner.calls
    report = json.loads(capsys.readouterr().out)
    assert report["executed"] is True
    assert report["completed"] is True
    assert report["compensations"] == []
    assert report["residual_codes"] == []


def test_cli_deploy_serve_enable_execute_uses_injected_runner(capsys) -> None:
    runner = _happy_serve_runner()
    args = cli._parser().parse_args(["deploy-serve-enable", "--execute"])
    assert cli._deploy_serve_enable(args, runner=runner) == 0
    assert serve_enable_argv(8787) in runner.calls
    report = json.loads(capsys.readouterr().out)
    assert report["executed"] is True
    assert report["completed"] is True
    assert report["compensations"] == []
    assert report["residual_codes"] == []


def test_cli_deploy_install_execute_refusal_exits_nonzero(
    tmp_path: Path, capsys
) -> None:
    runner = _happy_install_runner()
    runner.scripts[serve_status_argv()] = [
        RunResult(returncode=0, stdout=FUNNEL_SERVE, stderr="")
    ]
    args = cli._parser().parse_args(
        ["deploy-install", *_spec_flags(tmp_path), "--execute"]
    )
    assert cli._deploy_install(args, runner=runner) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["completed"] is False
    assert report["refusal_code"] == "funnel_enabled"
    assert report["compensations"] == []
    assert report["residual_codes"] == []
    assert _mutate_calls(runner) == []


def test_cli_deploy_serve_enable_execute_reports_compensations(capsys) -> None:
    runner = FakeRunner()
    runner.script(
        serve_status_argv(),
        RunResult(returncode=0, stdout=ABSENT_SERVE, stderr=""),
        RunResult(returncode=0, stdout=FOREIGN_SERVE, stderr=""),
    )
    runner.script(
        funnel_status_argv(),
        RunResult(returncode=0, stdout="No serve config", stderr=""),
    )
    args = cli._parser().parse_args(["deploy-serve-enable", "--execute"])
    assert cli._deploy_serve_enable(args, runner=runner) == 1
    assert runner.calls[-1] == serve_reset_argv()
    report = json.loads(capsys.readouterr().out)
    assert report["completed"] is False
    assert report["refusal_code"] == "foreign_exposure"
    assert report["compensations"] == [["compensate_serve_reset", 0]]
    assert report["residual_codes"] == []


def _script_absent_uninstall_identities(runner: FakeRunner) -> None:
    """Script every existence probe as absent for a clean, never-installed
    tree, so the paired identity probe is skipped rather than run; also
    scripts both labels as absent (113) so the ownership-guarded bootout
    is skipped rather than run on presence alone, and both services' log
    paths as absent so the unguarded (unscripted-default-present)
    ``probe_log_exists`` never refuses ``log_unowned`` on a FakeRunner's
    default rc=0."""
    runner.script(
        ("test", "-e", str(BINARY)),
        RunResult(returncode=1, stdout="", stderr=""),
    )
    # INFRA-341: the CLI's uninstall plan always includes the harness
    # launcher's own existence probe right after the bootstrap's.
    runner.script(
        ("test", "-e", str(BINARY.parent / HARNESS_FILENAME)),
        RunResult(returncode=1, stdout="", stderr=""),
    )
    for spec in _inventory():
        runner.script(
            ("test", "-e", str(AGENTS_DIR / f"{spec.label}.plist")),
            RunResult(returncode=1, stdout="", stderr=""),
        )
        runner.script(
            ("launchctl", "print", f"gui/{UID}/{spec.label}"),
            RunResult(returncode=113, stdout="", stderr="not found"),
        )
        for log_path in spec.log_paths:
            runner.script(
                ("test", "-e", str(log_path)),
                RunResult(returncode=1, stdout="", stderr=""),
            )


def test_cli_deploy_uninstall_execute_runs_reversal(tmp_path: Path, capsys) -> None:
    """Nothing was ever installed at these flags (no journal, no plists,
    no loaded labels): every resource is proven absent, so the reversal
    completes as a true no-op — in particular, no label is ever booted
    out on presence or label-name alone without journaled ownership
    evidence."""
    runner = FakeRunner()
    _script_absent_uninstall_identities(runner)
    args = cli._parser().parse_args(
        ["deploy-uninstall", *_spec_flags(tmp_path), "--execute"]
    )
    assert cli._deploy_uninstall(args, runner=runner) == 0
    # Every probe (bootstrap, plist existence, and label state) precedes
    # every mutation.
    assert runner.calls[0] == ("test", "-e", str(BINARY))
    assert serve_reset_argv() in runner.calls
    probe_end = runner.calls.index(serve_reset_argv())
    assert all(call[0] in {"test", "launchctl"} for call in runner.calls[:probe_end])
    bootout_calls = [
        call for call in runner.calls if call[:2] == ("launchctl", "bootout")
    ]
    # Proven-absent labels are skipped: zero bootouts, never booted out by
    # presence or label alone.
    assert bootout_calls == []
    report = json.loads(capsys.readouterr().out)
    assert report["completed"] is True
    assert report["bootstrap_target"] == str(BINARY)


def test_cli_deploy_status_execute_is_read_only(tmp_path: Path, capsys) -> None:
    runner = FakeRunner()
    runner.script(
        serve_status_argv(), RunResult(returncode=0, stdout=ABSENT_SERVE, stderr="")
    )
    runner.script(
        funnel_status_argv(),
        RunResult(returncode=0, stdout="No serve config", stderr=""),
    )
    args = cli._parser().parse_args(
        ["deploy-status", *_spec_flags(tmp_path), "--execute"]
    )
    assert cli._deploy_status(args, runner=runner) == 0
    assert _mutate_calls(runner) == []


def test_subprocess_runner_not_constructed_without_execute(tmp_path: Path) -> None:
    with pytest.MonkeyPatch.context() as patcher:

        def _boom(*_args, **_kwargs):
            raise AssertionError("SubprocessRunner constructed in dry-run")

        patcher.setattr("hermes_orchestrator.deploy.lifecycle.SubprocessRunner", _boom)
        assert cli.main(["deploy-install", *_spec_flags(tmp_path)]) == 0


# ---------------------------------------------------------------------------
# Round 4: journal recovery on restart + explicit probe outcome classification


class _DiedMidAttempt(Exception):
    """Models a process killed mid-attempt: no compensation ever runs."""


def _fs_cli_plan(rendered: Path, agents: Path):
    """The exact plan the CLI builds for the filesystem flags."""
    import argparse
    import hashlib as hashlib_module

    binary = _fs_binary(rendered)
    return plan_install(
        standard_inventory(
            binary=PurePosixPath(binary),
            config_repo=CONFIG_REPO,
            state_dir=STATE_DIR,
            log_dir=LOG_DIR,
        ),
        rendered_dir=PurePosixPath(rendered),
        launch_agents_dir=PurePosixPath(agents),
        uid=UID,
        console_port=8787,
        bootstrap_target=PurePosixPath(binary),
        bootstrap_identity=hashlib_module.sha256(
            _bootstrap_script().encode("utf-8")
        ).hexdigest(),
        # INFRA-341: the CLI always includes the harness launcher too.
        harness_target=cli._deploy_harness_target(argparse.Namespace(binary=binary)),
        harness_identity=hashlib_module.sha256(
            _cli_harness_script(binary).encode("utf-8")
        ).hexdigest(),
    )


def _fs_cli_flags(rendered: Path, agents: Path) -> list[str]:
    return [
        "--binary",
        _fs_binary(rendered),
        "--config-repo",
        str(CONFIG_REPO),
        "--service-state-dir",
        str(STATE_DIR),
        "--log-dir",
        str(LOG_DIR),
        "--rendered-dir",
        str(rendered),
        "--launch-agents-dir",
        str(agents),
        "--uid",
        str(UID),
    ]


def _journal_states(path: Path) -> dict[tuple[str, str], str]:
    return {
        (entry["code"], entry["resource"]): entry["state"]
        for entry in json.loads(path.read_text())
    }


def _nth(predicate, n: int):
    seen = 0

    def check(call: tuple[str, ...]) -> bool:
        nonlocal seen
        if predicate(call):
            seen += 1
            return seen == n
        return False

    return check


def _interrupted_first_attempt(
    rendered: Path, agents: Path, *, interrupt_on
) -> FilesystemRunner:
    """Run the real plan until the chosen call, then die like a killed process.

    ``on_call`` fires after the write-ahead journal write and before the
    command's effect, so the surviving journal and filesystem are exactly
    what an interruption at that point leaves behind.
    """
    runner = _fs_runner(rendered)

    def _die(call: tuple[str, ...]) -> None:
        if interrupt_on(call):
            raise _DiedMidAttempt(call)

    runner.on_call = _die
    journal = lifecycle.FileMutationJournal(rendered / "install-journal.json")
    with pytest.raises(_DiedMidAttempt):
        execute_plan(
            _fs_install_plan(rendered, agents),
            runner,
            console_port=8787,
            journal=journal,
        )
    return runner


def _second_attempt(rendered: Path, agents: Path, runner, capsys):
    """Restart through the real deploy-install path with the surviving state."""
    args = cli._parser().parse_args(
        ["deploy-install", *_fs_cli_flags(rendered, agents), "--execute"]
    )
    code = cli._deploy_install(args, runner=runner)
    return code, json.loads(capsys.readouterr().out)


def test_restart_after_claimed_plist_recovers_and_completes(
    tmp_path: Path, capsys
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = rendered / "install-journal.json"
    dst1 = str(agents / f"{LABELS[0]}.plist")
    first = _interrupted_first_attempt(
        rendered, agents, interrupt_on=lambda call: call[0] == "cp"
    )
    assert _journal_states(journal_path) == {("mutate_install_plist", dst1): "claimed"}
    assert not Path(dst1).exists()
    assert first.loaded == set()
    second = _fs_runner(rendered)
    code, report = _second_attempt(rendered, agents, second, capsys)
    assert code == 0
    assert report["completed"] is True
    # Recovery probed exactly the recorded resource: provably absent, so the
    # claim resolves as unapplied and nothing is compensated.
    assert second.calls[0] == ("test", "-e", dst1)
    assert report["records"][0] == ["reconcile_install_plist", 1]
    assert report["compensations"] == []
    assert report["residual_codes"] == []
    for label in LABELS:
        assert (agents / f"{label}.plist").exists()
        assert label in second.loaded
    states = _journal_states(journal_path)
    assert len(states) == 10  # two plists, two jobs, one bootstrap,
    # one harness (INFRA-341), plus four derived log entries
    # (stdout+stderr per service), journaled as installed evidence of
    # log ownership.
    assert set(states.values()) == {"installed"}


def test_restart_after_applied_plist_compensates_exact_recorded_resource(
    tmp_path: Path, capsys
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = rendered / "install-journal.json"
    dst1 = str(agents / f"{LABELS[0]}.plist")
    label1 = f"gui/{UID}/{LABELS[0]}"
    first = _interrupted_first_attempt(
        rendered,
        agents,
        interrupt_on=lambda call: call[:2] == ("launchctl", "bootstrap"),
    )
    assert _journal_states(journal_path) == {
        ("mutate_install_plist", dst1): "applied",
        ("mutate_bootstrap", label1): "claimed",
    }
    assert Path(dst1).exists()
    assert first.loaded == set()
    second = _fs_runner(rendered)
    code, report = _second_attempt(rendered, agents, second, capsys)
    assert code == 0
    assert report["completed"] is True
    # Reverse claim order: the claimed bootstrap resolves as unapplied via
    # the documented not-found probe; the applied plist is removed only
    # after its recorded content identity matches what is present.
    assert second.calls[:4] == [
        ("launchctl", "print", label1),
        ("test", "-e", dst1),
        ("shasum", "-a", "256", dst1),
        ("rm", dst1),
    ]
    assert report["records"][:3] == [
        ["reconcile_bootstrap", 113],
        ["reconcile_install_plist", 0],
        ["identity_install_plist", 0],
    ]
    assert report["compensations"] == [["compensate_remove_plist", 0]]
    assert report["residual_codes"] == []
    for label in LABELS:
        assert (agents / f"{label}.plist").exists()
        assert label in second.loaded
    states = _journal_states(journal_path)
    assert len(states) == 10  # two plists, two jobs, one bootstrap,
    # one harness (INFRA-341), plus four derived log entries
    # (stdout+stderr per service), journaled as installed evidence of
    # log ownership.
    assert set(states.values()) == {"installed"}


def test_restart_never_compensates_a_self_authorizing_applied_entry(
    tmp_path: Path, capsys
) -> None:
    """Required (Sol b683d638): an unresolved ``applied`` entry at the exact
    expected code and resource whose identity equals a foreign live file --
    but is not the identity the trusted install plan emits -- refuses as
    foreign before any command, removes nothing, and preserves both the
    file and the journal byte for byte."""
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = rendered / "install-journal.json"
    dst1 = Path(agents / f"{LABELS[0]}.plist")
    _interrupted_first_attempt(
        rendered,
        agents,
        interrupt_on=lambda call: call[:2] == ("launchctl", "bootstrap"),
    )
    assert _journal_states(journal_path)[("mutate_install_plist", str(dst1))] == (
        "applied"
    )
    # An operator's foreign plist now occupies the exact expected path, and
    # the journal has been rewritten to vouch for it with its own digest.
    foreign = b"<plist><dict><key>Label</key><string>operator</string></dict></plist>"
    dst1.write_bytes(foreign)
    foreign_identity = hashlib.sha256(foreign).hexdigest()
    entries = json.loads(journal_path.read_text())
    for entry in entries:
        if entry["code"] == "mutate_install_plist":
            entry["identity"] = foreign_identity
    payload = json.dumps(entries)
    journal_path.write_text(payload)

    second = _fs_runner(rendered)
    code, report = _second_attempt(rendered, agents, second, capsys)

    assert code == 1
    assert report["refusal_code"] == "journal_foreign_entries"
    assert report["records"] == []
    assert report["compensations"] == []
    assert report["residual_codes"] == []
    assert second.calls == []
    assert dst1.read_bytes() == foreign
    assert journal_path.read_text() == payload


def test_restart_after_applied_bootstrap_recovers_and_preserves_unowned(
    tmp_path: Path, capsys
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = rendered / "install-journal.json"
    dst1 = str(agents / f"{LABELS[0]}.plist")
    dst2 = str(agents / f"{LABELS[1]}.plist")
    label1 = f"gui/{UID}/{LABELS[0]}"
    unowned = agents / "com.example.operator-managed.plist"
    unowned_bytes = b"operator bytes that recovery must never touch"
    unowned.write_bytes(unowned_bytes)
    first = _interrupted_first_attempt(
        rendered, agents, interrupt_on=_nth(lambda call: call[0] == "cp", 2)
    )
    assert _journal_states(journal_path) == {
        ("mutate_install_plist", dst1): "applied",
        ("mutate_bootstrap", label1): "applied",
        ("mutate_install_plist", dst2): "claimed",
    }
    second = _fs_runner(rendered, loaded_paths=dict(first.loaded_paths))
    code, report = _second_attempt(rendered, agents, second, capsys)
    assert code == 0
    assert report["completed"] is True
    # Recovery touches exactly the recorded resources in reverse claim order
    # (each applied one only after its identity is verified), then the
    # unmodified real plan runs in full.
    plan = _fs_cli_plan(rendered, agents)
    assert second.calls == [
        ("test", "-e", dst2),
        ("launchctl", "print", label1),
        ("shasum", "-a", "256", dst1),
        ("launchctl", "bootout", label1),
        ("test", "-e", dst1),
        ("shasum", "-a", "256", dst1),
        ("rm", dst1),
    ] + [step.argv for step in plan]
    assert report["compensations"] == [
        ["compensate_bootout", 0],
        ["compensate_remove_plist", 0],
    ]
    assert report["residual_codes"] == []
    assert unowned.read_bytes() == unowned_bytes
    states = _journal_states(journal_path)
    assert len(states) == 10  # two plists, two jobs, one bootstrap,
    # one harness (INFRA-341), plus four derived log entries
    # (stdout+stderr per service), journaled as installed evidence of
    # log ownership.
    assert set(states.values()) == {"installed"}


def test_restart_preserves_unresolved_entry_when_compensation_fails(
    tmp_path: Path,
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = rendered / "install-journal.json"
    dst1 = str(agents / f"{LABELS[0]}.plist")
    dst2 = str(agents / f"{LABELS[1]}.plist")
    label1 = f"gui/{UID}/{LABELS[0]}"
    first = _interrupted_first_attempt(
        rendered, agents, interrupt_on=_nth(lambda call: call[0] == "cp", 2)
    )
    second = _fs_runner(rendered, loaded_paths=dict(first.loaded_paths))
    second.script(("rm", dst1), RunResult(returncode=1, stdout="", stderr="busy"))
    report = execute_plan(
        _fs_install_plan(rendered, agents),
        second,
        console_port=8787,
        journal=lifecycle.FileMutationJournal(journal_path),
    )
    assert report.completed is False
    assert report.refusal_code == "journal_recovery_failed"
    assert report.residual_codes == ("compensate_remove_plist",)
    # Recovery stopped at the failed compensation; no fresh plan step ran.
    assert second.calls == [
        ("test", "-e", dst2),
        ("launchctl", "print", label1),
        ("shasum", "-a", "256", dst1),
        ("launchctl", "bootout", label1),
        ("test", "-e", dst1),
        ("shasum", "-a", "256", dst1),
        ("rm", dst1),
    ]
    assert _journal_states(journal_path) == {
        ("mutate_install_plist", dst2): "unapplied",
        ("mutate_bootstrap", label1): "compensated",
        ("mutate_install_plist", dst1): "residual",
    }
    assert Path(dst1).exists()


def test_restart_refuses_and_preserves_on_uncertain_recovery_probe(
    tmp_path: Path,
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = rendered / "install-journal.json"
    dst1 = str(agents / f"{LABELS[0]}.plist")
    dst2 = str(agents / f"{LABELS[1]}.plist")
    label1 = f"gui/{UID}/{LABELS[0]}"
    first = _interrupted_first_attempt(
        rendered, agents, interrupt_on=_nth(lambda call: call[0] == "cp", 2)
    )
    second = _fs_runner(rendered, loaded_labels=set(first.loaded))
    second.script(
        ("test", "-e", dst2),
        RunResult(returncode=2, stdout="", stderr="input/output error"),
    )
    report = execute_plan(
        _fs_install_plan(rendered, agents),
        second,
        console_port=8787,
        journal=lifecycle.FileMutationJournal(journal_path),
    )
    assert report.completed is False
    assert report.refusal_code == "journal_recovery_uncertain"
    assert report.residual_codes == ("reconcile_install_plist",)
    # Nothing ran beyond the uncertain probe; every other recorded claim is
    # preserved untouched for the next attempt.
    assert second.calls == [("test", "-e", dst2)]
    assert _journal_states(journal_path) == {
        ("mutate_install_plist", dst1): "applied",
        ("mutate_bootstrap", label1): "applied",
        ("mutate_install_plist", dst2): "residual",
    }
    assert Path(dst1).exists()
    assert LABELS[0] in second.loaded


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        '{"code": "mutate_install_plist"}',
        '[{"code": "mutate_install_plist", "resource": "/tmp/x"}]',
        '[{"code": "mutate_install_plist", "resource": "/tmp/x", "state": "weird"}]',
        '[{"code": "mutate_install_plist", "resource": "/tmp/x",'
        ' "state": "claimed", "extra": "y"}]',
        '[{"code": "mutate_install_plist", "resource": "/tmp/x",'
        ' "state": "applied", "identity": 5}]',
        '[{"code": "mutate_install_plist", "resource": "/tmp/x",'
        ' "state": "claimed"},'
        ' {"code": "mutate_install_plist", "resource": "/tmp/x",'
        ' "state": "applied"}]',
    ],
)
def test_malformed_journal_refuses_before_any_command(
    tmp_path: Path, capsys, payload: str
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = rendered / "install-journal.json"
    journal_path.write_text(payload)
    args = cli._parser().parse_args(
        ["deploy-install", *_fs_cli_flags(rendered, agents), "--execute"]
    )
    assert cli._deploy_install(args, runner=PoisonedRunner()) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["refusal_code"] == "journal_unrecoverable"
    assert report["records"] == []
    assert report["compensations"] == []
    # The untrusted journal is evidence: preserved byte-identical.
    assert journal_path.read_text() == payload


def test_foreign_journal_entries_refuse_before_any_command(
    tmp_path: Path, capsys
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = rendered / "install-journal.json"
    dst1 = str(agents / f"{LABELS[0]}.plist")
    foreign_payloads = [
        json.dumps(
            [
                {
                    "code": "mutate_install_plist",
                    "resource": str(tmp_path / "elsewhere.plist"),
                    "state": "applied",
                }
            ]
        ),
        json.dumps([{"code": "mutate_widget", "resource": dst1, "state": "claimed"}]),
        # Terminal state grants no authority either: a well-formed foreign
        # code naming the exact plist, or a known code over a resource this
        # plan never emits, refuses before recovery probes anything.
        json.dumps(
            [
                {
                    "code": "mutate_widget",
                    "resource": dst1,
                    "state": "installed",
                    "identity": "a" * 64,
                }
            ]
        ),
        json.dumps(
            [
                {
                    "code": "mutate_install_plist",
                    "resource": str(tmp_path / "elsewhere.plist"),
                    "state": "installed",
                    "identity": "a" * 64,
                }
            ]
        ),
    ]
    for payload in foreign_payloads:
        journal_path.write_text(payload)
        args = cli._parser().parse_args(
            ["deploy-install", *_fs_cli_flags(rendered, agents), "--execute"]
        )
        assert cli._deploy_install(args, runner=PoisonedRunner()) == 1
        report = json.loads(capsys.readouterr().out)
        assert report["refusal_code"] == "journal_foreign_entries"
        assert report["records"] == []
        assert report["compensations"] == []
        assert journal_path.read_text() == payload


def test_completed_install_journal_is_terminal_and_rerun_never_compensates(
    tmp_path: Path, capsys
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = rendered / "install-journal.json"
    first = _fs_runner(rendered)
    report = execute_plan(
        _fs_install_plan(rendered, agents),
        first,
        console_port=8787,
        journal=lifecycle.FileMutationJournal(journal_path),
    )
    assert report.completed is True
    states = _journal_states(journal_path)
    # Two plists, two jobs, plus four derived log entries (stdout+stderr
    # per service) journaled as installed evidence of log ownership.
    assert len(states) == 8
    assert set(states.values()) == {"installed"}
    # A rerun after success must never mistake the completed installation
    # for an interrupted attempt: no recovery mutation, preflight refuses.
    second = _fs_runner(rendered, loaded_labels=set(first.loaded))
    code, rerun = _second_attempt(rendered, agents, second, capsys)
    assert code == 1
    assert rerun["refusal_code"] == "plist_preexisting"
    assert _mutate_calls(second) == []
    for label in LABELS:
        assert (agents / f"{label}.plist").exists()
        assert label in second.loaded


@pytest.mark.parametrize(
    "result_kwargs",
    [
        {"returncode": 1, "stdout": "", "stderr": "Operation not permitted"},
        {
            "returncode": 78,
            "stdout": "",
            "stderr": "Domain does not support specified action",
        },
        {
            "returncode": 1,
            "stdout": "",
            "stderr": "timed out",
            "synthesized": True,
        },
    ],
)
def test_label_preflight_uncertainty_refuses_before_mutation(
    tmp_path: Path, result_kwargs: dict
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    runner = _fs_runner(rendered)
    runner.script(
        ("launchctl", "print", f"gui/{UID}/{LABELS[0]}"),
        RunResult(**result_kwargs),
    )
    report = execute_plan(_fs_install_plan(rendered, agents), runner, console_port=8787)
    assert report.completed is False
    assert report.refusal_code == "label_state_uncertain"
    assert _mutate_calls(runner) == []
    for label in LABELS:
        assert not (agents / f"{label}.plist").exists()
    assert report.compensations == ()
    assert report.residual_codes == ()


def test_plist_preflight_synthesized_notfound_is_uncertain(
    tmp_path: Path,
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    runner = _fs_runner(rendered)
    dst1 = str(agents / f"{LABELS[0]}.plist")
    # A runner-synthesized rc=1 (timeout/OSError) collides with `test -e`'s
    # documented not-found code; it must classify as uncertainty, never as
    # proven absence.
    runner.script(
        ("test", "-e", dst1),
        RunResult(returncode=1, stdout="", stderr="timed out", synthesized=True),
    )
    report = execute_plan(_fs_install_plan(rendered, agents), runner, console_port=8787)
    assert report.completed is False
    assert report.refusal_code == "plist_state_uncertain"
    assert _mutate_calls(runner) == []


def test_cp_reconcile_uncertainty_persists_residual_without_compensation(
    tmp_path: Path,
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = tmp_path / "journal.json"
    dst1 = str(agents / f"{LABELS[0]}.plist")
    runner = _fs_runner(rendered)
    runner.script(
        ("cp", str(rendered / f"{LABELS[0]}.plist"), dst1),
        RunResult(returncode=1, stdout="", stderr="denied"),
    )
    runner.script(
        ("test", "-e", dst1),
        RunResult(returncode=1, stdout="", stderr=""),
        RunResult(returncode=2, stdout="", stderr="input/output error"),
    )
    report = execute_plan(
        _fs_install_plan(rendered, agents),
        runner,
        console_port=8787,
        journal=lifecycle.FileMutationJournal(journal_path),
    )
    assert report.completed is False
    assert report.refusal_code == "mutate_install_plist"
    assert report.residual_codes == ("reconcile_install_plist",)
    assert ("rm", dst1) not in runner.calls
    assert report.compensations == ()
    assert _journal_states(journal_path) == {("mutate_install_plist", dst1): "residual"}


def test_bootstrap_reconcile_uncertainty_persists_residual_without_bootout(
    tmp_path: Path,
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = tmp_path / "journal.json"
    dst1 = str(agents / f"{LABELS[0]}.plist")
    label1 = f"gui/{UID}/{LABELS[0]}"
    runner = _fs_runner(rendered)
    runner.script(
        ("launchctl", "bootstrap", f"gui/{UID}", dst1),
        RunResult(returncode=1, stdout="", stderr="denied"),
    )
    runner.script(
        ("launchctl", "print", label1),
        RunResult(returncode=113, stdout="", stderr="not found"),
        RunResult(returncode=1, stdout="", stderr="Operation not permitted"),
    )
    report = execute_plan(
        _fs_install_plan(rendered, agents),
        runner,
        console_port=8787,
        journal=lifecycle.FileMutationJournal(journal_path),
    )
    assert report.completed is False
    assert report.refusal_code == "mutate_bootstrap"
    assert report.residual_codes == ("reconcile_bootstrap",)
    for call in runner.calls:
        assert call[:2] != ("launchctl", "bootout")
    assert report.compensations == (("compensate_remove_plist", 0),)
    assert _journal_states(journal_path) == {
        ("mutate_install_plist", dst1): "compensated",
        ("mutate_bootstrap", label1): "residual",
    }


def test_bootstrap_reconcile_documented_notfound_marks_unapplied(
    tmp_path: Path,
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = tmp_path / "journal.json"
    dst1 = str(agents / f"{LABELS[0]}.plist")
    label1 = f"gui/{UID}/{LABELS[0]}"
    runner = _fs_runner(rendered)
    # The scripted failure bypasses the built-in bootstrap effect, so the
    # label is genuinely absent afterwards: the documented not-found code
    # proves it unapplied and nothing compensates it.
    runner.script(
        ("launchctl", "bootstrap", f"gui/{UID}", dst1),
        RunResult(returncode=1, stdout="", stderr="denied"),
    )
    report = execute_plan(
        _fs_install_plan(rendered, agents),
        runner,
        console_port=8787,
        journal=lifecycle.FileMutationJournal(journal_path),
    )
    assert report.completed is False
    assert report.refusal_code == "mutate_bootstrap"
    assert report.residual_codes == ()
    for call in runner.calls:
        assert call[:2] != ("launchctl", "bootout")
    assert report.compensations == (("compensate_remove_plist", 0),)
    assert _journal_states(journal_path) == {
        ("mutate_install_plist", dst1): "compensated",
        ("mutate_bootstrap", label1): "unapplied",
    }


def test_subprocess_runner_marks_synthesized_failures(monkeypatch) -> None:
    runner = lifecycle.SubprocessRunner()

    def _raise_timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["x"], timeout=1)

    monkeypatch.setattr(lifecycle.subprocess, "run", _raise_timeout)
    timed_out = runner.run(("x",), timeout=1)
    assert timed_out.returncode == 1
    assert timed_out.synthesized is True

    def _raise_oserror(*_args, **_kwargs):
        raise OSError("no such file")

    monkeypatch.setattr(lifecycle.subprocess, "run", _raise_oserror)
    missing = runner.run(("x",), timeout=1)
    assert missing.returncode == 1
    assert missing.synthesized is True

    def _ok(*_args, **_kwargs):
        return subprocess.CompletedProcess(
            args=["x"], returncode=0, stdout="", stderr=""
        )

    monkeypatch.setattr(lifecycle.subprocess, "run", _ok)
    real = runner.run(("x",), timeout=1)
    assert real.returncode == 0
    assert real.synthesized is False


def test_runbook_documents_real_interruption_recovery(tmp_path: Path) -> None:
    output = tmp_path / "rendered"
    render_artifacts(_inventory(), output, console_port=8787)
    runbook = (output / "OPERATOR.md").read_text()
    assert "install-journal.json" in runbook
    assert "residual" in runbook
    # The round-3 claim that retries always start clean was false for an
    # interrupted attempt and must be gone.
    assert "starts from a clean state" not in runbook
    lowered = runbook.lower()
    for term in FORBIDDEN_ARTIFACT_TERMS:
        assert term not in lowered, term


# Round 5: a claimed entry is pre-mutation intent only, never ownership proof


def test_restart_preserves_operator_file_at_claimed_plist_path(
    tmp_path: Path, capsys
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = rendered / "install-journal.json"
    dst1 = str(agents / f"{LABELS[0]}.plist")
    _interrupted_first_attempt(
        rendered, agents, interrupt_on=lambda call: call[0] == "cp"
    )
    assert _journal_states(journal_path) == {("mutate_install_plist", dst1): "claimed"}
    assert not Path(dst1).exists()
    # An operator creates a file at the claimed path between attempts. The
    # claim is pre-mutation intent only, so its mere presence must never
    # authorize recovery to touch it.
    operator_bytes = b"operator-owned file recovery must preserve"
    Path(dst1).write_bytes(operator_bytes)
    second = _fs_runner(rendered)
    code, report = _second_attempt(rendered, agents, second, capsys)
    assert code == 1
    assert report["refusal_code"] == "journal_claim_uncertain"
    assert report["records"] == [["reconcile_install_plist", 0]]
    assert report["compensations"] == []
    assert report["residual_codes"] == ["reconcile_install_plist"]
    assert second.calls == [("test", "-e", dst1)]
    assert Path(dst1).read_bytes() == operator_bytes
    assert _journal_states(journal_path) == {("mutate_install_plist", dst1): "claimed"}


def test_restart_never_boots_out_operator_job_at_claimed_label(
    tmp_path: Path, capsys
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = rendered / "install-journal.json"
    dst1 = str(agents / f"{LABELS[0]}.plist")
    label1 = f"gui/{UID}/{LABELS[0]}"
    _interrupted_first_attempt(
        rendered,
        agents,
        interrupt_on=lambda call: call[:2] == ("launchctl", "bootstrap"),
    )
    assert _journal_states(journal_path) == {
        ("mutate_install_plist", dst1): "applied",
        ("mutate_bootstrap", label1): "claimed",
    }
    assert Path(dst1).exists()
    # An operator loads a job under that label between attempts. The claim
    # is pre-mutation intent only, so its mere presence must never
    # authorize recovery to boot out someone else's job.
    second = _fs_runner(rendered, loaded_labels={LABELS[0]})
    code, report = _second_attempt(rendered, agents, second, capsys)
    assert code == 1
    assert report["refusal_code"] == "journal_claim_uncertain"
    # Recovery probes the newest claim first and stops there: no bootout
    # ever runs, and the older applied plist entry is not even probed.
    assert second.calls == [("launchctl", "print", label1)]
    assert LABELS[0] in second.loaded
    assert Path(dst1).exists()
    assert _journal_states(journal_path) == {
        ("mutate_install_plist", dst1): "applied",
        ("mutate_bootstrap", label1): "claimed",
    }
    assert report["residual_codes"] == ["reconcile_bootstrap"]
    assert report["compensations"] == []


def test_restart_compensates_applied_entries_in_reverse_order(
    tmp_path: Path, capsys
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = rendered / "install-journal.json"
    dst1 = str(agents / f"{LABELS[0]}.plist")
    label1 = f"gui/{UID}/{LABELS[0]}"
    # The prior attempt installed exactly the rendered bytes and recorded
    # their digest as durable identity alongside each applied state.
    installed_bytes = (rendered / f"{LABELS[0]}.plist").read_bytes()
    identity = hashlib.sha256(installed_bytes).hexdigest()
    journal_path.write_text(
        json.dumps(
            [
                {
                    "code": "mutate_install_plist",
                    "resource": dst1,
                    "state": "applied",
                    "identity": identity,
                },
                {
                    "code": "mutate_bootstrap",
                    "resource": label1,
                    "state": "applied",
                    "identity": identity,
                },
            ]
        )
    )
    Path(dst1).write_bytes(installed_bytes)
    second = _fs_runner(rendered, loaded_paths={LABELS[0]: dst1})
    code, report = _second_attempt(rendered, agents, second, capsys)
    assert code == 0
    assert report["completed"] is True
    # Applied entries whose persisted identity matches current state are
    # compensated in reverse recorded order.
    assert report["compensations"] == [
        ["compensate_bootout", 0],
        ["compensate_remove_plist", 0],
    ]
    assert second.calls[:6] == [
        ("launchctl", "print", label1),
        ("shasum", "-a", "256", dst1),
        ("launchctl", "bootout", label1),
        ("test", "-e", dst1),
        ("shasum", "-a", "256", dst1),
        ("rm", dst1),
    ]
    # Recovery finished clean, so the fresh plan then runs to completion.
    states = _journal_states(journal_path)
    assert len(states) == 10  # two plists, two jobs, one bootstrap,
    # one harness (INFRA-341), plus four derived log entries
    # (stdout+stderr per service), journaled as installed evidence of
    # log ownership.
    assert set(states.values()) == {"installed"}


# Round 6: applied entries compensate only on durable identity match; a
# replacement resource at the same path or label is never compensated.


def test_install_plan_mutations_carry_durable_identity() -> None:
    steps = _install_plan()
    digests = {
        label: hashlib.sha256(render_plist(spec)).hexdigest()
        for label, spec in zip(LABELS, _inventory(), strict=True)
    }
    installs = [step for step in steps if step.code == "mutate_install_plist"]
    bootstraps = [step for step in steps if step.code == "mutate_bootstrap"]
    for label, install, bootstrap in zip(LABELS, installs, bootstraps, strict=True):
        installed = str(AGENTS_DIR / f"{label}.plist")
        assert install.identity == digests[label]
        assert install.identity_argv == ("shasum", "-a", "256", installed)
        assert install.identity_code == "identity_install_plist"
        assert install.identity_source_path is None
        assert bootstrap.identity == digests[label]
        assert bootstrap.identity_argv == ("shasum", "-a", "256", installed)
        assert bootstrap.identity_code == "identity_bootstrap"
        assert bootstrap.identity_source_path == installed
    for step in steps:
        if step.kind == "probe":
            assert step.identity is None
            assert step.identity_argv is None
            assert step.identity_code is None
            assert step.identity_source_path is None


def test_restart_preserves_operator_replacement_at_applied_plist_path(
    tmp_path: Path, capsys
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = rendered / "install-journal.json"
    dst1 = str(agents / f"{LABELS[0]}.plist")
    label1 = f"gui/{UID}/{LABELS[0]}"
    _interrupted_first_attempt(
        rendered,
        agents,
        interrupt_on=lambda call: call[:2] == ("launchctl", "bootstrap"),
    )
    assert _journal_states(journal_path) == {
        ("mutate_install_plist", dst1): "applied",
        ("mutate_bootstrap", label1): "claimed",
    }
    # An operator replaces the applied plist with their own file at the same
    # path between attempts. Applied state at that path is historical
    # evidence about a different file: recovery must preserve the
    # replacement and report uncertainty instead of deleting it.
    operator_bytes = b"operator replacement recovery must preserve"
    Path(dst1).write_bytes(operator_bytes)
    second = _fs_runner(rendered)
    code, report = _second_attempt(rendered, agents, second, capsys)
    assert code == 1
    assert report["refusal_code"] == "journal_identity_uncertain"
    assert report["compensations"] == []
    assert report["residual_codes"] == ["identity_install_plist"]
    # The claimed bootstrap resolves as unapplied first; the applied plist
    # is probed, fails the identity match, and nothing mutates.
    assert second.calls == [
        ("launchctl", "print", label1),
        ("test", "-e", dst1),
        ("shasum", "-a", "256", dst1),
    ]
    assert Path(dst1).read_bytes() == operator_bytes
    assert _journal_states(journal_path) == {
        ("mutate_install_plist", dst1): "applied",
        ("mutate_bootstrap", label1): "unapplied",
    }


def test_restart_never_boots_out_operator_job_at_applied_label(
    tmp_path: Path, capsys
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = rendered / "install-journal.json"
    dst1 = str(agents / f"{LABELS[0]}.plist")
    dst2 = str(agents / f"{LABELS[1]}.plist")
    label1 = f"gui/{UID}/{LABELS[0]}"
    _interrupted_first_attempt(
        rendered, agents, interrupt_on=_nth(lambda call: call[0] == "cp", 2)
    )
    assert _journal_states(journal_path) == {
        ("mutate_install_plist", dst1): "applied",
        ("mutate_bootstrap", label1): "applied",
        ("mutate_install_plist", dst2): "claimed",
    }
    # Between attempts the operator replaced the loaded job: same label, but
    # backed by their own plist elsewhere. Label presence plus applied state
    # must never authorize booting out someone else's job.
    second = _fs_runner(rendered, loaded_labels={LABELS[0]})
    code, report = _second_attempt(rendered, agents, second, capsys)
    assert code == 1
    assert report["refusal_code"] == "journal_identity_uncertain"
    assert report["compensations"] == []
    assert report["residual_codes"] == ["reconcile_bootstrap"]
    # The claimed second plist resolves as unapplied; the loaded job is
    # probed, is not backed by the owned installation, and recovery stops
    # before any bootout or digest probe.
    assert second.calls == [
        ("test", "-e", dst2),
        ("launchctl", "print", label1),
    ]
    assert LABELS[0] in second.loaded
    assert Path(dst1).exists()
    assert _journal_states(journal_path) == {
        ("mutate_install_plist", dst1): "applied",
        ("mutate_bootstrap", label1): "applied",
        ("mutate_install_plist", dst2): "unapplied",
    }


def test_applied_entry_without_identity_refuses_for_operator(
    tmp_path: Path, capsys
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = rendered / "install-journal.json"
    dst1 = str(agents / f"{LABELS[0]}.plist")
    # A legacy journal recorded applied without identity. Even a present
    # file with the exact rendered bytes cannot be proven to be the one this
    # attempt applied, so recovery must refuse for operator resolution.
    journal_path.write_text(
        json.dumps(
            [
                {
                    "code": "mutate_install_plist",
                    "resource": dst1,
                    "state": "applied",
                }
            ]
        )
    )
    Path(dst1).write_bytes((rendered / f"{LABELS[0]}.plist").read_bytes())
    second = _fs_runner(rendered)
    code, report = _second_attempt(rendered, agents, second, capsys)
    assert code == 1
    assert report["refusal_code"] == "journal_identity_uncertain"
    assert report["compensations"] == []
    assert report["residual_codes"] == ["reconcile_install_plist"]
    assert second.calls == [("test", "-e", dst1)]
    assert Path(dst1).exists()
    assert _journal_states(journal_path) == {("mutate_install_plist", dst1): "applied"}


def test_identity_probe_failure_refuses_without_compensation(
    tmp_path: Path, capsys
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    journal_path = rendered / "install-journal.json"
    dst1 = str(agents / f"{LABELS[0]}.plist")
    _interrupted_first_attempt(
        rendered,
        agents,
        interrupt_on=lambda call: call[:2] == ("launchctl", "bootstrap"),
    )
    second = _fs_runner(rendered)
    # The digest probe itself fails: current identity is unknowable, so the
    # present resource must be preserved and the entry kept as recorded.
    second.script(
        ("shasum", "-a", "256", dst1),
        RunResult(returncode=1, stdout="", stderr="input/output error"),
    )
    code, report = _second_attempt(rendered, agents, second, capsys)
    assert code == 1
    assert report["refusal_code"] == "journal_identity_uncertain"
    assert report["compensations"] == []
    assert report["residual_codes"] == ["identity_install_plist"]
    assert ("rm", dst1) not in second.calls
    assert Path(dst1).exists()
    assert _journal_states(journal_path)[("mutate_install_plist", dst1)] == ("applied")


def test_job_backed_by_superstring_path_is_not_owned(tmp_path: Path, capsys) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    dst1 = str(agents / f"{LABELS[0]}.plist")
    dst2 = str(agents / f"{LABELS[1]}.plist")
    label1 = f"gui/{UID}/{LABELS[0]}"
    _interrupted_first_attempt(
        rendered, agents, interrupt_on=_nth(lambda call: call[0] == "cp", 2)
    )
    # The operator's job is backed by a path that merely CONTAINS the owned
    # path; a substring match would wrongly claim it. Ownership requires the
    # exact backing path.
    second = _fs_runner(rendered, loaded_paths={LABELS[0]: dst1 + ".bak"})
    code, report = _second_attempt(rendered, agents, second, capsys)
    assert code == 1
    assert report["refusal_code"] == "journal_identity_uncertain"
    assert second.calls == [
        ("test", "-e", dst2),
        ("launchctl", "print", label1),
    ]
    assert LABELS[0] in second.loaded


# ---------------------------------------------------------------------------
# INFRA-235 rework: identity-guarded uninstall removes the bootstrap, the
# install journal, and both services' logs, refusing fail-closed on a
# foreign or modified resource; status proves the resulting absence.


def _fs_full_install_with_logs(
    tmp_path: Path,
) -> tuple[Path, Path, Path, tuple, str, FilesystemRunner]:
    """Install the full fleet against a real tmp filesystem, including a
    real (tmp-rooted) log directory the caller can seed and inspect.

    Returns (rendered, agents, logs, inventory, bootstrap_identity, runner).
    """
    rendered = tmp_path / "rendered"
    agents = tmp_path / "agents"
    logs = tmp_path / "logs"
    agents.mkdir()
    logs.mkdir()
    bootstrap_script = _bootstrap_script()
    inventory = standard_inventory(
        binary=PurePosixPath(_fs_binary(rendered)),
        config_repo=CONFIG_REPO,
        state_dir=STATE_DIR,
        log_dir=PurePosixPath(str(logs)),
    )
    render_artifacts(inventory, rendered, console_port=8787, bootstrap=bootstrap_script)
    runner = _fs_runner(rendered)
    bootstrap_identity = hashlib.sha256(bootstrap_script.encode("utf-8")).hexdigest()
    install_steps = plan_install(
        inventory,
        rendered_dir=PurePosixPath(rendered),
        launch_agents_dir=PurePosixPath(agents),
        uid=UID,
        console_port=8787,
        bootstrap_target=PurePosixPath(_fs_binary(rendered)),
        bootstrap_identity=bootstrap_identity,
    )
    journal = lifecycle.FileMutationJournal(rendered / "install-journal.json")
    report = execute_plan(install_steps, runner, console_port=8787, journal=journal)
    assert report.completed is True
    return rendered, agents, logs, inventory, bootstrap_identity, runner


def _journal_owned_identities(rendered: Path) -> dict[str, str]:
    """Mirrors ``cli._deploy_journal_evidence(...).owned`` against the
    real on-disk journal: resource -> identity for every ``installed``
    entry (bootstrap, plist, label, and derived log resources alike), or
    an empty mapping when there is no journal at all."""
    journal_path = rendered / "install-journal.json"
    if not journal_path.exists():
        return {}
    entries = lifecycle.FileMutationJournal(journal_path).load()
    return {
        entry["resource"]: entry["identity"]
        for entry in entries
        if entry["state"] == "installed" and "identity" in entry
    }


def _fs_uninstall_steps(
    rendered: Path,
    agents: Path,
    inventory,
    bootstrap_identity: str,
    **overrides,
):
    kwargs = dict(
        launch_agents_dir=PurePosixPath(agents),
        uid=UID,
        console_port=8787,
        rendered_dir=PurePosixPath(rendered),
        bootstrap_target=PurePosixPath(_fs_binary(rendered)),
        bootstrap_identity=bootstrap_identity,
        owned_identities=_journal_owned_identities(rendered),
    )
    kwargs.update(overrides)
    return plan_uninstall(inventory, **kwargs)


def test_full_uninstall_leaves_no_residue_and_status_proves_absence(
    tmp_path: Path,
) -> None:
    rendered, agents, _logs, inventory, bootstrap_identity, runner = (
        _fs_full_install_with_logs(tmp_path)
    )
    bootstrap_path = Path(_fs_binary(rendered))
    assert bootstrap_path.exists()
    for label in LABELS:
        assert (agents / f"{label}.plist").exists()
        assert label in runner.loaded

    # Seed the log files exactly as the launchd jobs would have created
    # them; nothing in this test harness ever actually runs a service.
    for spec in inventory:
        for log_path in spec.log_paths:
            Path(str(log_path)).write_text("log output\n")

    journal_path = rendered / "install-journal.json"
    assert journal_path.exists()

    runner.script(serve_reset_argv(), RunResult(returncode=0, stdout="", stderr=""))
    uninstall_steps = _fs_uninstall_steps(
        rendered, agents, inventory, bootstrap_identity
    )
    report = execute_plan(uninstall_steps, runner, console_port=8787)
    assert report.completed is True
    assert report.refusal_code is None

    assert not bootstrap_path.exists()
    for label in LABELS:
        assert not (agents / f"{label}.plist").exists()
        assert label not in runner.loaded
    for spec in inventory:
        for log_path in spec.log_paths:
            assert not Path(str(log_path)).exists()
    assert not journal_path.exists()

    runner.script(
        serve_status_argv(), RunResult(returncode=0, stdout=ABSENT_SERVE, stderr="")
    )
    runner.script(
        funnel_status_argv(),
        RunResult(returncode=0, stdout="No serve config", stderr=""),
    )
    status_steps = plan_status(
        inventory,
        uid=UID,
        console_port=8787,
        bootstrap_target=PurePosixPath(_fs_binary(rendered)),
        rendered_dir=PurePosixPath(rendered),
    )
    status_report = execute_plan(status_steps, runner, console_port=8787)
    assert status_report.completed is True
    assert status_report.refusal_code is None
    records = status_report.records
    assert [rc for code, rc in records if code == "probe_service_status"] == [
        113,
        113,
    ]
    assert [rc for code, rc in records if code == "probe_bootstrap_absent"] == [1]
    assert [rc for code, rc in records if code == "probe_log_absent"] == [1, 1, 1, 1]
    assert [rc for code, rc in records if code == "probe_journal_absent"] == [1]


# ---------------------------------------------------------------------------
# INFRA-179 rework (Sol correction 17db1dc8, packet 2): the shared bootstrap
# launcher is owned by the standard fleet alone; a non-owning fleet (Photon,
# ``bootstrap_owner=False``) may prove it exists but never installs, claims,
# or removes it.


def test_photon_install_plan_never_claims_the_bootstrap() -> None:
    steps = plan_install(
        photon_inventory(
            binary=BINARY, config_repo=CONFIG_REPO, state_dir=STATE_DIR, log_dir=LOG_DIR
        ),
        rendered_dir=RENDERED,
        launch_agents_dir=AGENTS_DIR,
        uid=UID,
        console_port=8787,
        bootstrap_target=BINARY,
        bootstrap_identity="a" * 64,
        manage_serve=False,
        bootstrap_owner=False,
    )
    codes = [step.code for step in steps]
    assert "mutate_install_bootstrap" not in codes
    assert "probe_bootstrap_state" not in codes
    assert codes.count("probe_bootstrap_shared") == 1
    probe = next(step for step in steps if step.code == "probe_bootstrap_shared")
    assert probe.kind == "probe"
    assert probe.argv == ("shasum", "-a", "256", str(BINARY))
    assert probe.identity == "a" * 64
    assert all(step.resource != str(BINARY) for step in steps if step.kind == "mutate")

    # Refuses fail-closed, before any mutation, when the shared launcher a
    # standard-fleet install would have put there does not exist.
    runner = FakeRunner()
    runner.script(
        (str(RENDERED / "hermes-bootstrap"), "photon-gateway", "--help"),
        RunResult(returncode=0, stdout="usage", stderr=""),
    )
    runner.script(
        ("plutil", "-lint", str(RENDERED / f"{PHOTON_LABEL}.plist")),
        RunResult(returncode=0, stdout="OK", stderr=""),
    )
    runner.script(
        ("test", "-e", str(AGENTS_DIR / f"{PHOTON_LABEL}.plist")),
        RunResult(returncode=1, stdout="", stderr=""),
    )
    runner.script(
        ("launchctl", "print", f"gui/{UID}/{PHOTON_LABEL}"),
        RunResult(returncode=113, stdout="", stderr="not found"),
    )
    runner.script(
        ("shasum", "-a", "256", str(BINARY)),
        RunResult(returncode=1, stdout="", stderr="No such file or directory"),
    )
    report = execute_plan(steps, runner, console_port=8787)
    assert report.completed is False
    assert report.refusal_code == "bootstrap_missing"
    assert not any(call[0] in {"cp"} for call in runner.calls)


def test_standard_plans_are_unchanged_by_the_bootstrap_owner_default() -> None:
    """Pin: the bootstrap_owner default (True) must reproduce today's
    standard-fleet plans byte-for-byte, whether or not it is passed."""
    inventory = _inventory()
    install_kwargs = dict(
        rendered_dir=RENDERED,
        launch_agents_dir=AGENTS_DIR,
        uid=UID,
        console_port=8787,
        bootstrap_target=BINARY,
        bootstrap_identity="a" * 64,
    )
    install_default = plan_install(inventory, **install_kwargs)
    install_explicit = plan_install(inventory, bootstrap_owner=True, **install_kwargs)
    assert install_default == install_explicit
    assert "mutate_install_bootstrap" in {step.code for step in install_default}
    assert "probe_bootstrap_shared" not in {step.code for step in install_default}

    uninstall_kwargs = dict(
        launch_agents_dir=AGENTS_DIR,
        uid=UID,
        console_port=8787,
        rendered_dir=RENDERED,
        bootstrap_target=BINARY,
        bootstrap_identity="a" * 64,
    )
    uninstall_default = plan_uninstall(inventory, **uninstall_kwargs)
    uninstall_explicit = plan_uninstall(
        inventory, bootstrap_owner=True, **uninstall_kwargs
    )
    assert uninstall_default == uninstall_explicit
    assert "mutate_remove_bootstrap" in {step.code for step in uninstall_default}

    status_kwargs = dict(
        uid=UID,
        console_port=8787,
        bootstrap_target=BINARY,
        rendered_dir=RENDERED,
    )
    status_default = plan_status(inventory, **status_kwargs)
    status_explicit = plan_status(inventory, bootstrap_owner=True, **status_kwargs)
    assert status_default == status_explicit
    assert "probe_bootstrap_absent" in {step.code for step in status_default}
    assert "probe_bootstrap_shared_absent" not in {step.code for step in status_default}


def test_photon_uninstall_preserves_the_standard_fleet_bootstrap(
    tmp_path: Path,
) -> None:
    """Sol correction 17db1dc8, packet 2: install the standard fleet,
    install then uninstall Photon (bootstrap_owner=False) beside it, and
    prove the standard launcher and jobs remain fully operable -- only the
    Photon plist/label/logs/journal are ever touched."""
    rendered, agents, _logs, _inventory_std, bootstrap_identity, runner = (
        _fs_full_install_with_logs(tmp_path)
    )
    bootstrap_path = Path(_fs_binary(rendered))
    original_bootstrap_bytes = bootstrap_path.read_bytes()
    std_journal_path = rendered / "install-journal.json"
    std_journal_before = std_journal_path.read_text()

    # Install the Photon fleet beside it: its own rendered dir (own
    # journal) but the exact same shared binary path (both ``rendered``
    # dirs share ``tmp_path`` as their parent, exactly as ``_fs_binary``
    # derives it).
    photon_rendered = tmp_path / "rendered-photon"
    photon_logs = tmp_path / "logs-photon"
    photon_logs.mkdir()
    photon_inv = photon_inventory(
        binary=PurePosixPath(_fs_binary(photon_rendered)),
        config_repo=CONFIG_REPO,
        state_dir=STATE_DIR,
        log_dir=PurePosixPath(str(photon_logs)),
    )
    render_artifacts(
        photon_inv, photon_rendered, console_port=8787, bootstrap=_bootstrap_script()
    )
    runner.script(
        (_fs_binary(photon_rendered), "photon-gateway", "--help"),
        RunResult(returncode=0, stdout="usage", stderr=""),
    )
    runner.script(
        (str(photon_rendered / "hermes-bootstrap"), "photon-gateway", "--help"),
        RunResult(returncode=0, stdout="usage", stderr=""),
    )
    runner.script(
        ("plutil", "-lint", str(photon_rendered / f"{PHOTON_LABEL}.plist")),
        RunResult(returncode=0, stdout="OK", stderr=""),
    )

    photon_install_steps = plan_install(
        photon_inv,
        rendered_dir=PurePosixPath(photon_rendered),
        launch_agents_dir=PurePosixPath(agents),
        uid=UID,
        console_port=8787,
        bootstrap_target=PurePosixPath(_fs_binary(photon_rendered)),
        bootstrap_identity=bootstrap_identity,
        manage_serve=False,
        bootstrap_owner=False,
    )
    assert "mutate_install_bootstrap" not in {
        step.code for step in photon_install_steps
    }
    photon_journal_path = photon_rendered / "install-journal.json"
    photon_journal = lifecycle.FileMutationJournal(photon_journal_path)
    install_report = execute_plan(
        photon_install_steps, runner, console_port=8787, journal=photon_journal
    )
    assert install_report.completed is True, install_report.refusal_code
    assert PHOTON_LABEL in runner.loaded
    assert (agents / f"{PHOTON_LABEL}.plist").exists()

    photon_owned = _journal_owned_identities(photon_rendered)
    assert str(bootstrap_path) not in photon_owned

    photon_uninstall_steps = plan_uninstall(
        photon_inv,
        launch_agents_dir=PurePosixPath(agents),
        uid=UID,
        console_port=8787,
        rendered_dir=PurePosixPath(photon_rendered),
        bootstrap_target=PurePosixPath(_fs_binary(photon_rendered)),
        bootstrap_identity=bootstrap_identity,
        owned_identities=photon_owned,
        manage_serve=False,
        bootstrap_owner=False,
    )
    assert "mutate_remove_bootstrap" not in {
        step.code for step in photon_uninstall_steps
    }
    assert "probe_bootstrap_exists" not in {
        step.code for step in photon_uninstall_steps
    }
    uninstall_report = execute_plan(photon_uninstall_steps, runner, console_port=8787)
    assert uninstall_report.completed is True, uninstall_report.refusal_code
    assert uninstall_report.refusal_code is None

    # The shared launcher, and every standard-fleet resource, survive
    # completely untouched.
    assert bootstrap_path.exists()
    assert bootstrap_path.read_bytes() == original_bootstrap_bytes
    assert std_journal_path.read_text() == std_journal_before
    for label in LABELS:
        assert (agents / f"{label}.plist").exists()
        assert label in runner.loaded
    assert not any(
        call[:2] == ("rm", "-f") and call[-1] == str(bootstrap_path)
        for call in runner.calls
    )

    # Only the Photon plist/label/logs/journal were removed.
    assert not (agents / f"{PHOTON_LABEL}.plist").exists()
    assert PHOTON_LABEL not in runner.loaded
    for spec in photon_inv:
        for log_path in spec.log_paths:
            assert not Path(str(log_path)).exists()
    assert not photon_journal_path.exists()


def test_uninstall_refuses_bootstrap_conflict_and_preserves_everything(
    tmp_path: Path,
) -> None:
    rendered, agents, _logs, inventory, bootstrap_identity, runner = (
        _fs_full_install_with_logs(tmp_path)
    )
    bootstrap_path = Path(_fs_binary(rendered))
    tampered = b"#!/bin/sh\necho a-replaced-bootstrap\n"
    bootstrap_path.write_bytes(tampered)
    for spec in inventory:
        for log_path in spec.log_paths:
            Path(str(log_path)).write_text("log output\n")

    runner.script(serve_reset_argv(), RunResult(returncode=0, stdout="", stderr=""))
    baseline = len(runner.calls)
    steps = _fs_uninstall_steps(rendered, agents, inventory, bootstrap_identity)
    report = execute_plan(steps, runner, console_port=8787)
    uninstall_calls = runner.calls[baseline:]

    assert report.completed is False
    assert report.refusal_code == "bootstrap_conflict"
    # Nothing after the refusal point was removed: the replaced bootstrap
    # is preserved exactly, and no service was ever touched.
    assert bootstrap_path.read_bytes() == tampered
    for label in LABELS:
        assert (agents / f"{label}.plist").exists()
        assert label in runner.loaded
    for spec in inventory:
        for log_path in spec.log_paths:
            assert Path(str(log_path)).exists()
    assert (rendered / "install-journal.json").exists()
    assert all(call[:2] != ("launchctl", "bootout") for call in uninstall_calls)
    assert all(call[0] != "rm" for call in uninstall_calls)
    # The corrected order proves ownership before any mutation, so serve
    # state (reset first under the old, defective ordering) is untouched.
    assert serve_reset_argv() not in uninstall_calls
    assert all(call[0] != "tailscale" for call in uninstall_calls)


def test_uninstall_refuses_plist_foreign_before_any_bootout(tmp_path: Path) -> None:
    rendered, agents, _logs, inventory, bootstrap_identity, runner = (
        _fs_full_install_with_logs(tmp_path)
    )
    tampered_plist = agents / f"{LABELS[0]}.plist"
    tampered_bytes = b"operator-managed replacement bytes"
    tampered_plist.write_bytes(tampered_bytes)
    for spec in inventory:
        for log_path in spec.log_paths:
            Path(str(log_path)).write_text("log output\n")

    runner.script(serve_reset_argv(), RunResult(returncode=0, stdout="", stderr=""))
    baseline = len(runner.calls)
    steps = _fs_uninstall_steps(rendered, agents, inventory, bootstrap_identity)
    report = execute_plan(steps, runner, console_port=8787)
    uninstall_calls = runner.calls[baseline:]

    assert report.completed is False
    assert report.refusal_code == "plist_foreign"
    assert tampered_plist.read_bytes() == tampered_bytes
    assert (agents / f"{LABELS[1]}.plist").exists()
    for label in LABELS:
        assert label in runner.loaded
    assert Path(_fs_binary(rendered)).exists()
    for spec in inventory:
        for log_path in spec.log_paths:
            assert Path(str(log_path)).exists()
    assert all(call[:2] != ("launchctl", "bootout") for call in uninstall_calls)
    assert all(call[0] != "rm" for call in uninstall_calls)
    assert serve_reset_argv() not in uninstall_calls
    assert all(call[0] != "tailscale" for call in uninstall_calls)


def test_uninstall_refuses_unresolved_journal(tmp_path: Path) -> None:
    rendered, agents, _logs, inventory, bootstrap_identity, runner = (
        _fs_full_install_with_logs(tmp_path)
    )
    journal_path = rendered / "install-journal.json"
    # Simulate a prior attempt that died mid-mutation: one recorded entry
    # never reached a terminal state.
    entries = json.loads(journal_path.read_text())
    entries[0]["state"] = "claimed"
    journal_path.write_text(json.dumps(entries))
    assert lifecycle.journal_is_terminal(entries) is False

    runner.script(serve_reset_argv(), RunResult(returncode=0, stdout="", stderr=""))
    baseline = len(runner.calls)
    steps = _fs_uninstall_steps(
        rendered, agents, inventory, bootstrap_identity, journal_terminal=False
    )
    report = execute_plan(steps, runner, console_port=8787)
    uninstall_calls = runner.calls[baseline:]

    assert report.completed is False
    assert report.refusal_code == "journal_unresolved"
    assert Path(_fs_binary(rendered)).exists()
    for label in LABELS:
        assert (agents / f"{label}.plist").exists()
        assert label in runner.loaded
    assert journal_path.exists()
    assert all(call[:2] != ("launchctl", "bootout") for call in uninstall_calls)
    assert all(call[0] != "rm" for call in uninstall_calls)
    assert serve_reset_argv() not in uninstall_calls
    assert all(call[0] != "tailscale" for call in uninstall_calls)
    # The unresolved journal refuses before a single command runs.
    assert uninstall_calls == [("false",)]


def _no_mutation_calls(runner: FilesystemRunner) -> bool:
    return all(
        call[0] != "rm"
        and call[:2] != ("launchctl", "bootout")
        and call != serve_reset_argv()
        for call in runner.calls
    )


def test_uninstall_refuses_bootstrap_uncertain_on_identity_probe_failure(
    tmp_path: Path,
) -> None:
    """A present bootstrap whose shasum fails (permission/I/O) is
    undecidable, not absent: refuse uncertain rather than proceeding."""
    rendered, agents, _logs, inventory, bootstrap_identity, runner = (
        _fs_full_install_with_logs(tmp_path)
    )
    runner.script(
        ("shasum", "-a", "256", _fs_binary(rendered)),
        RunResult(returncode=2, stdout="", stderr="I/O error"),
    )
    steps = _fs_uninstall_steps(rendered, agents, inventory, bootstrap_identity)
    report = execute_plan(steps, runner, console_port=8787)

    assert report.completed is False
    assert report.refusal_code == "bootstrap_uncertain"
    assert Path(_fs_binary(rendered)).exists()
    for label in LABELS:
        assert (agents / f"{label}.plist").exists()
        assert label in runner.loaded
    assert _no_mutation_calls(runner)


def test_uninstall_refuses_plist_uncertain_on_identity_probe_failure(
    tmp_path: Path,
) -> None:
    """A present plist whose shasum fails (permission/I/O) is undecidable,
    not absent: refuse uncertain rather than proceeding to bootout/remove.
    """
    rendered, agents, _logs, inventory, bootstrap_identity, runner = (
        _fs_full_install_with_logs(tmp_path)
    )
    tampered_path = str(agents / f"{LABELS[0]}.plist")
    runner.script(
        ("shasum", "-a", "256", tampered_path),
        RunResult(returncode=2, stdout="", stderr="I/O error"),
    )
    steps = _fs_uninstall_steps(rendered, agents, inventory, bootstrap_identity)
    report = execute_plan(steps, runner, console_port=8787)

    assert report.completed is False
    assert report.refusal_code == "plist_uncertain"
    assert Path(_fs_binary(rendered)).exists()
    for label in LABELS:
        assert (agents / f"{label}.plist").exists()
        assert label in runner.loaded
    assert _no_mutation_calls(runner)


def test_uninstall_refuses_bootstrap_uncertain_on_exists_probe_failure(
    tmp_path: Path,
) -> None:
    """A ``test -e`` outcome that is neither the documented present (0)
    nor absent (1) code is undecidable and refuses uncertain, without
    ever running the identity probe."""
    rendered, agents, _logs, inventory, bootstrap_identity, runner = (
        _fs_full_install_with_logs(tmp_path)
    )
    runner.script(
        ("test", "-e", _fs_binary(rendered)),
        RunResult(returncode=2, stdout="", stderr="permission denied"),
    )
    baseline = len(runner.calls)
    steps = _fs_uninstall_steps(rendered, agents, inventory, bootstrap_identity)
    report = execute_plan(steps, runner, console_port=8787)
    uninstall_calls = runner.calls[baseline:]

    assert report.completed is False
    assert report.refusal_code == "bootstrap_uncertain"
    assert ("shasum", "-a", "256", _fs_binary(rendered)) not in uninstall_calls
    assert all(
        call[0] != "rm"
        and call[:2] != ("launchctl", "bootout")
        and call != serve_reset_argv()
        for call in uninstall_calls
    )


def test_uninstall_absent_bootstrap_is_idempotent_and_completes(
    tmp_path: Path,
) -> None:
    """A bootstrap already removed (a rerun, or one that was never
    installed) is proven absent and the uninstall completes cleanly,
    without ever running the identity probe for it."""
    rendered, agents, _logs, inventory, bootstrap_identity, runner = (
        _fs_full_install_with_logs(tmp_path)
    )
    Path(_fs_binary(rendered)).unlink()
    runner.script(serve_reset_argv(), RunResult(returncode=0, stdout="", stderr=""))
    baseline = len(runner.calls)
    steps = _fs_uninstall_steps(rendered, agents, inventory, bootstrap_identity)
    report = execute_plan(steps, runner, console_port=8787)
    uninstall_calls = runner.calls[baseline:]

    assert report.completed is True
    assert report.refusal_code is None
    assert ("shasum", "-a", "256", _fs_binary(rendered)) not in uninstall_calls
    for label in LABELS:
        assert not (agents / f"{label}.plist").exists()
        assert label not in runner.loaded


def test_uninstall_refuses_label_unowned_when_plist_absent_and_label_foreign(
    tmp_path: Path,
) -> None:
    """(1) An absent plist plus a live same-name foreign label — no prior
    install, no journal at all — must never be booted out by label alone:
    with no ownership evidence the command refuses rather than mutating
    anything."""
    rendered, agents = _fs_dirs(tmp_path)
    runner = _fs_runner(rendered, loaded_labels={LABELS[0]})
    steps = plan_uninstall(
        _inventory(),
        launch_agents_dir=PurePosixPath(agents),
        uid=UID,
        console_port=8787,
        rendered_dir=PurePosixPath(rendered),
    )
    report = execute_plan(steps, runner, console_port=8787)

    assert report.completed is False
    assert report.refusal_code in {"label_unowned", "label_foreign"}
    assert all(
        call[:2] != ("launchctl", "bootout") and call[0] != "rm"
        for call in runner.calls
    )
    assert serve_reset_argv() not in runner.calls
    assert LABELS[0] in runner.loaded
    assert not (agents / f"{LABELS[0]}.plist").exists()


def test_uninstall_refuses_label_foreign_when_backing_path_replaced(
    tmp_path: Path,
) -> None:
    """(2) A loaded label whose backing plist path no longer matches what
    the install journal recorded (an operator reloaded the job at the
    same label from a different path) must never be booted out, even
    though the journal still holds an identity for it."""
    rendered, agents, _logs, inventory, bootstrap_identity, runner = (
        _fs_full_install_with_logs(tmp_path)
    )
    replaced_path = str(agents / f"{LABELS[0]}.plist.operator-managed")
    runner.loaded_paths[LABELS[0]] = replaced_path
    for spec in inventory:
        for log_path in spec.log_paths:
            Path(str(log_path)).write_text("log output\n")

    runner.script(serve_reset_argv(), RunResult(returncode=0, stdout="", stderr=""))
    baseline = len(runner.calls)
    steps = _fs_uninstall_steps(rendered, agents, inventory, bootstrap_identity)
    report = execute_plan(steps, runner, console_port=8787)
    uninstall_calls = runner.calls[baseline:]

    assert report.completed is False
    assert report.refusal_code == "label_foreign"
    assert all(call[:2] != ("launchctl", "bootout") for call in uninstall_calls)
    assert all(call[0] != "rm" for call in uninstall_calls)
    assert serve_reset_argv() not in uninstall_calls
    assert LABELS[0] in runner.loaded
    assert (agents / f"{LABELS[0]}.plist").exists()
    assert (agents / f"{LABELS[1]}.plist").exists()
    assert LABELS[1] in runner.loaded


def test_uninstall_refuses_plist_foreign_when_journal_identity_stale(
    tmp_path: Path,
) -> None:
    """A label backed by exactly the owned plist path, whose fresh digest
    matches this attempt's current render, is still refused when the
    install journal's own recorded identity for that label resource has
    gone stale (an edge case distinct from the plist-content tamper
    already covered by ``probe_plist_identity``)."""
    rendered, agents, _logs, inventory, bootstrap_identity, runner = (
        _fs_full_install_with_logs(tmp_path)
    )
    journal_path = rendered / "install-journal.json"
    entries = json.loads(journal_path.read_text())
    label_resource = f"gui/{UID}/{LABELS[0]}"
    for entry in entries:
        if entry["resource"] == label_resource and entry["code"] == "mutate_bootstrap":
            entry["identity"] = "0" * 64
    journal_path.write_text(json.dumps(entries))
    for spec in inventory:
        for log_path in spec.log_paths:
            Path(str(log_path)).write_text("log output\n")

    runner.script(serve_reset_argv(), RunResult(returncode=0, stdout="", stderr=""))
    baseline = len(runner.calls)
    steps = _fs_uninstall_steps(rendered, agents, inventory, bootstrap_identity)
    report = execute_plan(steps, runner, console_port=8787)
    uninstall_calls = runner.calls[baseline:]

    assert report.completed is False
    assert report.refusal_code == "plist_foreign"
    assert all(call[:2] != ("launchctl", "bootout") for call in uninstall_calls)
    assert all(call[0] != "rm" for call in uninstall_calls)
    assert LABELS[0] in runner.loaded


def test_uninstall_refuses_plist_unowned_without_journal_even_with_matching_backing(
    tmp_path: Path,
) -> None:
    """(4) Missing journal ownership evidence must never authorize removal,
    even when the plist is present at the correct path, byte-identical to
    the current render, and the loaded job is backed by exactly that
    path — presence, a content match, and a matching backing path are
    not, by themselves, ownership. The plist's own identity probe is the
    first probe to fail (before label ownership is even checked), and no
    resource is ever mutated."""
    rendered, agents = _fs_dirs(tmp_path)
    spec0 = next(spec for spec in _inventory() if spec.label == LABELS[0])
    installed_plist = agents / f"{LABELS[0]}.plist"
    installed_plist.write_bytes(render_plist(spec0))
    runner = _fs_runner(rendered, loaded_paths={LABELS[0]: str(installed_plist)})
    steps = plan_uninstall(
        _inventory(),
        launch_agents_dir=PurePosixPath(agents),
        uid=UID,
        console_port=8787,
        rendered_dir=PurePosixPath(rendered),
    )
    report = execute_plan(steps, runner, console_port=8787)

    assert report.completed is False
    assert report.refusal_code == "plist_unowned"
    assert all(
        call[:2] != ("launchctl", "bootout") and call[0] != "rm"
        for call in runner.calls
    )
    assert LABELS[0] in runner.loaded
    assert installed_plist.exists()
    # This service's own label ownership probe never even ran: its plist
    # identity probe refuses first.
    assert ("launchctl", "print", f"gui/{UID}/{LABELS[0]}") not in runner.calls


def _fs_bare_scenario(tmp_path: Path):
    """Rendered artifacts on a real tmp filesystem, but no install ever
    ran: no journal, no plists, no loaded labels, no log files — the
    ownership-blank slate the missing-journal tests below start from.

    Returns (rendered, agents, logs, inventory, bootstrap_identity).
    """
    rendered = tmp_path / "rendered"
    agents = tmp_path / "agents"
    logs = tmp_path / "logs"
    agents.mkdir()
    logs.mkdir()
    bootstrap_script = _bootstrap_script()
    inventory = standard_inventory(
        binary=PurePosixPath(_fs_binary(rendered)),
        config_repo=CONFIG_REPO,
        state_dir=STATE_DIR,
        log_dir=PurePosixPath(str(logs)),
    )
    render_artifacts(inventory, rendered, console_port=8787, bootstrap=bootstrap_script)
    bootstrap_identity = hashlib.sha256(bootstrap_script.encode("utf-8")).hexdigest()
    return rendered, agents, logs, inventory, bootstrap_identity


def test_uninstall_refuses_bootstrap_unowned_without_journal_even_with_matching_bytes(
    tmp_path: Path,
) -> None:
    """(1) Missing journal ownership evidence must never authorize
    removal, even when the bootstrap is present and byte-identical to
    what this attempt would install: the bootstrap identity probe — the
    very first ownership-checked probe in the plan — refuses before a
    single mutation (no serve reset, no bootout, no rm) ever runs."""
    rendered, agents, _logs, inventory, bootstrap_identity = _fs_bare_scenario(tmp_path)
    bootstrap_path = Path(_fs_binary(rendered))
    bootstrap_path.write_bytes(_bootstrap_script().encode("utf-8"))
    runner = _fs_runner(rendered)
    steps = plan_uninstall(
        inventory,
        launch_agents_dir=PurePosixPath(agents),
        uid=UID,
        console_port=8787,
        rendered_dir=PurePosixPath(rendered),
        bootstrap_target=PurePosixPath(_fs_binary(rendered)),
        bootstrap_identity=bootstrap_identity,
    )
    report = execute_plan(steps, runner, console_port=8787)

    assert report.completed is False
    assert report.refusal_code == "bootstrap_unowned"
    assert report.records == (
        ("probe_bootstrap_exists", 0),
        ("probe_bootstrap_identity", 0),
    )
    assert bootstrap_path.exists()
    assert _no_mutation_calls(runner)


def test_uninstall_refuses_log_unowned_without_journal_and_preserves_preexisting_logs(
    tmp_path: Path,
) -> None:
    """(2) With no journal at all, and both labels and plists absent, a
    file pre-existing at a configured log path is never removed: its own
    ``probe_log_exists`` has no journal entry to check ownership against
    and refuses ``log_unowned`` rather than deleting an operator's file
    merely because it occupies the expected path."""
    rendered, agents, _logs, inventory, bootstrap_identity = _fs_bare_scenario(tmp_path)
    log_files = [Path(str(path)) for spec in inventory for path in spec.log_paths]
    for log_file in log_files:
        log_file.write_text("pre-existing operator log content\n")
    runner = _fs_runner(rendered)
    steps = plan_uninstall(
        inventory,
        launch_agents_dir=PurePosixPath(agents),
        uid=UID,
        console_port=8787,
        rendered_dir=PurePosixPath(rendered),
        bootstrap_target=PurePosixPath(_fs_binary(rendered)),
        bootstrap_identity=bootstrap_identity,
    )
    report = execute_plan(steps, runner, console_port=8787)

    assert report.completed is False
    assert report.refusal_code == "log_unowned"
    for log_file in log_files:
        assert log_file.exists()
        assert log_file.read_text() == "pre-existing operator log content\n"
    assert _no_mutation_calls(runner)
    # The bootstrap was never even installed here (absent), and both
    # plists/labels are absent too: every guarded probe proves absence
    # and is skipped, so the log probe is reached and is the sole
    # refusal — nothing about it depends on any other resource's state.
    assert ("test", "-e", str(Path(_fs_binary(rendered)))) in runner.calls


def test_uninstall_refuses_plist_foreign_when_journal_identity_predates_render(
    tmp_path: Path,
) -> None:
    """(3) A journal identity that disagrees with the plan's own rendered
    identity refuses ``plist_foreign`` before any mutation, even when the
    live file on disk happens to match today's render exactly — a stale
    journal entry can never be outweighed by a coincidental content
    match."""
    rendered, agents, _logs, inventory, bootstrap_identity, runner = (
        _fs_full_install_with_logs(tmp_path)
    )
    journal_path = rendered / "install-journal.json"
    entries = json.loads(journal_path.read_text())
    plist_resource = str(agents / f"{LABELS[0]}.plist")
    for entry in entries:
        if (
            entry["resource"] == plist_resource
            and entry["code"] == "mutate_install_plist"
        ):
            entry["identity"] = "0" * 64
    journal_path.write_text(json.dumps(entries))
    for spec in inventory:
        for log_path in spec.log_paths:
            Path(str(log_path)).write_text("log output\n")

    runner.script(serve_reset_argv(), RunResult(returncode=0, stdout="", stderr=""))
    baseline = len(runner.calls)
    steps = _fs_uninstall_steps(rendered, agents, inventory, bootstrap_identity)
    report = execute_plan(steps, runner, console_port=8787)
    uninstall_calls = runner.calls[baseline:]

    assert report.completed is False
    assert report.refusal_code == "plist_foreign"
    # The live file is untouched and still exactly matches the render;
    # the journal's own stale identity is what triggers the refusal.
    assert (agents / f"{LABELS[0]}.plist").read_bytes() == render_plist(
        next(spec for spec in inventory if spec.label == LABELS[0])
    )
    assert all(call[:2] != ("launchctl", "bootout") for call in uninstall_calls)
    assert all(call[0] != "rm" for call in uninstall_calls)
    assert serve_reset_argv() not in uninstall_calls
    assert LABELS[0] in runner.loaded


def test_uninstall_idempotent_noop_when_plist_and_label_both_absent(
    tmp_path: Path,
) -> None:
    """(4) Absence of both the plist and the label, with no journal at
    all, is a true no-op: the label is skipped as a proven-absent owned
    resource rather than refused or booted out, and the attempt
    completes cleanly."""
    rendered, agents = _fs_dirs(tmp_path)
    runner = _fs_runner(rendered)
    runner.script(serve_reset_argv(), RunResult(returncode=0, stdout="", stderr=""))
    steps = plan_uninstall(
        _inventory(),
        launch_agents_dir=PurePosixPath(agents),
        uid=UID,
        console_port=8787,
        rendered_dir=PurePosixPath(rendered),
    )
    report = execute_plan(steps, runner, console_port=8787)

    assert report.completed is True
    assert report.refusal_code is None
    assert all(call[:2] != ("launchctl", "bootout") for call in runner.calls)


def _uninstall_args(rendered: Path, agents: Path, *extra: str):
    return cli._parser().parse_args(
        ["deploy-uninstall", *_fs_cli_flags(rendered, agents), *extra]
    )


def _real_install(tmp_path: Path, capsys) -> tuple[Path, Path, FilesystemRunner]:
    """Install for real through the CLI, exactly like the round-trip test.

    Returns the rendered dir, the launch-agents dir and the runner holding
    the loaded labels, with a genuine terminal journal on disk.
    """
    rendered = tmp_path / "rendered"
    agents = tmp_path / "agents"
    agents.mkdir()
    inventory = standard_inventory(
        binary=PurePosixPath(_fs_binary(rendered)),
        config_repo=CONFIG_REPO,
        state_dir=STATE_DIR,
        log_dir=LOG_DIR,
    )
    render_artifacts(
        inventory,
        rendered,
        console_port=8787,
        bootstrap=_bootstrap_script(),
        harness=_cli_harness_script(_fs_binary(rendered)),
    )
    runner = _fs_runner(rendered)
    install_args = cli._parser().parse_args(
        ["deploy-install", *_fs_cli_flags(rendered, agents), "--execute"]
    )
    assert cli._deploy_install(install_args, runner=runner) == 0
    capsys.readouterr()
    return rendered, agents, runner


def _expected_claims(rendered: Path, agents: Path) -> dict[tuple[str, str], str]:
    args = _uninstall_args(rendered, agents)
    steps = cli._deploy_install_plan(
        args, cli._deploy_inventory(args), manage_serve=True
    )
    claims = lifecycle.expected_ownership_claims(steps)
    assert all(identity is not None for identity in claims.values())
    return {key: str(identity) for key, identity in claims.items()}


def _journal_entries(rendered: Path) -> list[dict[str, str]]:
    return json.loads((rendered / "install-journal.json").read_text())


def _write_journal(rendered: Path, entries: list[dict[str, str]]) -> str:
    payload = json.dumps(entries)
    (rendered / "install-journal.json").write_text(payload)
    return payload


def _refused_uninstall_before_any_command(
    rendered: Path, agents: Path, capsys, payload: str
) -> None:
    """``deploy-uninstall --execute`` must refuse foreign with zero commands."""
    args = _uninstall_args(rendered, agents, "--execute")
    assert cli._deploy_uninstall(args, runner=PoisonedRunner()) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["completed"] is False
    assert report["refusal_code"] == "journal_foreign_entries"
    assert report["records"] == []
    assert report["compensations"] == []
    assert report["residual_codes"] == []
    # The untrusted journal is evidence: preserved byte-identical.
    assert (rendered / "install-journal.json").read_text() == payload


def test_deploy_journal_evidence_trivially_terminal_when_missing(
    tmp_path: Path,
) -> None:
    rendered, agents = _fs_dirs(tmp_path)
    evidence = cli._deploy_journal_evidence(_uninstall_args(rendered, agents))
    assert evidence.present is False
    assert evidence.terminal is True
    assert evidence.owned == {}
    assert evidence.unresolved == ()


def test_deploy_journal_evidence_accepts_exactly_what_a_real_install_emits(
    tmp_path: Path, capsys
) -> None:
    """Required (Sol f7676fb1): the journal a successful install writes is
    accepted whole -- every claim, with its identity -- and then uninstalls
    to zero residue."""
    rendered, agents, runner = _real_install(tmp_path, capsys)
    claims = _expected_claims(rendered, agents)

    evidence = cli._deploy_journal_evidence(_uninstall_args(rendered, agents))

    assert evidence.present is True
    assert evidence.terminal is True
    assert evidence.unresolved == ()
    # Bootstrap, harness, two plists, two labels, four logs: one claim each.
    assert len(claims) == 10
    assert evidence.owned == {
        resource: identity for (_, resource), identity in claims.items()
    }
    assert {
        (entry["code"], entry["resource"]): entry["identity"]
        for entry in _journal_entries(rendered)
    } == claims

    runner.script(serve_reset_argv(), RunResult(returncode=0, stdout="", stderr=""))
    assert (
        cli._deploy_uninstall(
            _uninstall_args(rendered, agents, "--execute"), runner=runner
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["completed"] is True
    assert not Path(_fs_binary(rendered)).exists()
    for label in LABELS:
        assert not (agents / f"{label}.plist").exists()
        assert label not in runner.loaded
    assert not (rendered / "install-journal.json").exists()


def test_deploy_journal_evidence_false_for_non_terminal_entry(
    tmp_path: Path, capsys
) -> None:
    rendered, agents, _ = _real_install(tmp_path, capsys)
    entries = _journal_entries(rendered)
    label_entry = next(e for e in entries if e["code"] == "mutate_bootstrap")
    label_entry["state"] = "claimed"
    del label_entry["identity"]
    _write_journal(rendered, entries)

    evidence = cli._deploy_journal_evidence(_uninstall_args(rendered, agents))

    assert evidence.terminal is False
    assert evidence.unresolved == (label_entry,)
    assert label_entry["resource"] not in evidence.owned
    assert len(evidence.owned) == len(entries) - 1


def test_deploy_journal_evidence_raises_unrecoverable_for_malformed_journal(
    tmp_path: Path,
) -> None:
    """A malformed journal is never silently downgraded to "unresolved"
    or "no evidence": the single loader raises so the caller can refuse
    ``journal_unrecoverable`` before any command runs, exactly like
    install recovery already does."""
    rendered, agents = _fs_dirs(tmp_path)
    (rendered / "install-journal.json").write_text("not json")
    with pytest.raises(lifecycle.UnrecoverableJournal) as excinfo:
        cli._deploy_journal_evidence(_uninstall_args(rendered, agents))
    assert excinfo.value.code == "journal_unrecoverable"


def test_deploy_journal_evidence_owned_only_installed_entries(
    tmp_path: Path, capsys
) -> None:
    rendered, agents, _ = _real_install(tmp_path, capsys)
    entries = _journal_entries(rendered)
    # A compensated entry legitimately keeps the identity it was applied
    # with; it is terminal but never owned.
    compensated = next(e for e in entries if e["code"] == "mutate_install_plist")
    compensated["state"] = "compensated"
    _write_journal(rendered, entries)

    evidence = cli._deploy_journal_evidence(_uninstall_args(rendered, agents))

    assert evidence.terminal is True
    assert compensated["resource"] not in evidence.owned
    assert len(evidence.owned) == len(entries) - 1


@pytest.mark.parametrize(
    "victim_code",
    [
        "mutate_install_bootstrap",
        "mutate_install_plist",
        "mutate_bootstrap",
        lifecycle.DERIVED_LOG_CODE,
    ],
)
def test_uninstall_refuses_unknown_code_naming_an_exact_owned_resource(
    tmp_path: Path, capsys, victim_code: str
) -> None:
    """Required (Sol f7676fb1): a terminal ``installed`` entry under an
    unknown code that names the exact bootstrap, plist, label or log
    resource -- with the expected digest -- refuses before any command."""
    rendered, agents, _ = _real_install(tmp_path, capsys)
    entries = _journal_entries(rendered)
    victim = next(e for e in entries if e["code"] == victim_code)
    victim["code"] = "mutate_widget"
    payload = _write_journal(rendered, entries)

    _refused_uninstall_before_any_command(rendered, agents, capsys, payload)


def test_uninstall_refuses_two_codes_claiming_one_resource(
    tmp_path: Path, capsys
) -> None:
    """Required (Sol f7676fb1): a second, differently coded claim over a
    resource refuses; it can never overwrite the legitimate mapping."""
    rendered, agents, _ = _real_install(tmp_path, capsys)
    entries = _journal_entries(rendered)
    plist = next(e for e in entries if e["code"] == "mutate_install_plist")
    entries.append(
        {
            "code": "mutate_bootstrap",
            "resource": plist["resource"],
            "state": "installed",
            "identity": plist["identity"],
        }
    )
    payload = _write_journal(rendered, entries)

    _refused_uninstall_before_any_command(rendered, agents, capsys, payload)


def test_validate_journal_claims_refuses_duplicate_resource_under_known_codes() -> None:
    expected = {("a", "r"): "x" * 64, ("b", "r"): "x" * 64}
    entries = [
        {"code": "a", "resource": "r", "state": "installed", "identity": "x" * 64},
        {"code": "b", "resource": "r", "state": "installed", "identity": "x" * 64},
    ]
    with pytest.raises(lifecycle.ForeignJournal):
        lifecycle.validate_journal_claims(entries, expected, require_plan_identity=True)
    with pytest.raises(lifecycle.ForeignJournal):
        lifecycle.validate_journal_claims(
            entries, expected, require_plan_identity=False
        )


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(
            lambda entry, tmp: entry.update(
                resource=str(tmp / "elsewhere" / Path(entry["resource"]).name)
            ),
            id="known-code-resource-not-in-plan",
        ),
        pytest.param(
            lambda entry, tmp: entry.update(identity="0" * 64),
            id="known-code-identity-not-in-plan",
        ),
        pytest.param(
            lambda entry, tmp: entry.pop("identity"),
            id="installed-without-identity",
        ),
    ],
)
def test_uninstall_refuses_known_code_with_resource_or_identity_not_emitted_by_plan(
    tmp_path: Path, capsys, mutate
) -> None:
    """Required (Sol f7676fb1): a known code cannot smuggle a resource or an
    identity the exact install plan never emitted."""
    rendered, agents, _ = _real_install(tmp_path, capsys)
    entries = _journal_entries(rendered)
    plist = next(e for e in entries if e["code"] == "mutate_install_plist")
    mutate(plist, tmp_path)
    payload = _write_journal(rendered, entries)

    _refused_uninstall_before_any_command(rendered, agents, capsys, payload)


def test_uninstall_refuses_foreign_journal_without_execute_too(
    tmp_path: Path, capsys
) -> None:
    """Even a dry run builds nothing from a foreign journal."""
    rendered, agents, _ = _real_install(tmp_path, capsys)
    entries = _journal_entries(rendered)
    entries[0]["code"] = "mutate_widget"
    _write_journal(rendered, entries)
    args = _uninstall_args(rendered, agents)
    assert cli._deploy_uninstall(args, runner=PoisonedRunner()) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["executed"] is False
    assert report["refusal_code"] == "journal_foreign_entries"
    assert report["records"] == []


def test_cli_deploy_uninstall_refuses_journal_unrecoverable_before_any_command(
    tmp_path: Path, capsys
) -> None:
    """A malformed on-disk journal refuses before a single probe or
    mutation runs, and never crashes the CLI."""
    (tmp_path / "install-journal.json").write_text("not json")
    args = cli._parser().parse_args(
        ["deploy-uninstall", *_spec_flags(tmp_path), "--execute"]
    )
    runner = PoisonedRunner()
    assert cli._deploy_uninstall(args, runner=runner) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["completed"] is False
    assert report["refusal_code"] == "journal_unrecoverable"
    assert report["records"] == []
    assert report["compensations"] == []
    assert report["residual_codes"] == []


def test_cli_full_install_then_uninstall_round_trip(tmp_path: Path, capsys) -> None:
    import argparse

    # Render with the exact same (tmp-rooted) binary path the CLI flags
    # below install to: the rendered plist's ProgramArguments embeds the
    # binary path, so the artifact and the CLI-built plan must agree on
    # it for uninstall's content-identity guard to recognize its own
    # install.
    rendered = tmp_path / "rendered"
    agents = tmp_path / "agents"
    agents.mkdir()
    inventory = standard_inventory(
        binary=PurePosixPath(_fs_binary(rendered)),
        config_repo=CONFIG_REPO,
        state_dir=STATE_DIR,
        log_dir=LOG_DIR,
    )
    render_artifacts(
        inventory,
        rendered,
        console_port=8787,
        bootstrap=_bootstrap_script(),
        harness=_cli_harness_script(_fs_binary(rendered)),
    )
    runner = _fs_runner(rendered)
    install_args = cli._parser().parse_args(
        ["deploy-install", *_fs_cli_flags(rendered, agents), "--execute"]
    )
    assert cli._deploy_install(install_args, runner=runner) == 0
    capsys.readouterr()

    bootstrap_path = Path(_fs_binary(rendered))
    assert bootstrap_path.exists()
    harness_path = Path(
        cli._deploy_harness_target(argparse.Namespace(binary=_fs_binary(rendered)))
    )
    assert harness_path.exists()
    journal_path = rendered / "install-journal.json"
    assert journal_path.exists()

    runner.script(serve_reset_argv(), RunResult(returncode=0, stdout="", stderr=""))
    uninstall_args = cli._parser().parse_args(
        ["deploy-uninstall", *_fs_cli_flags(rendered, agents), "--execute"]
    )
    assert cli._deploy_uninstall(uninstall_args, runner=runner) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["completed"] is True
    assert report["refusal_code"] is None
    assert report["bootstrap_target"] == _fs_binary(rendered)

    assert not bootstrap_path.exists()
    assert not harness_path.exists()
    for label in LABELS:
        assert not (agents / f"{label}.plist").exists()
        assert label not in runner.loaded
    assert not journal_path.exists()

    runner.script(
        serve_status_argv(), RunResult(returncode=0, stdout=ABSENT_SERVE, stderr="")
    )
    runner.script(
        funnel_status_argv(),
        RunResult(returncode=0, stdout="No serve config", stderr=""),
    )
    status_args = cli._parser().parse_args(
        ["deploy-status", *_fs_cli_flags(rendered, agents), "--execute"]
    )
    assert cli._deploy_status(status_args, runner=runner) == 0
    status_report = json.loads(capsys.readouterr().out)
    assert status_report["completed"] is True
    assert status_report["refusal_code"] is None
    assert status_report["bootstrap_target"] == _fs_binary(rendered)


def test_cli_deploy_fleet_photon_never_owns_the_bootstrap(
    tmp_path: Path, capsys
) -> None:
    """INFRA-179 (Sol 17db1dc8 packet 2): through the real CLI, the Photon
    fleet's install only proves the shared launcher exists, its uninstall
    never removes it, and its status reports it as shared."""

    code = cli.main(["deploy-install", *_spec_flags(tmp_path), "--fleet", "photon"])
    assert code == 0
    install_codes = [
        step["code"] for step in json.loads(capsys.readouterr().out)["plan"]
    ]
    assert "mutate_install_bootstrap" not in install_codes
    assert "probe_bootstrap_state" not in install_codes
    assert install_codes.count("probe_bootstrap_shared") == 1

    code = cli.main(["deploy-uninstall", *_spec_flags(tmp_path), "--fleet", "photon"])
    assert code == 0
    uninstall_codes = [
        step["code"] for step in json.loads(capsys.readouterr().out)["plan"]
    ]
    assert "mutate_remove_bootstrap" not in uninstall_codes
    assert "probe_bootstrap_identity" not in uninstall_codes

    code = cli.main(["deploy-status", *_spec_flags(tmp_path), "--fleet", "photon"])
    assert code == 0
    status_codes = [
        step["code"] for step in json.loads(capsys.readouterr().out)["plan"]
    ]
    assert "probe_bootstrap_shared_absent" in status_codes
    assert "probe_bootstrap_absent" not in status_codes

    code = cli.main(["deploy-install", *_spec_flags(tmp_path)])
    assert code == 0
    standard_codes = [
        step["code"] for step in json.loads(capsys.readouterr().out)["plan"]
    ]
    assert "mutate_install_bootstrap" in standard_codes


def test_cli_suffixed_standard_fleet_never_owns_the_bootstrap(
    tmp_path: Path, capsys
) -> None:
    """A proof fleet installed beside production shares but never owns its launcher."""

    flags = [*_spec_flags(tmp_path), "--label-suffix=-proof"]
    expected = {
        "deploy-install": "probe_bootstrap_shared",
        "deploy-status": "probe_bootstrap_shared_absent",
    }
    for command in ("deploy-install", "deploy-uninstall", "deploy-status"):
        assert cli.main([command, *flags]) == 0
        codes = [step["code"] for step in json.loads(capsys.readouterr().out)["plan"]]
        assert "mutate_install_bootstrap" not in codes
        assert "mutate_remove_bootstrap" not in codes
        if command in expected:
            assert expected[command] in codes


# ---------------------------------------------------------------------------
# INFRA-341: the `harness` launcher, rendered and installed through deploy
# exactly like `hermes-bootstrap`, the second owned launcher it hands off to.
# ---------------------------------------------------------------------------


def _harness_script(*, bootstrap: PurePosixPath = BINARY) -> str:
    return render_harness(
        bootstrap=bootstrap,
        orchestrator_label=LABELS[0],
        operations_label=LABELS[1],
        launch_agents_dir=AGENTS_DIR,
    )


def _fs_harness_binary(rendered: Path) -> str:
    """A writable harness-install target beside the rendered dir."""
    bin_dir = rendered.parent / "local-bin"
    bin_dir.mkdir(exist_ok=True)
    return str(bin_dir / "harness")


def test_render_harness_is_deterministic_and_secret_free() -> None:
    first = _harness_script()
    second = _harness_script()
    assert first == second
    assert first.startswith("#!/bin/sh\n")
    lowered = first.lower()
    for term in FORBIDDEN_ARTIFACT_TERMS:
        assert term not in lowered, term


def test_render_harness_never_kills_a_running_job_and_never_resumes() -> None:
    script = _harness_script()
    assert "kickstart -k" not in script
    assert "launchctl kickstart" in script
    assert "launchctl bootstrap" in script
    assert "system-resume" not in script
    # Sol correction a2dcdd61, packet 1: the launcher must never call the
    # fence-taking `ensure` -- only the non-mutating `focus`, waiting up
    # to 90s for the daemon's own reconciliation to commit a binding.
    assert "orchestrator-workspace ensure" not in script
    assert "orchestrator-workspace focus --wait 90 --json" in script
    assert script.rstrip().endswith(
        f"exec {BINARY} orchestrator-workspace focus --wait 90 --json"
    )
    # Dependency order: the orchestrator daemon is ensured before operations.
    assert script.index(LABELS[0]) < script.index(LABELS[1])


def test_render_harness_waits_bounded_for_the_console_healthz() -> None:
    script = _harness_script()
    assert "http://127.0.0.1:8787/healthz" in script
    assert 'if [ "$code" = "200" ]' in script
    assert "exit 1" in script


def test_render_harness_rejects_an_unsafe_port() -> None:
    with pytest.raises(UnsafeServiceSpec):
        render_harness(
            bootstrap=BINARY,
            orchestrator_label=LABELS[0],
            operations_label=LABELS[1],
            launch_agents_dir=AGENTS_DIR,
            console_port=70000,
        )


def test_render_harness_ensure_running_fails_fast_on_nonzero_launchctl() -> None:
    """Packet 2: a kickstart/bootstrap failure must propagate its exact
    exit status with a clear stderr line naming the label and step,
    rather than being silently overwritten by the next command's own
    status (no bare reliance on `set -e` alone)."""
    script = _harness_script()
    assert "status=$?" in script
    assert 'if [ "$status" -ne 0 ]; then' in script
    assert 'exit "$status"' in script
    assert "launchctl kickstart failed for $label" in script
    assert "launchctl bootstrap failed for $label" in script


def test_render_harness_has_a_real_postcondition_after_health_wait() -> None:
    """Packet 2: proving both jobs operable (not just a 200 from
    /healthz, which a stale/unrelated responder could also produce)
    requires `launchctl print` to both succeed AND show the job
    actually running -- the exact `state = running` / `pid = <n>`
    fields real `launchctl print` output carries on this macOS."""
    script = _harness_script()
    assert "require_operable" in script
    assert "state = running" in script
    assert "pid = [0-9]+" in script
    # The postcondition never kills or restarts a healthy or unhealthy
    # job -- its function body only observes via a read-only
    # `launchctl print`, never a `kickstart` or `bootstrap` call.
    require_operable_body = script.split("require_operable() {", 1)[1].split(
        "\n}\n", 1
    )[0]
    assert "kickstart" not in require_operable_body
    assert 'bootstrap "gui/$user_id"' not in require_operable_body
    assert "launchctl print" in require_operable_body
    # Ordering: postcondition calls follow the health wait and precede
    # the final exec hand-off.
    health_index = script.index("if ! wait_healthy")
    postcondition_index = script.index('require_operable "' + LABELS[0])
    # INFRA-603: the argument-dispatch `exec` precedes the bring-up; the
    # bring-up's own hand-off is the LAST exec.
    exec_index = script.rindex("exec ")
    assert health_index < postcondition_index < exec_index


# ---------------------------------------------------------------------------
# Shell-level execution tests: the rendered `harness` script is a real POSIX
# `sh` program. These tests run it for real under a temp PATH -- `launchctl`,
# `curl`, `sleep`, `id`, and `hermes-bootstrap` are stub scripts, either
# passed directly as the `bootstrap` argument (an absolute path, exactly as
# production passes an absolute installed-binary path) or placed at
# `$HOME/.local/bin`, the one writable, test-controllable directory in the
# fixed, script-exported `BOOTSTRAP_PATH` list (every other directory in
# that list is a real system path this suite must never write to). Real
# `launchctl` mutations are NEVER invoked against the live machine: the
# stub `launchctl` never calls through to the real binary.
# ---------------------------------------------------------------------------


def _write_stub(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def _harness_execution_env(tmp_path: Path, *, log: Path) -> tuple[dict, Path]:
    """A minimal, isolated environment: HOME under tmp_path (so
    `$HOME/.local/bin` is writable and test-owned) and a bare PATH so
    only the script's own exported PATH (rooted at that HOME) resolves
    anything. Returns (env, stub_dir)."""
    home = tmp_path / "home"
    stub_dir = home / ".local" / "bin"
    stub_dir.mkdir(parents=True)
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    log.write_text("")
    return env, stub_dir


def _run_harness(script: str, tmp_path: Path, env: dict) -> subprocess.CompletedProcess:
    script_path = tmp_path / "harness"
    script_path.write_text(script)
    script_path.chmod(0o755)
    return subprocess.run(
        ["/bin/sh", str(script_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )


def _stub_calls(log: Path) -> list[str]:
    if not log.exists():
        return []
    return [line for line in log.read_text().splitlines() if line]


_RUNNING_LAUNCHCTL_PRINT = (
    "if [ \"$1\" = print ]; then echo 'state = running'; "
    "printf '\\tpid = 4242\\n'; exit 0; fi\n"
    "exit 0\n"
)


def test_shell_execution_execs_focus_never_ensure_with_exact_argv(
    tmp_path: Path,
) -> None:
    """Packet 1: the rendered script, run for real, execs
    `orchestrator-workspace focus --wait 90 --json` (never `ensure`),
    and the launcher's own exit status and printed output are exactly
    the focus command's -- proven by a stub `hermes-bootstrap` that
    records its exact argv and prints then exits with a chosen code."""
    log = tmp_path / "calls.log"
    env, stub_dir = _harness_execution_env(tmp_path, log=log)
    _write_stub(stub_dir / "launchctl", _RUNNING_LAUNCHCTL_PRINT)
    _write_stub(stub_dir / "curl", "printf 200\n")
    _write_stub(stub_dir / "id", "echo 501\n")
    _write_stub(stub_dir / "sleep", "exit 0\n")
    bootstrap = tmp_path / "hermes-bootstrap"
    _write_stub(
        bootstrap,
        f'echo "hermes-bootstrap $*" >> "{log}"\n'
        'echo \'{"code": "ok", "focused": true}\'\n'
        "exit 0\n",
    )
    script = render_harness(
        bootstrap=PurePosixPath(str(bootstrap)),
        orchestrator_label=LABELS[0],
        operations_label=LABELS[1],
        launch_agents_dir=AGENTS_DIR,
    )
    result = _run_harness(script, tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == '{"code": "ok", "focused": true}'
    calls = _stub_calls(log)
    focus_calls = [call for call in calls if call.startswith("hermes-bootstrap")]
    assert focus_calls == [
        "hermes-bootstrap orchestrator-workspace focus --wait 90 --json"
    ]
    assert not any("ensure" in call for call in calls)


def test_shell_execution_orchestrator_kickstart_failure_exits_before_curl_and_focus(
    tmp_path: Path,
) -> None:
    log = tmp_path / "calls.log"
    env, stub_dir = _harness_execution_env(tmp_path, log=log)
    _write_stub(
        stub_dir / "launchctl",
        f'echo "launchctl $*" >> "{log}"\n'
        'if [ "$1" = print ]; then echo "state = running"; '
        'printf "\\tpid = 1\\n"; exit 0; fi\n'
        'if [ "$1" = kickstart ]; then\n'
        f'  case "$2" in *{LABELS[0]}) exit 9 ;; esac\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
    )
    _write_stub(stub_dir / "curl", f'echo "curl $*" >> "{log}"\nprintf 200\n')
    _write_stub(stub_dir / "id", "echo 501\n")
    _write_stub(stub_dir / "sleep", "exit 0\n")
    bootstrap = tmp_path / "hermes-bootstrap"
    _write_stub(bootstrap, f'echo "hermes-bootstrap $*" >> "{log}"\nexit 0\n')
    script = render_harness(
        bootstrap=PurePosixPath(str(bootstrap)),
        orchestrator_label=LABELS[0],
        operations_label=LABELS[1],
        launch_agents_dir=AGENTS_DIR,
    )
    result = _run_harness(script, tmp_path, env)
    assert result.returncode == 9
    assert LABELS[0] in result.stderr
    calls = _stub_calls(log)
    assert not any(call.startswith("curl") for call in calls)
    assert not any(call.startswith("hermes-bootstrap") for call in calls)


def test_shell_execution_operations_bootstrap_failure_exits_even_with_200_health(
    tmp_path: Path,
) -> None:
    log = tmp_path / "calls.log"
    env, stub_dir = _harness_execution_env(tmp_path, log=log)
    # Orchestrator label is already loaded+running; operations is not
    # loaded, and its `launchctl bootstrap` refuses.
    _write_stub(
        stub_dir / "launchctl",
        f'echo "launchctl $*" >> "{log}"\n'
        'if [ "$1" = print ]; then\n'
        f'  case "$2" in *{LABELS[0]}) echo "state = running"; '
        'printf "\\tpid = 1\\n"; exit 0 ;; esac\n'
        "  exit 113\n"
        "fi\n"
        'if [ "$1" = bootstrap ]; then exit 5; fi\n'
        "exit 0\n",
    )
    _write_stub(stub_dir / "curl", f'echo "curl $*" >> "{log}"\nprintf 200\n')
    _write_stub(stub_dir / "id", "echo 501\n")
    _write_stub(stub_dir / "sleep", "exit 0\n")
    bootstrap = tmp_path / "hermes-bootstrap"
    _write_stub(bootstrap, f'echo "hermes-bootstrap $*" >> "{log}"\nexit 0\n')
    script = render_harness(
        bootstrap=PurePosixPath(str(bootstrap)),
        orchestrator_label=LABELS[0],
        operations_label=LABELS[1],
        launch_agents_dir=AGENTS_DIR,
    )
    result = _run_harness(script, tmp_path, env)
    assert result.returncode == 5
    assert LABELS[1] in result.stderr
    calls = _stub_calls(log)
    # The failure is fatal before the health wait ever runs `curl`, even
    # though the stub curl is scripted to answer 200.
    assert not any(call.startswith("curl") for call in calls)
    assert not any(call.startswith("hermes-bootstrap") for call in calls)


@pytest.mark.parametrize(
    "orchestrator_loaded,operations_loaded",
    [(True, True), (True, False), (False, False)],
    ids=[
        "both-loaded-running",
        "orchestrator-loaded-operations-unloaded",
        "both-unloaded",
    ],
)
def test_shell_execution_proceeds_in_dependency_order_then_health_then_postcondition(
    tmp_path: Path, orchestrator_loaded: bool, operations_loaded: bool
) -> None:
    """`ensure_running`'s kickstart-vs-bootstrap branch depends only on
    whether `launchctl print` exits zero (loaded) -- a loaded-but-stopped
    job takes the exact same kickstart branch as a loaded-running one, so
    varying `loaded`/`unloaded` per label here exercises both branches.
    All cases proceed: ensure(orchestrator), ensure(operations), health
    wait, postcondition(orchestrator), postcondition(operations), then
    the exact focus argv."""
    log = tmp_path / "calls.log"
    env, stub_dir = _harness_execution_env(tmp_path, log=log)
    loaded_dir = tmp_path / "loaded"
    loaded_dir.mkdir()
    initially_loaded = {LABELS[0]: orchestrator_loaded, LABELS[1]: operations_loaded}
    for label, is_loaded in initially_loaded.items():
        if is_loaded:
            (loaded_dir / label).touch()
    # A stateful stub: `bootstrap`/`kickstart` marks a label loaded+running
    # (mirroring real launchctl), so `require_operable`'s later `print`
    # sees the effect of the earlier `ensure_running` call in this same
    # run, exactly like the real daemon does.
    _write_stub(
        stub_dir / "launchctl",
        f'echo "launchctl $*" >> "{log}"\n'
        f'marker_dir="{loaded_dir}"\n'
        'if [ "$1" = print ]; then\n'
        '  label=$(basename "$2")\n'
        '  if [ -f "$marker_dir/$label" ]; then\n'
        '    echo "state = running"\n'
        '    printf "\\tpid = 1\\n"\n'
        "    exit 0\n"
        "  fi\n"
        "  exit 113\n"
        "fi\n"
        'if [ "$1" = kickstart ]; then\n'
        '  label=$(basename "$2")\n'
        '  touch "$marker_dir/$label"\n'
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = bootstrap ]; then\n'
        '  label=$(basename "$3" .plist)\n'
        '  touch "$marker_dir/$label"\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
    )
    _write_stub(stub_dir / "curl", f'echo "curl $*" >> "{log}"\nprintf 200\n')
    _write_stub(stub_dir / "id", "echo 501\n")
    _write_stub(stub_dir / "sleep", "exit 0\n")
    bootstrap = tmp_path / "hermes-bootstrap"
    _write_stub(
        bootstrap,
        f'echo "hermes-bootstrap $*" >> "{log}"\necho \'{{"code": "ok"}}\'\nexit 0\n',
    )
    script = render_harness(
        bootstrap=PurePosixPath(str(bootstrap)),
        orchestrator_label=LABELS[0],
        operations_label=LABELS[1],
        launch_agents_dir=AGENTS_DIR,
    )
    result = _run_harness(script, tmp_path, env)
    assert result.returncode == 0, result.stderr
    calls = _stub_calls(log)
    # The postcondition's `launchctl print` calls (two per label: one
    # from ensure_running, one from require_operable) all show running,
    # since every label was proven running by the time bootstrap/kickstart
    # returns in this stub. Ordering: health check precedes the exec.
    curl_index = next(i for i, call in enumerate(calls) if call.startswith("curl"))
    focus_index = next(
        i for i, call in enumerate(calls) if call.startswith("hermes-bootstrap")
    )
    assert curl_index < focus_index
    assert calls[-1] == "hermes-bootstrap orchestrator-workspace focus --wait 90 --json"
    # Dependency order preserved in both phases: the ensure phase (before
    # the health wait's first `curl`) touches the orchestrator label
    # before the operations label, and so does the postcondition phase
    # (between the health wait and the focus hand-off).
    ensure_calls = calls[:curl_index]
    postcondition_calls = calls[curl_index + 1 : focus_index]
    for phase in (ensure_calls, postcondition_calls):
        orchestrator_index = next(
            i for i, call in enumerate(phase) if LABELS[0] in call
        )
        operations_index = next(i for i, call in enumerate(phase) if LABELS[1] in call)
        assert orchestrator_index < operations_index


def test_shell_execution_postcondition_failure_exits_before_focus(
    tmp_path: Path,
) -> None:
    """A job that answers `launchctl print` (loaded) but never reaches
    `state = running` / a `pid` -- e.g. a stale process still answering
    the health port while the real job failed to start -- must fail the
    launcher before it ever hands off to focus."""
    log = tmp_path / "calls.log"
    env, stub_dir = _harness_execution_env(tmp_path, log=log)
    _write_stub(
        stub_dir / "launchctl",
        f'echo "launchctl $*" >> "{log}"\n'
        'if [ "$1" = print ]; then echo "state = starting"; exit 0; fi\n'
        "exit 0\n",
    )
    _write_stub(stub_dir / "curl", f'echo "curl $*" >> "{log}"\nprintf 200\n')
    _write_stub(stub_dir / "id", "echo 501\n")
    _write_stub(stub_dir / "sleep", "exit 0\n")
    bootstrap = tmp_path / "hermes-bootstrap"
    _write_stub(bootstrap, f'echo "hermes-bootstrap $*" >> "{log}"\nexit 0\n')
    script = render_harness(
        bootstrap=PurePosixPath(str(bootstrap)),
        orchestrator_label=LABELS[0],
        operations_label=LABELS[1],
        launch_agents_dir=AGENTS_DIR,
    )
    result = _run_harness(script, tmp_path, env)
    assert result.returncode != 0
    assert LABELS[0] in result.stderr
    calls = _stub_calls(log)
    assert any(call.startswith("curl") for call in calls)
    assert not any(call.startswith("hermes-bootstrap") for call in calls)


def _install_plan_with_harness(**overrides):
    kwargs = dict(
        rendered_dir=RENDERED,
        launch_agents_dir=AGENTS_DIR,
        uid=UID,
        console_port=8787,
        harness_target=HARNESS_TARGET,
        harness_identity=HARNESS_IDENTITY,
    )
    kwargs.update(overrides)
    return plan_install(_inventory(), **kwargs)


def test_install_plan_probes_harness_before_its_own_mutation() -> None:
    steps = _install_plan_with_harness()
    codes = [step.code for step in steps]
    assert codes.count("probe_harness_state") == 1
    assert codes.count("mutate_install_harness") == 1
    probe_index = codes.index("probe_harness_state")
    mutate_index = codes.index("mutate_install_harness")
    assert probe_index < mutate_index
    first_mutate = next(
        index for index, step in enumerate(steps) if step.kind == "mutate"
    )
    assert all(step.kind == "probe" for step in steps[:first_mutate])
    harness_probe = steps[probe_index]
    assert harness_probe.argv == ("shasum", "-a", "256", str(HARNESS_TARGET))
    assert harness_probe.identity == HARNESS_IDENTITY
    harness_mutate = steps[mutate_index]
    assert harness_mutate.argv == (
        "cp",
        str(RENDERED / HARNESS_FILENAME),
        str(HARNESS_TARGET),
    )
    assert harness_mutate.compensation_argv == ("rm", str(HARNESS_TARGET))
    assert harness_mutate.compensation_code == "compensate_remove_harness"
    assert harness_mutate.reconcile_argv == ("test", "-e", str(HARNESS_TARGET))
    assert harness_mutate.reconcile_code == "reconcile_install_harness"
    assert harness_mutate.resource == str(HARNESS_TARGET)
    assert harness_mutate.identity == HARNESS_IDENTITY
    assert harness_mutate.identity_argv == ("shasum", "-a", "256", str(HARNESS_TARGET))
    assert harness_mutate.identity_code == "identity_install_harness"


def test_install_plan_with_bootstrap_and_harness_orders_launcher_steps_together() -> (
    None
):
    """Sol correction a2dcdd61, packet 4: both launcher probes precede
    BOTH launcher mutations -- a harness conflict discovered by
    ``probe_harness_state`` must never be preceded by the bootstrap's own
    ``cp`` having already run."""
    steps = plan_install(
        _inventory(),
        rendered_dir=RENDERED,
        launch_agents_dir=AGENTS_DIR,
        uid=UID,
        console_port=8787,
        bootstrap_target=BINARY,
        bootstrap_identity="a" * 64,
        harness_target=HARNESS_TARGET,
        harness_identity=HARNESS_IDENTITY,
    )
    assert [step.code for step in steps] == [
        "probe_entrypoint",
        "probe_entrypoint",
        "probe_plutil_lint",
        "probe_plutil_lint",
        "probe_plist_absent",
        "probe_plist_absent",
        "probe_label_absent",
        "probe_label_absent",
        "probe_serve_state_pre",
        "probe_funnel_state",
        "probe_bootstrap_state",
        "probe_harness_state",
        "mutate_install_bootstrap",
        "mutate_install_harness",
        "mutate_install_plist",
        "mutate_bootstrap",
        "mutate_install_plist",
        "mutate_bootstrap",
    ]


def test_standard_plans_are_unchanged_when_harness_target_is_left_default() -> None:
    """Pin: leaving ``harness_target`` at its default (``None``) must
    reproduce today's plans byte-for-byte, exactly like the
    ``bootstrap_owner`` default already does for the bootstrap."""
    inventory = _inventory()
    install_kwargs = dict(
        rendered_dir=RENDERED,
        launch_agents_dir=AGENTS_DIR,
        uid=UID,
        console_port=8787,
    )
    assert plan_install(inventory, **install_kwargs) == plan_install(
        inventory, harness_owner=True, **install_kwargs
    )
    uninstall_kwargs = dict(
        launch_agents_dir=AGENTS_DIR,
        uid=UID,
        console_port=8787,
        rendered_dir=RENDERED,
    )
    assert plan_uninstall(inventory, **uninstall_kwargs) == plan_uninstall(
        inventory, harness_owner=True, **uninstall_kwargs
    )
    status_kwargs = dict(uid=UID, console_port=8787)
    assert plan_status(inventory, **status_kwargs) == plan_status(
        inventory, harness_owner=True, **status_kwargs
    )


def test_install_happy_path_installs_harness_alongside_bootstrap() -> None:
    runner = _happy_install_runner()
    runner.script(
        ("shasum", "-a", "256", str(HARNESS_TARGET)),
        RunResult(returncode=1, stdout="", stderr="No such file"),
    )
    steps = _install_plan_with_harness()
    report = execute_plan(steps, runner, console_port=8787)
    assert report.completed is True, report.refusal_code
    assert (
        "cp",
        str(RENDERED / HARNESS_FILENAME),
        str(HARNESS_TARGET),
    ) in runner.calls


def test_install_refuses_harness_conflict_before_any_mutation() -> None:
    runner = _happy_install_runner()
    runner.script(
        ("shasum", "-a", "256", str(HARNESS_TARGET)),
        RunResult(
            returncode=0,
            stdout=f"{'c' * 64}  {HARNESS_TARGET}\n",
            stderr="",
        ),
    )
    steps = _install_plan_with_harness()
    report = execute_plan(steps, runner, console_port=8787)
    assert report.completed is False
    assert report.refusal_code == "harness_conflict"
    assert not any(call[0] == "cp" for call in runner.calls)


def test_photon_install_plan_never_claims_the_harness() -> None:
    steps = plan_install(
        photon_inventory(
            binary=BINARY, config_repo=CONFIG_REPO, state_dir=STATE_DIR, log_dir=LOG_DIR
        ),
        rendered_dir=RENDERED,
        launch_agents_dir=AGENTS_DIR,
        uid=UID,
        console_port=8787,
        bootstrap_target=BINARY,
        bootstrap_identity="a" * 64,
        harness_target=HARNESS_TARGET,
        harness_identity=HARNESS_IDENTITY,
        manage_serve=False,
        bootstrap_owner=False,
        harness_owner=False,
    )
    codes = [step.code for step in steps]
    assert "mutate_install_harness" not in codes
    assert "probe_harness_state" not in codes
    assert codes.count("probe_harness_shared") == 1
    probe = next(step for step in steps if step.code == "probe_harness_shared")
    assert probe.kind == "probe"
    assert probe.argv == ("shasum", "-a", "256", str(HARNESS_TARGET))
    assert probe.identity == HARNESS_IDENTITY
    assert all(
        step.resource != str(HARNESS_TARGET) for step in steps if step.kind == "mutate"
    )

    # Refuses fail-closed, before any mutation, when the shared harness a
    # standard-fleet install would have put there does not exist.
    runner = FakeRunner()
    runner.script(
        (str(RENDERED / "hermes-bootstrap"), "photon-gateway", "--help"),
        RunResult(returncode=0, stdout="usage", stderr=""),
    )
    runner.script(
        ("plutil", "-lint", str(RENDERED / f"{PHOTON_LABEL}.plist")),
        RunResult(returncode=0, stdout="OK", stderr=""),
    )
    runner.script(
        ("test", "-e", str(AGENTS_DIR / f"{PHOTON_LABEL}.plist")),
        RunResult(returncode=1, stdout="", stderr=""),
    )
    runner.script(
        ("launchctl", "print", f"gui/{UID}/{PHOTON_LABEL}"),
        RunResult(returncode=113, stdout="", stderr="not found"),
    )
    runner.script(
        ("shasum", "-a", "256", str(BINARY)),
        RunResult(returncode=0, stdout=f"{'a' * 64}  {BINARY}\n", stderr=""),
    )
    runner.script(
        ("shasum", "-a", "256", str(HARNESS_TARGET)),
        RunResult(returncode=1, stdout="", stderr="No such file or directory"),
    )
    report = execute_plan(steps, runner, console_port=8787)
    assert report.completed is False
    assert report.refusal_code == "harness_missing"
    assert not any(call[0] in {"cp"} for call in runner.calls)


def test_status_plan_with_harness_target_probes_absence() -> None:
    steps = plan_status(
        _inventory(),
        uid=UID,
        console_port=8787,
        harness_target=HARNESS_TARGET,
    )
    codes = [step.code for step in steps]
    assert "probe_harness_absent" in codes
    assert "probe_harness_shared_absent" not in codes
    harness_step = next(step for step in steps if step.code == "probe_harness_absent")
    assert harness_step.argv == ("shasum", "-a", "256", str(HARNESS_TARGET))


def test_status_plan_with_non_owning_harness_uses_shared_absent_code() -> None:
    steps = plan_status(
        _inventory(),
        uid=UID,
        console_port=8787,
        harness_target=HARNESS_TARGET,
        harness_owner=False,
    )
    codes = {step.code for step in steps}
    assert "probe_harness_shared_absent" in codes
    assert "probe_harness_absent" not in codes


def test_render_artifacts_writes_harness_file(tmp_path: Path) -> None:
    output = tmp_path / "rendered"
    harness_script = render_harness(
        bootstrap=PurePosixPath(str(output / "hermes-bootstrap")),
        orchestrator_label=LABELS[0],
        operations_label=LABELS[1],
        launch_agents_dir=AGENTS_DIR,
    )
    paths = render_artifacts(
        _inventory(), output, console_port=8787, harness=harness_script
    )
    harness_path = output / HARNESS_FILENAME
    assert harness_path in paths
    assert harness_path.read_text() == harness_script
    assert harness_path.stat().st_mode & 0o777 == 0o755
    blob = harness_path.read_bytes().lower()
    for term in FORBIDDEN_ARTIFACT_TERMS:
        assert term.encode() not in blob, term


def _fs_full_install_with_logs_and_harness(
    tmp_path: Path,
) -> tuple[Path, Path, Path, tuple, str, str, FilesystemRunner]:
    """Like ``_fs_full_install_with_logs`` but also installs the harness
    launcher beside the bootstrap, at a distinct writable tmp path.

    Returns (rendered, agents, logs, inventory, bootstrap_identity,
    harness_identity, runner).
    """
    rendered = tmp_path / "rendered"
    agents = tmp_path / "agents"
    logs = tmp_path / "logs"
    agents.mkdir()
    logs.mkdir()
    bootstrap_script = _bootstrap_script()
    harness_script = render_harness(
        bootstrap=PurePosixPath(_fs_binary(rendered)),
        orchestrator_label=LABELS[0],
        operations_label=LABELS[1],
        launch_agents_dir=PurePosixPath(agents),
    )
    inventory = standard_inventory(
        binary=PurePosixPath(_fs_binary(rendered)),
        config_repo=CONFIG_REPO,
        state_dir=STATE_DIR,
        log_dir=PurePosixPath(str(logs)),
    )
    render_artifacts(
        inventory,
        rendered,
        console_port=8787,
        bootstrap=bootstrap_script,
        harness=harness_script,
    )
    runner = _fs_runner(rendered)
    bootstrap_identity = hashlib.sha256(bootstrap_script.encode("utf-8")).hexdigest()
    harness_identity = hashlib.sha256(harness_script.encode("utf-8")).hexdigest()
    install_steps = plan_install(
        inventory,
        rendered_dir=PurePosixPath(rendered),
        launch_agents_dir=PurePosixPath(agents),
        uid=UID,
        console_port=8787,
        bootstrap_target=PurePosixPath(_fs_binary(rendered)),
        bootstrap_identity=bootstrap_identity,
        harness_target=PurePosixPath(_fs_harness_binary(rendered)),
        harness_identity=harness_identity,
    )
    journal = lifecycle.FileMutationJournal(rendered / "install-journal.json")
    report = execute_plan(install_steps, runner, console_port=8787, journal=journal)
    assert report.completed is True, report.refusal_code
    return (
        rendered,
        agents,
        logs,
        inventory,
        bootstrap_identity,
        harness_identity,
        runner,
    )


def _fs_uninstall_steps_with_harness(
    rendered: Path,
    agents: Path,
    inventory,
    bootstrap_identity: str,
    harness_identity: str,
    **overrides,
):
    kwargs = dict(
        launch_agents_dir=PurePosixPath(agents),
        uid=UID,
        console_port=8787,
        rendered_dir=PurePosixPath(rendered),
        bootstrap_target=PurePosixPath(_fs_binary(rendered)),
        bootstrap_identity=bootstrap_identity,
        harness_target=PurePosixPath(_fs_harness_binary(rendered)),
        harness_identity=harness_identity,
        owned_identities=_journal_owned_identities(rendered),
    )
    kwargs.update(overrides)
    return plan_uninstall(inventory, **kwargs)


def test_full_uninstall_removes_the_owned_harness_and_nothing_foreign(
    tmp_path: Path,
) -> None:
    rendered, agents, _logs, inventory, bootstrap_identity, harness_identity, runner = (
        _fs_full_install_with_logs_and_harness(tmp_path)
    )
    harness_path = Path(_fs_harness_binary(rendered))
    assert harness_path.exists()

    runner.script(serve_reset_argv(), RunResult(returncode=0, stdout="", stderr=""))
    steps = _fs_uninstall_steps_with_harness(
        rendered, agents, inventory, bootstrap_identity, harness_identity
    )
    assert "mutate_remove_harness" in {step.code for step in steps}
    report = execute_plan(steps, runner, console_port=8787)
    assert report.completed is True, report.refusal_code
    assert not harness_path.exists()
    assert not Path(_fs_binary(rendered)).exists()
    for label in LABELS:
        assert not (agents / f"{label}.plist").exists()

    runner.script(
        serve_status_argv(), RunResult(returncode=0, stdout=ABSENT_SERVE, stderr="")
    )
    runner.script(
        funnel_status_argv(),
        RunResult(returncode=0, stdout="No serve config", stderr=""),
    )
    status_steps = plan_status(
        inventory,
        uid=UID,
        console_port=8787,
        bootstrap_target=PurePosixPath(_fs_binary(rendered)),
        rendered_dir=PurePosixPath(rendered),
        harness_target=PurePosixPath(_fs_harness_binary(rendered)),
    )
    status_report = execute_plan(status_steps, runner, console_port=8787)
    assert status_report.completed is True
    harness_absent_records = [
        returncode
        for code, returncode in status_report.records
        if code == "probe_harness_absent"
    ]
    assert harness_absent_records == [1]


def test_uninstall_refuses_harness_conflict_and_preserves_everything(
    tmp_path: Path,
) -> None:
    rendered, agents, _logs, inventory, bootstrap_identity, harness_identity, runner = (
        _fs_full_install_with_logs_and_harness(tmp_path)
    )
    harness_path = Path(_fs_harness_binary(rendered))
    tampered = b"#!/bin/sh\necho a-replaced-harness\n"
    harness_path.write_bytes(tampered)

    runner.script(serve_reset_argv(), RunResult(returncode=0, stdout="", stderr=""))
    baseline = len(runner.calls)
    steps = _fs_uninstall_steps_with_harness(
        rendered, agents, inventory, bootstrap_identity, harness_identity
    )
    report = execute_plan(steps, runner, console_port=8787)
    uninstall_calls = runner.calls[baseline:]

    assert report.completed is False
    assert report.refusal_code == "harness_conflict"
    # Nothing after the refusal point was removed: the replaced harness is
    # preserved exactly, and no service or bootstrap was ever touched.
    assert harness_path.read_bytes() == tampered
    assert Path(_fs_binary(rendered)).exists()
    for label in LABELS:
        assert (agents / f"{label}.plist").exists()
        assert label in runner.loaded
    assert (rendered / "install-journal.json").exists()
    assert all(call[:2] != ("launchctl", "bootout") for call in uninstall_calls)
    assert all(call[0] != "rm" for call in uninstall_calls)
    assert serve_reset_argv() not in uninstall_calls


def test_photon_uninstall_never_claims_or_touches_the_harness(
    tmp_path: Path,
) -> None:
    """Sol correction 17db1dc8, packet 2 (mirrored for INFRA-341): install
    the standard fleet with its own harness, install then uninstall Photon
    (``bootstrap_owner=False``, ``harness_owner=False``) beside it, and
    prove the harness launcher survives completely untouched."""
    (
        rendered,
        agents,
        _logs,
        _inventory_std,
        bootstrap_identity,
        harness_identity,
        runner,
    ) = _fs_full_install_with_logs_and_harness(tmp_path)
    harness_path = Path(_fs_harness_binary(rendered))
    original_harness_bytes = harness_path.read_bytes()

    photon_rendered = tmp_path / "rendered-photon"
    photon_logs = tmp_path / "logs-photon"
    photon_logs.mkdir()
    photon_inv = photon_inventory(
        binary=PurePosixPath(_fs_binary(photon_rendered)),
        config_repo=CONFIG_REPO,
        state_dir=STATE_DIR,
        log_dir=PurePosixPath(str(photon_logs)),
    )
    render_artifacts(
        photon_inv, photon_rendered, console_port=8787, bootstrap=_bootstrap_script()
    )
    runner.script(
        (_fs_binary(photon_rendered), "photon-gateway", "--help"),
        RunResult(returncode=0, stdout="usage", stderr=""),
    )
    runner.script(
        (str(photon_rendered / "hermes-bootstrap"), "photon-gateway", "--help"),
        RunResult(returncode=0, stdout="usage", stderr=""),
    )
    runner.script(
        ("plutil", "-lint", str(photon_rendered / f"{PHOTON_LABEL}.plist")),
        RunResult(returncode=0, stdout="OK", stderr=""),
    )

    photon_install_steps = plan_install(
        photon_inv,
        rendered_dir=PurePosixPath(photon_rendered),
        launch_agents_dir=PurePosixPath(agents),
        uid=UID,
        console_port=8787,
        bootstrap_target=PurePosixPath(_fs_binary(photon_rendered)),
        bootstrap_identity=bootstrap_identity,
        harness_target=Path(_fs_harness_binary(rendered)),
        harness_identity=harness_identity,
        manage_serve=False,
        bootstrap_owner=False,
        harness_owner=False,
    )
    assert "mutate_install_harness" not in {step.code for step in photon_install_steps}
    photon_journal_path = photon_rendered / "install-journal.json"
    photon_journal = lifecycle.FileMutationJournal(photon_journal_path)
    install_report = execute_plan(
        photon_install_steps, runner, console_port=8787, journal=photon_journal
    )
    assert install_report.completed is True, install_report.refusal_code
    assert PHOTON_LABEL in runner.loaded

    photon_owned = _journal_owned_identities(photon_rendered)
    assert str(harness_path) not in photon_owned

    photon_uninstall_steps = plan_uninstall(
        photon_inv,
        launch_agents_dir=PurePosixPath(agents),
        uid=UID,
        console_port=8787,
        rendered_dir=PurePosixPath(photon_rendered),
        bootstrap_target=PurePosixPath(_fs_binary(photon_rendered)),
        bootstrap_identity=bootstrap_identity,
        harness_target=Path(_fs_harness_binary(rendered)),
        harness_identity=harness_identity,
        owned_identities=photon_owned,
        manage_serve=False,
        bootstrap_owner=False,
        harness_owner=False,
    )
    assert "mutate_remove_harness" not in {step.code for step in photon_uninstall_steps}
    assert "probe_harness_exists" not in {step.code for step in photon_uninstall_steps}
    uninstall_report = execute_plan(photon_uninstall_steps, runner, console_port=8787)
    assert uninstall_report.completed is True, uninstall_report.refusal_code

    # The shared harness, and every standard-fleet resource, survive
    # completely untouched.
    assert harness_path.exists()
    assert harness_path.read_bytes() == original_harness_bytes
    assert not any(
        call[:2] == ("rm", "-f") and call[-1] == str(harness_path)
        for call in runner.calls
    )
    assert not (agents / f"{PHOTON_LABEL}.plist").exists()
    assert PHOTON_LABEL not in runner.loaded


# ---------------------------------------------------------------------------
# Sol correction a2dcdd61, packet 4: every potentially refusing probe --
# both launcher probes included -- must run before the first mutate_* step
# (preflight), so a harness conflict can never be discovered only after the
# bootstrap has already been (re)installed. These tests drive
# `cli._deploy_install_plan` with the exact CLI shape (both launchers
# configured), like the existing CLI-level tests in this file.
# ---------------------------------------------------------------------------


def test_cli_plan_conflicting_harness_with_both_launchers_present_mutates_nothing(
    tmp_path: Path, capsys
) -> None:
    """The real shipped CLI plan: with BOTH launchers already installed
    (bootstrap identical to what this attempt would render, harness
    foreign/conflicting), the harness conflict must be caught in
    preflight -- zero cp/rm/launchctl commands run at all, and the
    preexisting bootstrap survives completely untouched."""
    rendered = tmp_path / "rendered"
    agents = tmp_path / "agents"
    agents.mkdir()
    inventory = standard_inventory(
        binary=PurePosixPath(_fs_binary(rendered)),
        config_repo=CONFIG_REPO,
        state_dir=STATE_DIR,
        log_dir=LOG_DIR,
    )
    bootstrap_script = _bootstrap_script()
    harness_script = _cli_harness_script(_fs_binary(rendered))
    render_artifacts(
        inventory,
        rendered,
        console_port=8787,
        bootstrap=bootstrap_script,
        harness=harness_script,
    )
    bootstrap_path = Path(_fs_binary(rendered))
    bootstrap_path.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_path.write_text(bootstrap_script)
    bootstrap_path.chmod(0o755)

    import argparse

    harness_path = Path(
        str(cli._deploy_harness_target(argparse.Namespace(binary=_fs_binary(rendered))))
    )
    harness_path.parent.mkdir(parents=True, exist_ok=True)
    foreign_harness = "#!/bin/sh\necho a-foreign-harness\n"
    harness_path.write_text(foreign_harness)
    harness_path.chmod(0o755)

    runner = _fs_runner(rendered)
    args = cli._parser().parse_args(
        ["deploy-install", *_fs_cli_flags(rendered, agents), "--execute"]
    )
    code = cli._deploy_install(args, runner=runner)
    report = json.loads(capsys.readouterr().out)

    assert code == 1
    assert report["completed"] is False
    assert report["refusal_code"] == "harness_conflict"
    assert not any(call[0] in {"cp", "rm"} for call in runner.calls)
    assert not any(
        call[0] == "launchctl" and call[1] in {"bootstrap", "bootout", "kickstart"}
        for call in runner.calls
    )
    assert bootstrap_path.read_text() == bootstrap_script
    assert harness_path.read_text() == foreign_harness
    for label in LABELS:
        assert not (agents / f"{label}.plist").exists()
    assert not (rendered / "install-journal.json").exists()


def test_cli_plan_conflicting_bootstrap_with_both_launchers_present_mutates_nothing(
    tmp_path: Path, capsys
) -> None:
    """Mirror image: a conflicting BOOTSTRAP (with an identical
    preexisting harness) refuses in preflight too, before the harness's
    own `cp` ever runs -- the ordering fix protects both directions."""
    rendered = tmp_path / "rendered"
    agents = tmp_path / "agents"
    agents.mkdir()
    inventory = standard_inventory(
        binary=PurePosixPath(_fs_binary(rendered)),
        config_repo=CONFIG_REPO,
        state_dir=STATE_DIR,
        log_dir=LOG_DIR,
    )
    bootstrap_script = _bootstrap_script()
    harness_script = _cli_harness_script(_fs_binary(rendered))
    render_artifacts(
        inventory,
        rendered,
        console_port=8787,
        bootstrap=bootstrap_script,
        harness=harness_script,
    )
    bootstrap_path = Path(_fs_binary(rendered))
    bootstrap_path.parent.mkdir(parents=True, exist_ok=True)
    foreign_bootstrap = "#!/bin/sh\necho a-foreign-bootstrap\n"
    bootstrap_path.write_text(foreign_bootstrap)
    bootstrap_path.chmod(0o755)

    import argparse

    harness_path = Path(
        str(cli._deploy_harness_target(argparse.Namespace(binary=_fs_binary(rendered))))
    )
    harness_path.parent.mkdir(parents=True, exist_ok=True)
    harness_path.write_text(harness_script)
    harness_path.chmod(0o755)

    runner = _fs_runner(rendered)
    args = cli._parser().parse_args(
        ["deploy-install", *_fs_cli_flags(rendered, agents), "--execute"]
    )
    code = cli._deploy_install(args, runner=runner)
    report = json.loads(capsys.readouterr().out)

    assert code == 1
    assert report["completed"] is False
    assert report["refusal_code"] == "bootstrap_conflict"
    assert not any(call[0] in {"cp", "rm"} for call in runner.calls)
    assert not any(
        call[0] == "launchctl" and call[1] in {"bootstrap", "bootout", "kickstart"}
        for call in runner.calls
    )
    assert bootstrap_path.read_text() == foreign_bootstrap
    assert harness_path.read_text() == harness_script
    for label in LABELS:
        assert not (agents / f"{label}.plist").exists()


def test_compensation_of_content_idempotent_launcher_reinstall_preserves_prior_bytes(
    tmp_path: Path,
) -> None:
    """A LATER refusal (a plist mutation fails), after both launchers were
    content-idempotently reinstalled over already-identical preexisting
    bytes, must never delete either launcher on rollback: the current
    bytes ARE the prior bytes (that is what let the probe proceed), so
    compensation restores/preserves them rather than removing the path."""
    rendered = tmp_path / "rendered"
    agents = tmp_path / "agents"
    agents.mkdir()
    inventory = standard_inventory(
        binary=PurePosixPath(_fs_binary(rendered)),
        config_repo=CONFIG_REPO,
        state_dir=STATE_DIR,
        log_dir=LOG_DIR,
    )
    bootstrap_script = _bootstrap_script()
    harness_script = _cli_harness_script(_fs_binary(rendered))
    render_artifacts(
        inventory,
        rendered,
        console_port=8787,
        bootstrap=bootstrap_script,
        harness=harness_script,
    )
    bootstrap_path = Path(_fs_binary(rendered))
    bootstrap_path.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_path.write_text(bootstrap_script)
    bootstrap_path.chmod(0o755)

    import argparse

    harness_path = Path(
        str(cli._deploy_harness_target(argparse.Namespace(binary=_fs_binary(rendered))))
    )
    harness_path.parent.mkdir(parents=True, exist_ok=True)
    harness_path.write_text(harness_script)
    harness_path.chmod(0o755)

    runner = _fs_runner(rendered)
    # The first service's plist install fails, well after both launchers
    # have already been (content-idempotently) reinstalled.
    dst1 = str(agents / f"{LABELS[0]}.plist")
    runner.script(
        ("cp", str(rendered / f"{LABELS[0]}.plist"), dst1),
        RunResult(returncode=1, stdout="", stderr="denied"),
    )
    args = cli._parser().parse_args(
        ["deploy-install", *_fs_cli_flags(rendered, agents), "--execute"]
    )
    import io
    from contextlib import redirect_stdout

    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = cli._deploy_install(args, runner=runner)
    report = json.loads(buffer.getvalue())

    assert code == 1
    assert report["completed"] is False
    assert report["refusal_code"] == "mutate_install_plist"
    # Both launchers were reinstalled (content-idempotent cp) ...
    assert (
        "cp",
        str(rendered / "hermes-bootstrap"),
        str(bootstrap_path),
    ) in runner.calls
    assert (
        "cp",
        str(rendered / HARNESS_FILENAME),
        str(harness_path),
    ) in runner.calls
    # ... but compensation never removed either one.
    assert ("rm", str(bootstrap_path)) not in runner.calls
    assert ("rm", str(harness_path)) not in runner.calls
    assert bootstrap_path.read_bytes() == bootstrap_script.encode("utf-8")
    assert harness_path.read_bytes() == harness_script.encode("utf-8")
    # And the failed plist's own compensation still ran normally.
    assert not (agents / f"{LABELS[0]}.plist").exists()


def test_interrupted_content_idempotent_launcher_reinstall_recovers_without_deleting(
    tmp_path: Path,
) -> None:
    """The same content-idempotent-reinstall protection applies across a
    crash: an attempt that reinstalled identical bytes over both
    launchers, then died before finishing, must not have its surviving
    ``applied``/``pre_existing=true`` journal entries compensated by
    deletion on the next attempt's recovery."""
    rendered = tmp_path / "rendered"
    agents = tmp_path / "agents"
    agents.mkdir()
    inventory = standard_inventory(
        binary=PurePosixPath(_fs_binary(rendered)),
        config_repo=CONFIG_REPO,
        state_dir=STATE_DIR,
        log_dir=LOG_DIR,
    )
    bootstrap_script = _bootstrap_script()
    harness_script = _cli_harness_script(_fs_binary(rendered))
    render_artifacts(
        inventory,
        rendered,
        console_port=8787,
        bootstrap=bootstrap_script,
        harness=harness_script,
    )
    bootstrap_path = Path(_fs_binary(rendered))
    bootstrap_path.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_path.write_text(bootstrap_script)
    bootstrap_path.chmod(0o755)

    import argparse

    harness_path = Path(
        str(cli._deploy_harness_target(argparse.Namespace(binary=_fs_binary(rendered))))
    )
    harness_path.parent.mkdir(parents=True, exist_ok=True)
    harness_path.write_text(harness_script)
    harness_path.chmod(0o755)

    plan = _fs_cli_plan(rendered, agents)
    journal_path = rendered / "install-journal.json"
    journal = lifecycle.FileMutationJournal(journal_path)
    runner = _fs_runner(rendered)

    def _die(call: tuple[str, ...]) -> None:
        if call[0] == "cp" and call[2] == str(agents / f"{LABELS[0]}.plist"):
            raise _DiedMidAttempt(call)

    runner.on_call = _die
    with pytest.raises(_DiedMidAttempt):
        execute_plan(plan, runner, console_port=8787, journal=journal)

    entries = {
        (e["code"], e["resource"]): e for e in json.loads(journal_path.read_text())
    }
    bootstrap_entry = entries[("mutate_install_bootstrap", str(bootstrap_path))]
    harness_entry = entries[("mutate_install_harness", str(harness_path))]
    assert bootstrap_entry["state"] == "applied"
    assert bootstrap_entry["pre_existing"] == "true"
    assert harness_entry["state"] == "applied"
    assert harness_entry["pre_existing"] == "true"

    second_runner = _fs_runner(rendered)
    second_runner.script(
        ("test", "-e", str(agents / f"{LABELS[1]}.plist")),
        RunResult(returncode=1, stdout="", stderr=""),
    )
    args = cli._parser().parse_args(
        ["deploy-install", *_fs_cli_flags(rendered, agents), "--execute"]
    )
    code = cli._deploy_install(args, runner=second_runner)
    assert code == 0
    assert ("rm", str(bootstrap_path)) not in second_runner.calls
    assert ("rm", str(harness_path)) not in second_runner.calls
    assert bootstrap_path.read_bytes() == bootstrap_script.encode("utf-8")
    assert harness_path.read_bytes() == harness_script.encode("utf-8")
    for label in LABELS:
        assert (agents / f"{label}.plist").exists()


def test_clean_install_and_interrupted_recovery_own_both_launchers_exactly_once(
    tmp_path: Path,
) -> None:
    """Regression: the preflight reordering and compensation change must
    never affect the ordinary clean-install or interrupted-then-recovered
    paths -- both launchers are still installed and owned exactly once
    either way."""
    (
        rendered,
        _agents,
        _logs,
        _inventory,
        _bootstrap_identity,
        _harness_identity,
        _runner,
    ) = _fs_full_install_with_logs_and_harness(tmp_path)
    owned = _journal_owned_identities(rendered)
    assert list(owned).count(_fs_binary(rendered)) == 1
    assert list(owned).count(_fs_harness_binary(rendered)) == 1
    assert Path(_fs_binary(rendered)).exists()
    assert Path(_fs_harness_binary(rendered)).exists()

    # Interrupted-install recovery: a second, independent scenario where
    # the first attempt dies mid-plist-copy after both launchers land.
    tmp_path2 = tmp_path / "second-scenario"
    tmp_path2.mkdir()
    rendered2 = tmp_path2 / "rendered"
    agents2 = tmp_path2 / "agents"
    agents2.mkdir()
    inventory2 = standard_inventory(
        binary=PurePosixPath(_fs_binary(rendered2)),
        config_repo=CONFIG_REPO,
        state_dir=STATE_DIR,
        log_dir=LOG_DIR,
    )
    bootstrap_script2 = _bootstrap_script()
    harness_script2 = render_harness(
        bootstrap=PurePosixPath(_fs_binary(rendered2)),
        orchestrator_label=LABELS[0],
        operations_label=LABELS[1],
        launch_agents_dir=PurePosixPath(agents2),
    )
    render_artifacts(
        inventory2,
        rendered2,
        console_port=8787,
        bootstrap=bootstrap_script2,
        harness=harness_script2,
    )
    plan2 = plan_install(
        inventory2,
        rendered_dir=PurePosixPath(rendered2),
        launch_agents_dir=PurePosixPath(agents2),
        uid=UID,
        console_port=8787,
        bootstrap_target=PurePosixPath(_fs_binary(rendered2)),
        bootstrap_identity=hashlib.sha256(
            bootstrap_script2.encode("utf-8")
        ).hexdigest(),
        harness_target=PurePosixPath(_fs_harness_binary(rendered2)),
        harness_identity=hashlib.sha256(harness_script2.encode("utf-8")).hexdigest(),
    )
    journal_path2 = rendered2 / "install-journal.json"
    journal2 = lifecycle.FileMutationJournal(journal_path2)
    runner2 = _fs_runner(rendered2)

    def _die2(call: tuple[str, ...]) -> None:
        if call[0] == "cp" and call[2] == str(agents2 / f"{LABELS[1]}.plist"):
            raise _DiedMidAttempt(call)

    runner2.on_call = _die2
    with pytest.raises(_DiedMidAttempt):
        execute_plan(plan2, runner2, console_port=8787, journal=journal2)

    second_runner2 = _fs_runner(rendered2)
    report2 = execute_plan(plan2, second_runner2, console_port=8787, journal=journal2)
    assert report2.completed is True, report2.refusal_code
    owned2 = _journal_owned_identities(rendered2)
    assert list(owned2).count(_fs_binary(rendered2)) == 1
    assert list(owned2).count(_fs_harness_binary(rendered2)) == 1


# Sol correction 5f9650ac, packet 2: a crash in the claimed-before-copy
# write-ahead window (the journal row is written "claimed"/
# "pre_existing=true" but the mutation's own copy never ran) must converge
# on retry -- without deleting or altering the untouched pre-existing
# launcher -- while a mismatched or unverifiable current identity, or a
# claimed row for an initially absent launcher, both remain fail-closed.


def _fs_harness_target_path(rendered: Path) -> Path:
    import argparse

    return Path(
        str(cli._deploy_harness_target(argparse.Namespace(binary=_fs_binary(rendered))))
    )


def test_interrupted_claimed_preexisting_bootstrap_converges_without_deleting(
    tmp_path: Path,
) -> None:
    """Required test 1: a crash BEFORE the bootstrap copy ever executes,
    with an exact pre-existing bootstrap launcher, leaves the journal row
    ``claimed``/``pre_existing=true`` (never ``applied``). Retry must
    converge, preserve the launcher's bytes exactly, and perform no
    removal against it."""
    rendered = tmp_path / "rendered"
    agents = tmp_path / "agents"
    agents.mkdir()
    inventory = standard_inventory(
        binary=PurePosixPath(_fs_binary(rendered)),
        config_repo=CONFIG_REPO,
        state_dir=STATE_DIR,
        log_dir=LOG_DIR,
    )
    bootstrap_script = _bootstrap_script()
    harness_script = _cli_harness_script(_fs_binary(rendered))
    render_artifacts(
        inventory,
        rendered,
        console_port=8787,
        bootstrap=bootstrap_script,
        harness=harness_script,
    )
    bootstrap_path = Path(_fs_binary(rendered))
    bootstrap_path.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_path.write_text(bootstrap_script)
    bootstrap_path.chmod(0o755)
    # The harness is left absent so this scenario isolates the bootstrap's
    # own claimed-before-copy window.
    harness_path = _fs_harness_target_path(rendered)
    harness_path.parent.mkdir(parents=True, exist_ok=True)

    plan = _fs_cli_plan(rendered, agents)
    journal_path = rendered / "install-journal.json"
    journal = lifecycle.FileMutationJournal(journal_path)
    runner = _fs_runner(rendered)

    def _die(call: tuple[str, ...]) -> None:
        if call[0] == "cp" and call[2] == str(bootstrap_path):
            raise _DiedMidAttempt(call)

    runner.on_call = _die
    with pytest.raises(_DiedMidAttempt):
        execute_plan(plan, runner, console_port=8787, journal=journal)

    entries = {
        (e["code"], e["resource"]): e for e in json.loads(journal_path.read_text())
    }
    bootstrap_entry = entries[("mutate_install_bootstrap", str(bootstrap_path))]
    assert bootstrap_entry["state"] == "claimed"
    assert bootstrap_entry["pre_existing"] == "true"
    assert ("mutate_install_harness", str(harness_path)) not in entries
    assert bootstrap_path.read_bytes() == bootstrap_script.encode("utf-8")

    second_runner = _fs_runner(rendered)
    report = execute_plan(plan, second_runner, console_port=8787, journal=journal)
    assert report.completed is True, report.refusal_code
    assert report.compensations == ()
    assert report.residual_codes == ()
    assert ("reconcile_install_bootstrap_converged", 0) in report.records
    assert ("rm", str(bootstrap_path)) not in second_runner.calls
    assert bootstrap_path.read_bytes() == bootstrap_script.encode("utf-8")
    assert harness_path.read_bytes() == harness_script.encode("utf-8")
    for label in LABELS:
        assert (agents / f"{label}.plist").exists()


def test_interrupted_claimed_preexisting_harness_converges_without_deleting(
    tmp_path: Path,
) -> None:
    """Required test 2: the equivalent claimed-before-copy crash window
    for the harness launcher. Both launchers are exact pre-existing
    bytes -- the bootstrap's own copy completes first (content-idempotent
    reinstall, already-covered ``applied``/``pre_existing=true`` recovery)
    and only the harness crashes before its copy, isolating the NEW
    ``claimed``/``pre_existing=true`` window while reusing the same
    preservation assertions as the bootstrap window above."""
    rendered = tmp_path / "rendered"
    agents = tmp_path / "agents"
    agents.mkdir()
    inventory = standard_inventory(
        binary=PurePosixPath(_fs_binary(rendered)),
        config_repo=CONFIG_REPO,
        state_dir=STATE_DIR,
        log_dir=LOG_DIR,
    )
    bootstrap_script = _bootstrap_script()
    harness_script = _cli_harness_script(_fs_binary(rendered))
    render_artifacts(
        inventory,
        rendered,
        console_port=8787,
        bootstrap=bootstrap_script,
        harness=harness_script,
    )
    bootstrap_path = Path(_fs_binary(rendered))
    bootstrap_path.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_path.write_text(bootstrap_script)
    bootstrap_path.chmod(0o755)
    harness_path = _fs_harness_target_path(rendered)
    harness_path.parent.mkdir(parents=True, exist_ok=True)
    harness_path.write_text(harness_script)
    harness_path.chmod(0o755)

    plan = _fs_cli_plan(rendered, agents)
    journal_path = rendered / "install-journal.json"
    journal = lifecycle.FileMutationJournal(journal_path)
    runner = _fs_runner(rendered)

    def _die(call: tuple[str, ...]) -> None:
        if call[0] == "cp" and call[2] == str(harness_path):
            raise _DiedMidAttempt(call)

    runner.on_call = _die
    with pytest.raises(_DiedMidAttempt):
        execute_plan(plan, runner, console_port=8787, journal=journal)

    entries = {
        (e["code"], e["resource"]): e for e in json.loads(journal_path.read_text())
    }
    harness_entry = entries[("mutate_install_harness", str(harness_path))]
    assert harness_entry["state"] == "claimed"
    assert harness_entry["pre_existing"] == "true"
    bootstrap_entry = entries[("mutate_install_bootstrap", str(bootstrap_path))]
    assert bootstrap_entry["state"] == "applied"
    assert bootstrap_entry["pre_existing"] == "true"
    assert harness_path.read_bytes() == harness_script.encode("utf-8")

    second_runner = _fs_runner(rendered)
    report = execute_plan(plan, second_runner, console_port=8787, journal=journal)
    assert report.completed is True, report.refusal_code
    assert report.compensations == ()
    assert report.residual_codes == ()
    assert ("reconcile_install_harness_converged", 0) in report.records
    assert ("rm", str(harness_path)) not in second_runner.calls
    assert harness_path.read_bytes() == harness_script.encode("utf-8")
    assert bootstrap_path.read_bytes() == bootstrap_script.encode("utf-8")
    for label in LABELS:
        assert (agents / f"{label}.plist").exists()


def test_interrupted_claimed_preexisting_launcher_refuses_when_tampered(
    tmp_path: Path,
) -> None:
    """Required test 3 (first half): tampering with a claimed pre-existing
    launcher between the crash and the retry must refuse -- the write-
    ahead marker never authorizes anything by itself, only a proven
    current-identity match does."""
    rendered = tmp_path / "rendered"
    agents = tmp_path / "agents"
    agents.mkdir()
    inventory = standard_inventory(
        binary=PurePosixPath(_fs_binary(rendered)),
        config_repo=CONFIG_REPO,
        state_dir=STATE_DIR,
        log_dir=LOG_DIR,
    )
    bootstrap_script = _bootstrap_script()
    harness_script = _cli_harness_script(_fs_binary(rendered))
    render_artifacts(
        inventory,
        rendered,
        console_port=8787,
        bootstrap=bootstrap_script,
        harness=harness_script,
    )
    bootstrap_path = Path(_fs_binary(rendered))
    bootstrap_path.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_path.write_text(bootstrap_script)
    bootstrap_path.chmod(0o755)
    harness_path = _fs_harness_target_path(rendered)
    harness_path.parent.mkdir(parents=True, exist_ok=True)

    plan = _fs_cli_plan(rendered, agents)
    journal_path = rendered / "install-journal.json"
    journal = lifecycle.FileMutationJournal(journal_path)
    runner = _fs_runner(rendered)

    def _die(call: tuple[str, ...]) -> None:
        if call[0] == "cp" and call[2] == str(bootstrap_path):
            raise _DiedMidAttempt(call)

    runner.on_call = _die
    with pytest.raises(_DiedMidAttempt):
        execute_plan(plan, runner, console_port=8787, journal=journal)
    pre_entries = {
        (e["code"], e["resource"]): e for e in json.loads(journal_path.read_text())
    }
    pre_entry = pre_entries[("mutate_install_bootstrap", str(bootstrap_path))]
    assert pre_entry["state"] == "claimed"
    assert pre_entry["pre_existing"] == "true"

    # An operator (or attacker) replaces the untouched pre-existing
    # launcher's bytes between the crash and the retry.
    tampered = b"#!/bin/sh\necho tampered\n"
    bootstrap_path.write_bytes(tampered)

    second_runner = _fs_runner(rendered)
    report = execute_plan(plan, second_runner, console_port=8787, journal=journal)
    assert report.completed is False
    assert report.refusal_code == "journal_identity_uncertain"
    assert report.compensations == ()
    assert ("rm", str(bootstrap_path)) not in second_runner.calls
    assert not any(
        call[0] == "cp" and call[2] == str(bootstrap_path)
        for call in second_runner.calls
    )
    assert bootstrap_path.read_bytes() == tampered
    entries = {
        (e["code"], e["resource"]): e for e in json.loads(journal_path.read_text())
    }
    bootstrap_entry = entries[("mutate_install_bootstrap", str(bootstrap_path))]
    assert bootstrap_entry["state"] == "claimed"
    assert bootstrap_entry["pre_existing"] == "true"


def test_interrupted_claimed_absent_launcher_stays_fail_closed(
    tmp_path: Path,
) -> None:
    """Required test 3 (second half): retained coverage that a claimed
    row for an initially absent launcher (no ``pre_existing=true``
    write-ahead marker) is unaffected by the new convergence path and
    remains fail-closed exactly as before."""
    rendered = tmp_path / "rendered"
    agents = tmp_path / "agents"
    agents.mkdir()
    inventory = standard_inventory(
        binary=PurePosixPath(_fs_binary(rendered)),
        config_repo=CONFIG_REPO,
        state_dir=STATE_DIR,
        log_dir=LOG_DIR,
    )
    bootstrap_script = _bootstrap_script()
    harness_script = _cli_harness_script(_fs_binary(rendered))
    render_artifacts(
        inventory,
        rendered,
        console_port=8787,
        bootstrap=bootstrap_script,
        harness=harness_script,
    )
    # Both launchers absent: the bootstrap mutation's own claim is never
    # backed by a pre_existing marker.
    bootstrap_path = Path(_fs_binary(rendered))
    bootstrap_path.parent.mkdir(parents=True, exist_ok=True)
    harness_path = _fs_harness_target_path(rendered)
    harness_path.parent.mkdir(parents=True, exist_ok=True)

    plan = _fs_cli_plan(rendered, agents)
    journal_path = rendered / "install-journal.json"
    journal = lifecycle.FileMutationJournal(journal_path)
    runner = _fs_runner(rendered)

    def _die(call: tuple[str, ...]) -> None:
        if call[0] == "cp" and call[2] == str(bootstrap_path):
            raise _DiedMidAttempt(call)

    runner.on_call = _die
    with pytest.raises(_DiedMidAttempt):
        execute_plan(plan, runner, console_port=8787, journal=journal)

    entries = {
        (e["code"], e["resource"]): e for e in json.loads(journal_path.read_text())
    }
    bootstrap_entry = entries[("mutate_install_bootstrap", str(bootstrap_path))]
    assert bootstrap_entry["state"] == "claimed"
    assert bootstrap_entry.get("pre_existing") == "false"

    # An operator drops a file at the claimed path between attempts: the
    # claim is pre-mutation intent only, and without the pre_existing
    # marker presence alone must never authorize anything.
    operator_bytes = b"operator-owned bytes recovery must preserve"
    bootstrap_path.write_bytes(operator_bytes)

    second_runner = _fs_runner(rendered)
    report = execute_plan(plan, second_runner, console_port=8787, journal=journal)
    assert report.completed is False
    assert report.refusal_code == "journal_claim_uncertain"
    assert report.compensations == ()
    assert second_runner.calls == [("test", "-e", str(bootstrap_path))]
    assert bootstrap_path.read_bytes() == operator_bytes
    entries_after = {
        (e["code"], e["resource"]): e for e in json.loads(journal_path.read_text())
    }
    assert entries_after[("mutate_install_bootstrap", str(bootstrap_path))] == (
        bootstrap_entry
    )


# ---------------------------------------------------------------------------
# INFRA-603: `harness <subcommand>` dispatches to the CLI; only a bare
# `harness` runs the bring-up. `deploy-install --harness-only` upgrades the
# launcher of a live fleet (legacy kickstart shim or the INFRA-341
# rendering) without launchctl, plists, serve, or a daemon restart.
# ---------------------------------------------------------------------------

# The exact bytes of the hand-written 2026-09-14 ~/.local/bin/harness shim.
LEGACY_KICKSTART_SHIM = (
    "#!/bin/sh\n"
    "# Start or restart Harness, preserving its durable operating intent.\n"
    "user_id=$(/usr/bin/id -u)\n"
    'service="gui/$user_id/com.josystem.hermes-orchestrator"\n'
    'if /bin/launchctl print "$service" >/dev/null 2>&1; then\n'
    '    exec /bin/launchctl kickstart -k "$service"\n'
    "fi\n"
    'exec /bin/launchctl bootstrap "gui/$user_id" '
    '"$HOME/Library/LaunchAgents/com.josystem.hermes-orchestrator.plist"\n'
)


def test_legacy_kickstart_digest_is_the_exact_shim_bytes() -> None:
    from hermes_orchestrator.deploy.launchd import LEGACY_KICKSTART_HARNESS_SHA256

    assert len(LEGACY_KICKSTART_SHIM.encode()) == 382
    assert (
        hashlib.sha256(LEGACY_KICKSTART_SHIM.encode()).hexdigest()
        == LEGACY_KICKSTART_HARNESS_SHA256
    )


def test_render_harness_without_dispatch_is_the_infra341_bytes() -> None:
    """The prior rendering the upgrade path recognises must stay exactly
    what INFRA-341 installed (digest pinned before INFRA-603 changed it)."""
    from hermes_orchestrator.deploy.launchd import (
        OPERATIONS_LABEL,
        ORCHESTRATOR_LABEL,
    )

    script = render_harness(
        bootstrap=PurePosixPath(
            "/Users/you/.local/share/hermes-orchestrator/bin/hermes-orchestrator"
        ),
        orchestrator_label=ORCHESTRATOR_LABEL,
        operations_label=OPERATIONS_LABEL,
        launch_agents_dir=PurePosixPath("$HOME/Library/LaunchAgents"),
        dispatch_args=False,
    )
    assert (
        hashlib.sha256(script.encode()).hexdigest()
        == "f1c1370af3032cc2268c434e7827a7436f8e1a1a980c682ca1fee0d19240e62a"
    )


def test_render_harness_dispatches_arguments_before_any_launchctl() -> None:
    script = _harness_script()
    dispatch = f'if [ "$#" -gt 0 ]; then\n  exec {shlex.quote(str(BINARY))} "$@"\nfi\n'
    assert dispatch in script
    head = script.split(dispatch, 1)[0]
    assert "launchctl" not in head
    assert "curl" not in head
    assert script.index(dispatch) < script.index("launchctl")
    # The bring-up body after the dispatch block is the INFRA-341 body.
    legacy = render_harness(
        bootstrap=BINARY,
        orchestrator_label=LABELS[0],
        operations_label=LABELS[1],
        launch_agents_dir=AGENTS_DIR,
        dispatch_args=False,
    )
    assert (
        script.replace(
            "# Any argument: run the CLI through the bootstrap; launchd is\n"
            "# never touched. Only a bare `harness` runs the bring-up below.\n"
            + dispatch,
            "",
        )
        == legacy
    )


def _logging_stubs(tmp_path: Path, log: Path) -> tuple[dict, Path]:
    env, stub_dir = _harness_execution_env(tmp_path, log=log)
    _write_stub(
        stub_dir / "launchctl",
        f'echo "launchctl $*" >> "{log}"\n' + _RUNNING_LAUNCHCTL_PRINT,
    )
    _write_stub(stub_dir / "curl", f'echo "curl $*" >> "{log}"\nprintf 200\n')
    _write_stub(stub_dir / "id", f'echo "id $*" >> "{log}"\necho 501\n')
    _write_stub(stub_dir / "sleep", "exit 0\n")
    bootstrap = tmp_path / "hermes-bootstrap"
    _write_stub(
        bootstrap,
        f'echo "hermes-bootstrap $*" >> "{log}"\necho "cli $*"\nexit 7\n',
    )
    return env, bootstrap


@pytest.mark.parametrize(
    "argv",
    [["--help"], ["credential", "list"], ["orchestrator-workspace", "focus"]],
)
def test_shell_execution_with_arguments_execs_the_cli_and_never_launchctl(
    tmp_path: Path, argv: list[str]
) -> None:
    log = tmp_path / "calls.log"
    env, bootstrap = _logging_stubs(tmp_path, log)
    script = render_harness(
        bootstrap=PurePosixPath(str(bootstrap)),
        orchestrator_label=LABELS[0],
        operations_label=LABELS[1],
        launch_agents_dir=AGENTS_DIR,
    )
    script_path = tmp_path / "harness"
    script_path.write_text(script)
    script_path.chmod(0o755)
    result = subprocess.run(
        ["/bin/sh", str(script_path), *argv],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    # exec: the CLI's own stdout and exit status are the launcher's.
    assert result.returncode == 7
    assert result.stdout == f"cli {' '.join(argv)}\n"
    assert _stub_calls(log) == [f"hermes-bootstrap {' '.join(argv)}"]


def test_shell_execution_dispatches_through_a_bootstrap_path_with_space_and_dollar(
    tmp_path: Path,
) -> None:
    """Minor 4: the dispatch line must ``shlex.quote`` the bootstrap path.
    Unquoted, a path containing a space splits into two words (``exec``
    fails, typically exit 127), and one containing ``$`` has that
    fragment expanded by the shell before ``exec`` ever sees it."""
    weird_dir = tmp_path / "dollar$HOME with space"
    weird_dir.mkdir()
    log = tmp_path / "calls.log"
    log.write_text("")
    bootstrap = weird_dir / "hermes-bootstrap"
    _write_stub(
        bootstrap,
        f'echo "hermes-bootstrap $*" >> "{log}"\necho "cli $*"\nexit 7\n',
    )
    script = render_harness(
        bootstrap=PurePosixPath(str(bootstrap)),
        orchestrator_label=LABELS[0],
        operations_label=LABELS[1],
        launch_agents_dir=AGENTS_DIR,
    )
    script_path = tmp_path / "harness"
    script_path.write_text(script)
    script_path.chmod(0o755)
    result = subprocess.run(
        ["/bin/sh", str(script_path), "--help"],
        capture_output=True,
        text=True,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        timeout=30,
        check=False,
    )
    assert result.returncode == 7
    assert result.stdout == "cli --help\n"
    assert _stub_calls(log) == ["hermes-bootstrap --help"]


def test_shell_execution_bare_harness_still_runs_bring_up(tmp_path: Path) -> None:
    log = tmp_path / "calls.log"
    env, bootstrap = _logging_stubs(tmp_path, log)
    script = render_harness(
        bootstrap=PurePosixPath(str(bootstrap)),
        orchestrator_label=LABELS[0],
        operations_label=LABELS[1],
        launch_agents_dir=AGENTS_DIR,
    )
    result = _run_harness(script, tmp_path, env)
    assert result.returncode == 7
    calls = _stub_calls(log)
    assert any(call.startswith("launchctl print") for call in calls)
    assert any(call.startswith("curl") for call in calls)
    assert calls[-1] == (
        "hermes-bootstrap orchestrator-workspace focus --wait 90 --json"
    )


def _harness_only_args(tmp_path: Path, *extra: str) -> tuple[list[str], Path, Path]:
    rendered = tmp_path / "rendered"
    rendered.mkdir(exist_ok=True)
    agents = tmp_path / "agents"
    agents.mkdir(exist_ok=True)
    local_bin = tmp_path / "local-bin"
    local_bin.mkdir(exist_ok=True)
    target = local_bin / "harness"
    argv = [
        "deploy-install",
        *_fs_cli_flags(rendered, agents),
        "--harness-target",
        str(target),
        "--harness-only",
        *extra,
    ]
    return argv, target, rendered / "install-journal.json"


def _harness_only_expected(tmp_path: Path) -> tuple[str, str, str]:
    """(new rendered script, its digest, the INFRA-341 prior rendering)."""
    import argparse

    namespace = argparse.Namespace(
        binary=_fs_binary(tmp_path / "rendered"), console_port=8787
    )
    new = cli._deploy_harness_script(namespace)
    prior = cli._deploy_harness_script(namespace, dispatch_args=False)
    return new, hashlib.sha256(new.encode()).hexdigest(), prior


def _fleet_journal(target: Path, *, harness: dict | None = None) -> list[dict]:
    entries = [
        {
            "code": "mutate_install_plist",
            "resource": "/elsewhere/com.josystem.hermes-orchestrator.plist",
            "state": "installed",
            "identity": "c" * 64,
        }
    ]
    if harness is not None:
        entries.append(
            {"code": "mutate_install_harness", "resource": str(target), **harness}
        )
    return entries


def _run_cli_json(argv: list[str], capsys) -> tuple[int, dict]:
    code = cli.main(argv)
    return code, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("prior_kind", ["legacy_kickstart", "infra341_rendering"])
def test_harness_only_upgrades_a_known_prior_identity_and_journals_it(
    tmp_path: Path, capsys, prior_kind: str
) -> None:
    argv, target, journal_path = _harness_only_args(tmp_path, "--execute")
    new, identity, prior = _harness_only_expected(tmp_path)
    prior_bytes = LEGACY_KICKSTART_SHIM if prior_kind == "legacy_kickstart" else prior
    target.write_text(prior_bytes)
    target.chmod(0o755)
    other = _fleet_journal(target)
    journal_path.write_text(json.dumps(other))
    code, report = _run_cli_json(argv, capsys)
    assert code == 0, report
    assert report["outcome"] == "upgraded"
    assert (
        report["previous_identity"] == hashlib.sha256(prior_bytes.encode()).hexdigest()
    )
    assert report["identity"] == identity
    assert target.read_text() == new
    assert target.stat().st_mode & 0o777 == 0o755
    assert not (target.parent / ".harness.install-tmp").exists()
    journal = json.loads(journal_path.read_text())
    # Every other fleet entry is preserved verbatim; only the harness
    # claim is added, installed with the new identity.
    assert journal[:1] == other
    assert journal[1] == {
        "code": "mutate_install_harness",
        "resource": str(target),
        "state": "installed",
        "identity": identity,
        "pre_existing": "false",
    }


def test_harness_only_replay_is_a_zero_write_no_op(tmp_path: Path, capsys) -> None:
    argv, target, journal_path = _harness_only_args(tmp_path, "--execute")
    target.write_text(LEGACY_KICKSTART_SHIM)
    assert _run_cli_json(argv, capsys)[0] == 0
    target_stat = target.stat()
    journal_bytes = journal_path.read_bytes()
    code, report = _run_cli_json(argv, capsys)
    assert code == 0
    assert report["outcome"] == "unchanged"
    assert journal_path.read_bytes() == journal_bytes
    assert target.stat().st_mtime_ns == target_stat.st_mtime_ns
    assert target.stat().st_ino == target_stat.st_ino


def test_harness_only_refuses_unknown_content_with_zero_writes(
    tmp_path: Path, capsys
) -> None:
    argv, target, journal_path = _harness_only_args(tmp_path, "--execute")
    target.write_text("#!/bin/sh\necho operator-owned\n")
    before = target.read_bytes()
    code, report = _run_cli_json(argv, capsys)
    assert code == 1
    assert report["refusal_code"] == "harness_conflict"
    assert report["completed"] is False
    assert "move it aside" in report["next_action"]
    assert target.read_bytes() == before
    assert not journal_path.exists()


def test_harness_only_refuses_a_symlink_target(tmp_path: Path, capsys) -> None:
    argv, target, journal_path = _harness_only_args(tmp_path, "--execute")
    real = tmp_path / "real-harness"
    real.write_text(LEGACY_KICKSTART_SHIM)
    target.symlink_to(real)
    code, report = _run_cli_json(argv, capsys)
    assert code == 1
    assert report["refusal_code"] == "harness_not_regular_file"
    assert target.is_symlink()
    assert not journal_path.exists()


def test_harness_only_dry_run_reports_the_upgrade_and_writes_nothing(
    tmp_path: Path, capsys
) -> None:
    argv, target, journal_path = _harness_only_args(tmp_path)
    target.write_text(LEGACY_KICKSTART_SHIM)
    code, report = _run_cli_json(argv, capsys)
    assert code == 0
    assert report["executed"] is False
    assert report["outcome"] == "upgraded"
    assert target.read_text() == LEGACY_KICKSTART_SHIM
    assert sorted(path.name for path in journal_path.parent.iterdir()) == []


def test_harness_only_converges_after_a_crash_between_replace_and_journal(
    tmp_path: Path, capsys
) -> None:
    argv, target, journal_path = _harness_only_args(tmp_path, "--execute")
    new, identity, _ = _harness_only_expected(tmp_path)
    # The crashed attempt had written its claim and replaced the file but
    # never finalized the journal.
    target.write_text(new)
    journal_path.write_text(
        json.dumps(
            _fleet_journal(
                target, harness={"state": "claimed", "pre_existing": "false"}
            )
        )
    )
    target_ino = target.stat().st_ino
    code, report = _run_cli_json(argv, capsys)
    assert code == 0
    assert report["outcome"] == "converged"
    assert target.stat().st_ino == target_ino
    harness_entry = json.loads(journal_path.read_text())[1]
    assert harness_entry["state"] == "installed"
    assert harness_entry["identity"] == identity


def test_harness_only_retries_after_a_crash_before_the_replace(
    tmp_path: Path, capsys
) -> None:
    argv, target, journal_path = _harness_only_args(tmp_path, "--execute")
    new, identity, _ = _harness_only_expected(tmp_path)
    target.write_text(LEGACY_KICKSTART_SHIM)
    (target.parent / ".harness.install-tmp").write_text("partial")
    journal_path.write_text(
        json.dumps(
            _fleet_journal(
                target, harness={"state": "claimed", "pre_existing": "false"}
            )
        )
    )
    code, report = _run_cli_json(argv, capsys)
    assert code == 0
    assert report["outcome"] == "upgraded"
    assert target.read_text() == new
    assert not (target.parent / ".harness.install-tmp").exists()
    assert json.loads(journal_path.read_text())[1]["identity"] == identity


def test_harness_only_refuses_while_another_install_is_unresolved(
    tmp_path: Path, capsys
) -> None:
    argv, target, journal_path = _harness_only_args(tmp_path, "--execute")
    target.write_text(LEGACY_KICKSTART_SHIM)
    entries = _fleet_journal(target)
    entries[0]["state"] = "applied"
    journal_path.write_text(json.dumps(entries))
    before = journal_path.read_bytes()
    code, report = _run_cli_json(argv, capsys)
    assert code == 1
    assert report["refusal_code"] == "journal_unresolved"
    assert journal_path.read_bytes() == before
    assert target.read_text() == LEGACY_KICKSTART_SHIM


def test_harness_only_refuses_while_another_harness_install_holds_the_lock(
    tmp_path: Path, capsys
) -> None:
    import fcntl

    argv, target, journal_path = _harness_only_args(tmp_path, "--execute")
    target.write_text(LEGACY_KICKSTART_SHIM)
    with open(journal_path.with_name("install-journal.json.lock"), "a") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        code, report = _run_cli_json(argv, capsys)
    assert code == 1
    assert report["refusal_code"] == "journal_busy"
    assert target.read_text() == LEGACY_KICKSTART_SHIM


def test_harness_only_refuses_a_different_journaled_harness_path(
    tmp_path: Path, capsys
) -> None:
    argv, target, journal_path = _harness_only_args(tmp_path, "--execute")
    target.write_text(LEGACY_KICKSTART_SHIM)
    journal_path.write_text(
        json.dumps(
            _fleet_journal(
                tmp_path / "other" / "harness",
                harness={"state": "installed", "identity": "d" * 64},
            )
        )
    )
    code, report = _run_cli_json(argv, capsys)
    assert code == 1
    assert report["refusal_code"] == "journal_foreign_entries"
    assert target.read_text() == LEGACY_KICKSTART_SHIM


def test_harness_only_is_refused_for_a_non_owning_fleet(tmp_path: Path, capsys) -> None:
    argv, target, _journal_path = _harness_only_args(
        tmp_path, "--execute", "--label-suffix=-proof"
    )
    target.write_text(LEGACY_KICKSTART_SHIM)
    code, report = _run_cli_json(argv, capsys)
    assert code == 1
    assert report["refusal_code"] == "harness_not_owned"
    assert target.read_text() == LEGACY_KICKSTART_SHIM


def test_full_install_still_refuses_the_legacy_shim_as_a_conflict(
    tmp_path: Path, capsys
) -> None:
    """The full plan's content-idempotent probe is unchanged: only the
    launcher-only operation may replace foreign-but-known bytes."""
    rendered, agents = _fs_dirs(tmp_path)
    runner = _fs_runner(rendered)
    target = Path(
        cli._deploy_harness_target(
            __import__("argparse").Namespace(binary=_fs_binary(rendered))
        )
    )
    target.write_text(LEGACY_KICKSTART_SHIM)
    args = cli._parser().parse_args(
        ["deploy-install", *_fs_cli_flags(rendered, agents), "--execute"]
    )
    assert cli._deploy_install(args, runner=runner) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["refusal_code"] == "harness_conflict"
    assert target.read_text() == LEGACY_KICKSTART_SHIM


def test_harness_only_upgrade_on_an_installed_fleet_keeps_uninstall_working(
    tmp_path: Path, capsys
) -> None:
    """End to end: a full install, the launcher then found holding the
    legacy shim, `--harness-only` upgrades it with zero launchctl calls,
    and the fleet's own uninstall still proves every claim it owns."""
    import argparse

    rendered, agents = _fs_dirs(tmp_path)
    runner = _fs_runner(rendered)
    flags = _fs_cli_flags(rendered, agents)
    install_args = cli._parser().parse_args(["deploy-install", *flags, "--execute"])
    assert cli._deploy_install(install_args, runner=runner) == 0
    capsys.readouterr()
    target = Path(
        cli._deploy_harness_target(argparse.Namespace(binary=_fs_binary(rendered)))
    )
    target.write_text(LEGACY_KICKSTART_SHIM)
    journal_path = rendered / "install-journal.json"
    before = json.loads(journal_path.read_text())
    calls_before = len(runner.calls)

    code, report = _run_cli_json(
        ["deploy-install", *flags, "--harness-only", "--execute"], capsys
    )
    assert code == 0, report
    assert report["outcome"] == "upgraded"
    assert len(runner.calls) == calls_before  # no command ran at all
    after = json.loads(journal_path.read_text())
    assert [entry for entry in after if entry["code"] != "mutate_install_harness"] == [
        entry for entry in before if entry["code"] != "mutate_install_harness"
    ]
    assert target.read_text() == _cli_harness_script(_fs_binary(rendered))

    runner.script(serve_reset_argv(), RunResult(returncode=0, stdout="", stderr=""))
    uninstall_args = cli._parser().parse_args(["deploy-uninstall", *flags, "--execute"])
    assert cli._deploy_uninstall(uninstall_args, runner=runner) == 0
    assert json.loads(capsys.readouterr().out)["completed"] is True
    assert not target.exists()


def _harness_step(target: Path, identity: str) -> lifecycle.CommandStep:
    return lifecycle.CommandStep(
        argv=("cp", "x", str(target)),
        kind="mutate",
        code=lifecycle.HARNESS_INSTALL_CODE,
        resource=str(target),
        identity=identity,
    )


def test_install_harness_launcher_refuses_a_relative_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Minor 5c: a relative ``--harness-target`` must refuse before the
    claim, not become a journal resource relative to the working
    directory."""
    monkeypatch.chdir(tmp_path)
    rendered = tmp_path / "rendered"
    rendered.mkdir()
    journal_path = rendered / "install-journal.json"
    content = b"#!/bin/sh\necho new\n"
    identity = hashlib.sha256(content).hexdigest()
    relative_target = Path("relative-harness-target")

    report = lifecycle.install_harness_launcher(
        target=relative_target,
        content=content,
        journal_path=journal_path,
        fleet_steps=[_harness_step(relative_target, identity)],
        apply=True,
    )
    assert report.outcome == "refused"
    assert report.refusal_code == "harness_target_not_absolute"
    assert not journal_path.exists()
    assert not relative_target.exists()

    good_target = tmp_path / "bin" / "harness"
    good_target.parent.mkdir()
    good_report = lifecycle.install_harness_launcher(
        target=good_target,
        content=content,
        journal_path=journal_path,
        fleet_steps=[_harness_step(good_target, identity)],
        apply=True,
    )
    assert good_report.outcome == "installed"
    assert good_target.read_bytes() == content


def test_install_harness_launcher_refuses_when_target_parent_is_missing(
    tmp_path: Path,
) -> None:
    """Important 1: refuse before the claim when ``target.parent`` is not
    a directory, and leave any existing journal untouched."""
    rendered = tmp_path / "rendered"
    rendered.mkdir()
    journal_path = rendered / "install-journal.json"
    other = _fleet_journal(tmp_path / "unrelated" / "com.example.plist")
    journal_path.write_text(json.dumps(other))
    before = journal_path.read_bytes()

    target = tmp_path / "nodir" / "harness"
    content = b"#!/bin/sh\necho new\n"
    identity = hashlib.sha256(content).hexdigest()

    report = lifecycle.install_harness_launcher(
        target=target,
        content=content,
        journal_path=journal_path,
        fleet_steps=[_harness_step(target, identity)],
        apply=True,
    )
    assert report.outcome == "refused"
    assert report.refusal_code == "harness_target_parent_missing"
    assert journal_path.read_bytes() == before
    assert not target.exists()

    good_target = tmp_path / "bin" / "harness"
    good_target.parent.mkdir()
    good_report = lifecycle.install_harness_launcher(
        target=good_target,
        content=content,
        journal_path=journal_path,
        fleet_steps=[_harness_step(good_target, identity)],
        apply=True,
    )
    assert good_report.outcome == "installed"
    assert good_target.read_bytes() == content


def test_install_harness_launcher_write_failure_removes_a_claim_with_no_prior_entry(
    tmp_path: Path,
) -> None:
    """Important 1 (Sol's exact finding, reproduced with a write failure
    that is not also caught by the new missing-parent-directory refusal):
    a ``harness_write_failed`` refusal with no earlier harness entry must
    remove the claim it wrote ahead rather than leaving a fabricated
    ``unapplied`` entry -- that entry was the wedge with no clearing
    command the critique flagged."""
    rendered = tmp_path / "rendered"
    rendered.mkdir()
    journal_path = rendered / "install-journal.json"
    other = _fleet_journal(tmp_path / "unrelated" / "com.example.plist")
    journal_path.write_text(json.dumps(other, indent=2) + "\n")
    before = journal_path.read_bytes()

    target = tmp_path / "bin" / "harness"
    target.parent.mkdir()
    content = b"#!/bin/sh\necho new\n"
    identity = hashlib.sha256(content).hexdigest()
    os.chmod(target.parent, 0o500)  # no write permission: O_CREAT fails
    try:
        report = lifecycle.install_harness_launcher(
            target=target,
            content=content,
            journal_path=journal_path,
            fleet_steps=[_harness_step(target, identity)],
            apply=True,
        )
    finally:
        os.chmod(target.parent, 0o755)
    assert report.outcome == "refused"
    assert report.refusal_code == "harness_write_failed"
    assert journal_path.read_bytes() == before
    assert json.loads(journal_path.read_text()) == other
    assert not target.exists()

    # No journal_foreign_entries wedge from a leftover claim: a
    # harness-only run on the correct target now succeeds.
    report2 = lifecycle.install_harness_launcher(
        target=target,
        content=content,
        journal_path=journal_path,
        fleet_steps=[_harness_step(target, identity)],
        apply=True,
    )
    assert report2.outcome == "installed"
    assert target.read_bytes() == content


def test_install_harness_launcher_write_failure_restores_a_prior_entry_exactly(
    tmp_path: Path,
) -> None:
    """Important 1: when there WAS an earlier harness entry, a
    ``harness_write_failed`` refusal must restore it exactly -- state,
    identity, and ``pre_existing`` -- not just flip its state back,
    leaving the other fields as the failed attempt's own ``claimed``
    write clobbered them."""
    rendered = tmp_path / "rendered"
    rendered.mkdir()
    journal_path = rendered / "install-journal.json"
    target = tmp_path / "bin" / "harness"
    target.parent.mkdir()
    old_content = b"#!/bin/sh\necho old\n"
    old_identity = hashlib.sha256(old_content).hexdigest()
    target.write_bytes(old_content)
    target.chmod(0o755)
    prior_entries = _fleet_journal(
        target,
        harness={
            "state": "installed",
            "identity": old_identity,
            "pre_existing": "true",
        },
    )
    journal_path.write_text(json.dumps(prior_entries, indent=2) + "\n")
    before = journal_path.read_bytes()

    new_content = b"#!/bin/sh\necho new\n"
    new_identity = hashlib.sha256(new_content).hexdigest()
    os.chmod(target.parent, 0o500)
    try:
        report = lifecycle.install_harness_launcher(
            target=target,
            content=new_content,
            journal_path=journal_path,
            fleet_steps=[_harness_step(target, new_identity)],
            replaceable_identities=frozenset({old_identity}),
            apply=True,
        )
    finally:
        os.chmod(target.parent, 0o755)
    assert report.outcome == "refused"
    assert report.refusal_code == "harness_write_failed"
    assert journal_path.read_bytes() == before
    assert json.loads(journal_path.read_text()) == prior_entries
    assert target.read_bytes() == old_content

    report2 = lifecycle.install_harness_launcher(
        target=target,
        content=new_content,
        journal_path=journal_path,
        fleet_steps=[_harness_step(target, new_identity)],
        replaceable_identities=frozenset({old_identity}),
        apply=True,
    )
    assert report2.outcome == "upgraded"
    assert target.read_bytes() == new_content


def test_install_harness_launcher_concurrent_symlink_restores_the_prior_entry_exactly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Minor 5: the concurrent-change re-check must honour the refusal
    part of ``_observe_regular_file`` -- a target that becomes a symlink
    mid-write refuses ``harness_not_regular_file`` (not the generic
    ``harness_changed_concurrently``), and the prior journal entry is
    restored exactly, including ``pre_existing``."""
    rendered = tmp_path / "rendered"
    rendered.mkdir()
    journal_path = rendered / "install-journal.json"
    target = tmp_path / "bin" / "harness"
    target.parent.mkdir()
    old_content = b"#!/bin/sh\necho old\n"
    old_identity = hashlib.sha256(old_content).hexdigest()
    target.write_bytes(old_content)
    target.chmod(0o755)
    prior_entries = _fleet_journal(
        target,
        harness={
            "state": "installed",
            "identity": old_identity,
            "pre_existing": "true",
        },
    )
    journal_path.write_text(json.dumps(prior_entries, indent=2) + "\n")
    before = journal_path.read_bytes()

    new_content = b"#!/bin/sh\necho new\n"
    new_identity = hashlib.sha256(new_content).hexdigest()
    real_observe = lifecycle._observe_regular_file
    calls = {"n": 0}

    def fake_observe(path: Path) -> tuple[str | None, str | None]:
        calls["n"] += 1
        if calls["n"] == 1:
            return real_observe(path)
        return None, "harness_not_regular_file"

    monkeypatch.setattr(lifecycle, "_observe_regular_file", fake_observe)
    report = lifecycle.install_harness_launcher(
        target=target,
        content=new_content,
        journal_path=journal_path,
        fleet_steps=[_harness_step(target, new_identity)],
        replaceable_identities=frozenset({old_identity}),
        apply=True,
    )
    assert report.outcome == "refused"
    assert report.refusal_code == "harness_not_regular_file"
    assert journal_path.read_bytes() == before
    assert json.loads(journal_path.read_text()) == prior_entries
    assert not (target.parent / ".harness.install-tmp").exists()

    monkeypatch.setattr(lifecycle, "_observe_regular_file", real_observe)
    report2 = lifecycle.install_harness_launcher(
        target=target,
        content=new_content,
        journal_path=journal_path,
        fleet_steps=[_harness_step(target, new_identity)],
        replaceable_identities=frozenset({old_identity}),
        apply=True,
    )
    assert report2.outcome == "upgraded"
    assert target.read_bytes() == new_content


def test_install_harness_launcher_never_trusts_a_non_installed_journal_identity(
    tmp_path: Path,
) -> None:
    """Minor 6: an identity a journal entry records is only trusted when
    that entry's state is ``installed`` -- never ``claimed`` (an
    in-flight or interrupted attempt is evidence of intent, not of what
    is on disk)."""
    rendered = tmp_path / "rendered"
    rendered.mkdir()
    journal_path = rendered / "install-journal.json"
    target = tmp_path / "bin" / "harness"
    target.parent.mkdir()
    foreign_content = b"#!/bin/sh\necho foreign\n"
    foreign_identity = hashlib.sha256(foreign_content).hexdigest()
    target.write_bytes(foreign_content)
    target.chmod(0o755)
    # A claimed-but-never-finalized entry recording this exact foreign
    # identity: it must NOT be trusted as a replaceable identity.
    entries = _fleet_journal(
        target, harness={"state": "claimed", "identity": foreign_identity}
    )
    journal_path.write_text(json.dumps(entries))
    before = journal_path.read_bytes()

    new_content = b"#!/bin/sh\necho new\n"
    new_identity = hashlib.sha256(new_content).hexdigest()
    report = lifecycle.install_harness_launcher(
        target=target,
        content=new_content,
        journal_path=journal_path,
        fleet_steps=[_harness_step(target, new_identity)],
        apply=True,
    )
    assert report.outcome == "refused"
    assert report.refusal_code == "harness_conflict"
    assert journal_path.read_bytes() == before
    assert target.read_bytes() == foreign_content
