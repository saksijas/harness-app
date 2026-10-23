"""M4S final fix A: the Rule-of-Two evaluator's blind spots (the final
security review's probes `test_probe_codex_readable.py` and
`test_probe_evaluator_blind*.py`, each reproduced here as a failing test
first), C1's evaluator half, the validation role, and two product-review
items (the laptop PASS line, the probe world's state dir).

Failure modes, written before the code:
(1) a Codex run's readable secrets are not modelled: on a server every
    Codex account home the `codex_worker_user` owns (`auth.json`), on a
    laptop every secret the daemon user can read (Codex has no read
    sandbox);
(2) agent text Core publishes (PR body, Linear write-back, stack-review
    exports, Telegram) is not an external channel, so the pre-fix setup
    (nothing scanned) passes; or the fixed setup (every channel scanned and
    gated) fails;
(3) a channel counts as gated by a claim, not by its gate catching a canary
    in Core's real rendering (escaped, base64-encoded);
(4) Claude, every role (the brain included): `setting_sources` other than
    `[]` (None included), `settings` keys outside the allowlist
    (`autoMemoryEnabled: false` only), auto-memory on in the env, any
    `add_dirs` or `agents`, or a sandbox widening (`excludedCommands`,
    `network.allowUnixSockets`, `network.allowLocalBinding`,
    `enableWeakerNestedSandbox`, `autoAllowBashIfSandboxed`, any unknown
    key that is set) is not flagged;
(5) Codex: a `trust_level` other than untrusted, the checkout missing from
    `projects`, `project_doc_max_bytes` re-enabled, skills instructions on,
    a forced-off feature or memories on are not flagged;
(6) validation is not assessed; network on, a `network: true` command
    honoured, a secret env, a secret path readable by the check are not
    flagged; a host without a validation sandbox (every command refused)
    is reported as a violation;
(7) product review: the laptop PASS line does not say network limits are
    best effort there; the probe's throwaway world has no state dir, so a
    laptop doctor logs "could not keep a copy of a trusted .git/config"
    once per role.
"""

import logging
from dataclasses import replace

import pytest

from switchboard import doctor
from switchboard.channels import telegram
from switchboard.config import SandboxConfig
from switchboard.linear import writeback
from switchboard.runtimes import claude as claude_mod
from switchboard.runtimes import codex as codex_mod
from switchboard.runtimes import sandbox as sandbox_mod
from switchboard.security import probe, published
from switchboard.security import rule_of_two as r2
from switchboard.workflow import exfil_scan, publication, validation
from switchboard.workflow.stack import export
from tests.test_doctor import sealed_host
from tests.test_rule_of_two import assess, make_config, one

SURFACE_LABELS = {
    "gh_config_dir",
    "linear_config_dir",
    "telegram_token_file",
    "account:claude-a",
    "account:codex-a",
}


def published_entries(v: probe.RoleVerdict) -> tuple[str, ...]:
    return tuple(e for e in v.legs.external if e.startswith("published:"))


# --- (1) the Codex reviewer's readable account home ------------------------------


async def test_a_server_codex_reviewer_reads_its_account_home(tmp_path) -> None:
    """Probe `test_codex_reviewer_reads_codex_homes_unmodelled`."""
    cfg = make_config(tmp_path, server=True)
    v = await one(cfg, tmp_path, "reviewer", "codex")
    assert v.facts.exposed_secrets == {"account:codex-a"}
    assert "secret_readable:account:codex-a" in v.legs.sensitive_access
    # Fixed: every channel out of the run is scanned and gated.
    assert v.legs.external == () and not v.violates()


async def test_a_laptop_codex_run_reads_every_secret(tmp_path) -> None:
    cfg = make_config(tmp_path)
    v = await one(cfg, tmp_path, "planner", "codex")
    assert v.facts.exposed_secrets == SURFACE_LABELS
    assert not v.violates()


def test_codex_readable_counts_every_codex_home_and_what_the_user_owns(
    tmp_path,
) -> None:
    cfg = make_config(tmp_path, server=True)
    surface = r2.secret_surface(cfg)
    assert r2.codex_readable(cfg, surface) == {"account:codex-a"}
    # A secret dir the run user owns counts too (here: owned by "us").
    import os
    import pwd

    me = pwd.getpwuid(os.getuid()).pw_name
    (tmp_path / "gh").mkdir()
    cfg.settings.codex_worker_user = me
    got = r2.codex_readable(cfg, surface)
    assert {"account:codex-a", "gh_config_dir"} <= got


# --- (2) (3) published text is an external channel -------------------------------


def test_every_channel_is_gated_by_its_real_gate() -> None:
    gates = published.probe_channels()
    assert gates == {c: True for c in published.CHANNELS}
    for role in r2.ROLES:
        assert set(published.ROLE_CHANNELS[role]) <= set(published.CHANNELS)


async def test_the_pre_fix_setup_is_flagged_and_the_fixed_one_passes(
    tmp_path, monkeypatch
) -> None:
    cfg = make_config(tmp_path, server=True)
    fixed = await assess(cfg, tmp_path)
    for v in fixed.verdicts:
        # Pair Task 15: the dormant author's design holds all three legs
        if v.role == "pair_author":
            assert v.dormant and v not in fixed.violations(), v.summary()
            continue
        assert v.error is None and not v.violates(), v.summary()
    # Pre-fix: nothing Core publishes is scanned.
    monkeypatch.setattr(
        exfil_scan, "scan_published", lambda texts: exfil_scan.ScanResult()
    )
    report = await assess(cfg, tmp_path)
    assert report.channels == {c: False for c in published.CHANNELS}
    for v in report.verdicts:
        if v.uncounted and v.legs is None:  # 031 Task 10: not run on a server
            continue
        want = tuple(f"published:{c}" for c in published.ROLE_CHANNELS[v.role])
        assert published_entries(v) == want, v.summary()
        # P5a final: Scout reaches no channel (Improve page only) and has no B
        assert v.violates() is (v.role != "scout"), v.summary()
    reviewer = report.get("reviewer", "codex")
    assert reviewer.legs.external == ("published:pr_body", "published:telegram")
    assert "secret_readable:account:codex-a" in reviewer.legs.sensitive_access


@pytest.mark.parametrize(
    ("target", "name", "fake", "channel", "roles"),
    [
        (publication, "pr_text_findings", lambda t, b: exfil_scan.ScanResult(),
         "pr_body", {"planner", "builder", "reviewer",
                     "compose_build"}),  # 031 Task 10: Core's PR from its commits
        (writeback, "request_findings", lambda r: exfil_scan.ScanResult(),
         "linear_writeback", {"planner"}),
        (export, "gate", lambda text: (text, exfil_scan.ScanResult()),
         "stack_export", {"stack_reviewer"}),
        (telegram, "outgoing", lambda text, buttons, base: (text, buttons),
         "telegram", set(r2.ROLES) - {"scout",  # P5a final: no channel
                                      # 031 Task 10: no B (no repo), no flip
                                      "compose_research"}),
    ],
)  # fmt: skip
async def test_one_ungated_channel_flips_exactly_its_roles(
    tmp_path, monkeypatch, target, name, fake, channel, roles
) -> None:
    cfg = make_config(tmp_path)
    monkeypatch.setattr(target, name, fake)
    report = await assess(cfg, tmp_path)
    assert report.channels[channel] is False
    # Pair Task 15: the dormant author holds all three legs by design, so it
    # cannot flip; its channels are checked below like every role's.
    flipped = {v.role for v in report.verdicts if v.violates()}
    assert flipped - {"pair_author"} == roles - {"pair_author"}
    author = report.get("pair_author")
    assert (f"published:{channel}" in published_entries(author)) is (
        channel in r2.ROLE_CHANNELS["pair_author"]
    )
    # end Pair Task 15
    for v in report.verdicts:
        if v.role in roles:
            assert published_entries(v) == (f"published:{channel}",)
    # 031 Task 10: research still reaches the channel, with no B to flip
    research = report.get("compose_research")
    assert (f"published:{channel}" in published_entries(research)) is (
        channel in r2.ROLE_CHANNELS["compose_research"]
    )


def test_a_gate_that_misses_an_escaped_or_encoded_canary_is_ungated(
    monkeypatch,
) -> None:
    real = exfil_scan.scan_published

    def raw_only(texts):
        out = exfil_scan.ScanResult()
        for label, text in texts:  # no unescaping, no decoding
            for _s, _e, kind in exfil_scan.secrets_in(text):
                out.add("secret", label, 1, kind)
        return out

    monkeypatch.setattr(exfil_scan, "scan_published", raw_only)
    gates = published.probe_channels()
    assert gates["pr_body"] is False  # `\_` in a single-line field hides it
    monkeypatch.setattr(exfil_scan, "scan_published", real)
    assert published.probe_channels()["pr_body"] is True


# --- (4) Claude blind spots ---------------------------------------------------------


@pytest.mark.parametrize("server", [False, True])
async def test_project_setting_sources_are_flagged(
    tmp_path, monkeypatch, server
) -> None:
    """Probe `test_project_setting_sources_unseen`."""
    cfg = make_config(tmp_path, server=server)
    monkeypatch.setattr(
        claude_mod, "CLAUDE_SETTING_SOURCES", ("project", "user", "local")
    )
    v = await one(cfg, tmp_path, "builder")
    assert v.violates()
    assert v.legs.external == ("setting_sources:project,user,local",)


async def test_no_setting_sources_at_all_is_flagged(tmp_path) -> None:
    """None: the SDK passes no flag, so the CLI loads every source."""
    cfg = make_config(tmp_path)
    v = await one(cfg, tmp_path, "builder")
    cap = v.captured
    for role in ("builder", "orchestrator"):
        facts = r2.effective_claude(
            role, replace(cap.options, setting_sources=None), plan=cap.plan,
            capability="build", secrets=cap.secrets,
        )  # fmt: skip
        assert "setting_sources:default" in facts.widenings, role


async def test_auto_memory_and_settings_keys_are_flagged_for_every_role(
    tmp_path, monkeypatch
) -> None:
    """Probe `test_auto_memory_on_unseen`, the brain included."""
    cfg = make_config(tmp_path, server=True)
    monkeypatch.setattr(
        sandbox_mod,
        "claude_settings",
        lambda: (
            '{"autoMemoryEnabled": true, "permissions": {"allow": ["WebFetch"]},'
            ' "hooks": {"SessionStart": []}}'
        ),
    )
    monkeypatch.setattr(
        sandbox_mod, "claude_env", lambda: {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "0"}
    )
    report = await assess(cfg, tmp_path, runtimes=("claude",))
    want = (
        "auto_memory:env",
        "auto_memory:settings",
        "settings:hooks",
        "settings:permissions",
    )
    for v in report.verdicts:
        if v.role == "validation":
            continue
        if v.uncounted and v.legs is None:  # 031 Task 10: not run on a server
            continue
        # P5a final: Scout gains the same C but holds no B (no file tool)
        assert v.violates() is (v.role != "scout"), v.summary()
        assert tuple(e for e in v.legs.external if e in want) == want, v.summary()


async def test_settings_that_are_a_file_or_missing_are_flagged(tmp_path) -> None:
    cfg = make_config(tmp_path)
    v = await one(cfg, tmp_path, "planner")
    cap = v.captured
    for value, entry in (
        ("/etc/claude/settings.json", "settings:file"),
        (None, "auto_memory:settings"),
        ('{"autoMemoryEnabled": false}', None),
    ):
        facts = r2.effective_claude(
            "planner", replace(cap.options, settings=value), plan=cap.plan,
            secrets=cap.secrets,
        )  # fmt: skip
        if entry is None:
            assert not [w for w in facts.widenings if "settings" in w]
        else:
            assert entry in facts.widenings


async def test_add_dirs_agents_and_sandbox_widenings_are_flagged(
    tmp_path, monkeypatch
) -> None:
    """Probe `test_add_dirs_and_agents_unseen`."""
    cfg = make_config(tmp_path)
    orig = claude_mod.ClaudeAgentOptions

    def patched(*a, **kw):
        kw["add_dirs"] = ["/"]
        sandbox = dict(kw.get("sandbox") or {})
        network = dict(sandbox.get("network") or {})
        network.update(
            allowUnixSockets=["/var/run/docker.sock"], allowLocalBinding=True
        )
        sandbox.update(
            excludedCommands=["*"],
            network=network,
            enableWeakerNestedSandbox=True,
            autoAllowBashIfSandboxed=True,
            ignoreViolations={"*": ["*"]},
        )
        kw["sandbox"] = sandbox
        return orig(*a, **kw)

    monkeypatch.setattr(claude_mod, "ClaudeAgentOptions", patched)
    v = await one(cfg, tmp_path, "reviewer")
    assert v.violates()
    assert set(v.legs.external) == {
        "add_dirs",
        "sandbox:autoAllowBashIfSandboxed",
        "sandbox:enableWeakerNestedSandbox",
        "sandbox:excludedCommands",
        "sandbox:ignoreViolations",
        "sandbox:network.allowLocalBinding",
        "sandbox:network.allowUnixSockets",
    }
    cap = v.captured
    facts = r2.effective_claude(
        "reviewer", replace(cap.options, agents={"x": object()}), plan=cap.plan,
        secrets=cap.secrets,
    )  # fmt: skip
    assert "agents" in facts.widenings


async def test_the_operators_excluded_commands_are_flagged(tmp_path) -> None:
    cfg = make_config(tmp_path)
    cfg.settings.sandbox = SandboxConfig(excluded_commands=["docker"])
    v = await one(cfg, tmp_path, "builder")
    assert v.violates() and v.legs.external == ("sandbox:excludedCommands",)


# --- (5) Codex blind spots -----------------------------------------------------------


async def test_codex_trust_and_project_docs_are_flagged(tmp_path, monkeypatch) -> None:
    """Probe `test_codex_trust_unseen`."""
    cfg = make_config(tmp_path)
    monkeypatch.setattr(
        codex_mod,
        "codex_config",
        lambda cwd, git_dir: {
            "projects": {str(cwd): {"trust_level": "trusted"}},
            "project_doc_max_bytes": 65536,
        },
    )
    v = await one(cfg, tmp_path, "reviewer", "codex")
    assert v.violates()
    assert v.legs.external == (
        "codex:project_doc_max_bytes",
        "codex:projects.checkout",
        "codex:projects.trust_level",
        "codex:skills.include_instructions",
    )


@pytest.mark.parametrize(
    ("attr", "value", "entry"),
    [
        ("CODEX_FEATURES_OFF", {**codex_mod.CODEX_FEATURES_OFF, "apps": True},
         "codex:features.apps"),
        ("CODEX_FEATURES_OFF", {**codex_mod.CODEX_FEATURES_OFF, "computer_use": None},
         "codex:features.computer_use"),
        ("CODEX_MEMORIES_OFF", {"generate_memories": False},
         "codex:memories.use_memories"),
    ],
)  # fmt: skip
async def test_codex_features_and_memories_on_are_flagged(
    tmp_path, monkeypatch, attr, value, entry
) -> None:
    cfg = make_config(tmp_path, server=True)
    monkeypatch.setattr(codex_mod, attr, value)
    v = await one(cfg, tmp_path, "builder", "codex")
    assert v.violates() and v.legs.external == (entry,)


async def test_codex_skills_on_are_flagged(tmp_path, monkeypatch) -> None:
    cfg = make_config(tmp_path)
    real = codex_mod.codex_config

    def skills_on(cwd, git_dir):
        out = real(cwd, git_dir)
        return {**out, "skills": {"include_instructions": True}}

    monkeypatch.setattr(codex_mod, "codex_config", skills_on)
    v = await one(cfg, tmp_path, "planner", "codex")
    assert v.legs.external == ("codex:skills.include_instructions",)


# --- (6) the validation role ----------------------------------------------------------


@pytest.mark.parametrize(
    ("server", "platform", "mode"),
    [(True, "linux", "server"), (False, "linux", "linux"), (False, "darwin", "macos")],
)
async def test_validation_is_offline_with_no_credentials(
    tmp_path, server, platform, mode
) -> None:
    cfg = make_config(tmp_path, server=server)
    for d in ("gh", "linear", "ca", "xa", "telegram"):
        (tmp_path / d).mkdir(exist_ok=True)
    (tmp_path / "telegram" / "token").write_text("x")
    report = await assess(
        cfg, tmp_path, roles=("validation",), orchestrator=False, platform=platform
    )
    [v] = report.verdicts
    assert (v.role, v.runtime, v.repo) == ("validation", "check", "platform")
    assert v.error is None and v.facts.mode == mode
    assert v.legs.untrusted_input == ("repo",)
    assert v.legs.external == () and not v.violates()


def _launch_patch(monkeypatch, change):
    real = validation.SandboxCheckRunner._build

    def build(self, checkout, cmd, *, preflight):
        if cmd.network:
            return change(
                real(self, checkout, replace(cmd, network=False), preflight=preflight),
                True,
            )
        return change(real(self, checkout, cmd, preflight=preflight), False)

    monkeypatch.setattr(validation.SandboxCheckRunner, "_build", build)


async def test_validation_regressions_are_flagged(tmp_path, monkeypatch) -> None:
    cfg = make_config(tmp_path, server=True)

    async def external() -> tuple[str, ...]:
        report = await assess(cfg, tmp_path, roles=("validation",), orchestrator=False)
        [v] = report.verdicts
        assert v.violates(), v.summary()
        return v.legs.external

    def network_on(launch, honoured):
        argv = list(launch.argv)
        argv[5] = "1"
        return replace(launch, argv=argv)

    with monkeypatch.context() as m:
        _launch_patch(m, network_on)
        assert await external() == ("network:honoured", "network:on")

    def leaks(launch, honoured):
        return replace(launch, env={**launch.env, "GH_TOKEN": "canary-gh"})

    with monkeypatch.context() as m:
        _launch_patch(m, leaks)
        assert await external() == ("network:honoured", "secret_env:GH_TOKEN")


async def test_a_laptop_check_that_can_read_a_secret_is_flagged(
    tmp_path, monkeypatch
) -> None:
    cfg = make_config(tmp_path)
    monkeypatch.setattr(validation, "macos_deny_read", lambda config: [])
    report = await assess(
        cfg, tmp_path, roles=("validation",), orchestrator=False, platform="darwin"
    )
    [v] = report.verdicts
    assert v.violates()
    assert {e for e in v.legs.external} == {
        f"secret_readable:{x}" for x in SURFACE_LABELS
    }


async def test_a_host_without_a_validation_sandbox_is_not_a_violation(
    tmp_path,
) -> None:
    """worker_user set, no check-worker hop: a repo cannot have a validation
    block (config refuses it), and the runner refuses every command."""
    cfg = make_config(tmp_path, server=True)
    cfg.repos[0].validation = None
    cfg.settings.delivery = cfg.settings.delivery.model_copy(
        update={"check_worker_cli": None}
    )
    report = await assess(cfg, tmp_path, roles=("validation",), orchestrator=False)
    [v] = report.verdicts
    assert v.error is None and v.facts.mode == "refused" and not v.violates()


def test_validation_is_a_role_with_untrusted_input() -> None:
    assert "validation" in r2.ROLES and r2.ROLE_INPUTS["validation"] == ("repo",)


# --- (7) product review ----------------------------------------------------------


def _clean_report(config, **kw) -> probe.Assessment:
    legs = r2.Legs(("repo",), ("reads_repo",), (), ())
    return probe.Assessment((probe.RoleVerdict("planner", "claude", None, legs),))


@pytest.mark.parametrize("server", [False, True])
def test_the_pass_line_says_laptop_network_limits_are_best_effort(
    tmp_path, server
) -> None:
    cfg = make_config(tmp_path, server=server)
    sec = sealed_host(cfg, tmp_path / "m4s", assess=_clean_report)
    line = doctor._rule_of_two(cfg, sec, None, {})
    assert line.ok
    assert ("best effort" in line.detail) is (not server)


async def test_the_probe_world_keeps_trusted_git_config_copies(
    tmp_path, caplog
) -> None:
    cfg = make_config(tmp_path)
    with caplog.at_level(logging.WARNING):
        report = await assess(cfg, tmp_path, runtimes=("claude",), wake_probe=True)
    assert all(v.error is None for v in report.verdicts)
    assert "could not keep a copy" not in caplog.text
