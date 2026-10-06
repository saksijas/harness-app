"""The M4S docs say what an operator must do, with the names the code uses.

Failure modes, written before the docs (M4S plan Task 18):
- an operator upgrades without creating `sbproxy` (egress-setup refuses), or
  without installing the units, the launcher or the fourth sudoers rule, so
  every run on the server refuses with the egress fix;
- loads the nft backstop before `egress status` shows every namespace ready,
  which cuts off the old daemon's runs, or still reads `switchboard.nft` as
  "fallback only" and never loads the backstop;
- edits `repos.yaml` hosts and forgets `egress render` + `egress-setup`, so the
  repo's builder runs refuse to start, and has no rollback that keeps the
  namespaces (never delete);
- keeps `network: true` validation commands and finds deliveries refused, or
  expects builders to reach PyPI, npm or GitHub without `egress.hosts`;
- writes a wildcard host; turns `allow_mcp` on without `repo mcp-pin`; never
  learns `repo trust-git-config` after the laptop guard refuses;
- trusts a repo in Codex expecting its AGENTS.md to load, or expects a repo's
  CLAUDE.md, settings or hooks to load from the checkout (Task 19: they reach
  agents as fenced data from a trusted commit);
- exports a model API key for an account (`model_key_env`) without knowing
  what it exposes, or reads laptop "best effort" as enforced;
- is surprised that publication stops on exfiltration-scan findings (fixture
  secrets need `exfil_scan.ignore_paths`), or that a worktree holding a
  nested repository refuses agent starts;
- a documented doctor line, CLI flag, setting or migration number that
  drifted from the code; a commented example that would not load, or would
  change a default, if uncommented.
"""

import argparse
import re
from pathlib import Path

import yaml

from switchboard import doctor, egress_cli, repo_cli
from switchboard.config import (
    MODEL_CREDENTIAL_ENVS,
    AccountConfig,
    EgressSettings,
    ExfilScanConfig,
    RepoConfig,
)
from switchboard.egress.hosts import DEFAULT_MODEL_HOSTS, UPLOAD_CAPABLE

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT.parent / "docs" / "superpowers"
DEPLOY = ROOT / "deploy" / "README.md"
README = ROOT / "README.md"
EXAMPLE = ROOT / "config.example"
SPEC = DOCS / "specs" / "2026-10-05-switchboard-m4s-security-design.md"
PLAN = DOCS / "plans" / "2026-10-05-switchboard-m4s-security.md"
RECORD = DOCS / "plans" / "2026-10-05-switchboard-m4s-security-execution.md"


def _section(text: str, heading: str, end: str = "\n## ") -> str:
    """From `heading` to the next `end`, whitespace collapsed (needles may
    wrap across lines)."""
    part = text[text.index(heading) :]
    return " ".join(part[: part.index(end, len(heading))].split())


def _commented_block(path: Path, first: str, indent: str = "") -> list[str]:
    """The commented lines from `first` on, with the first '#' dropped."""
    lines = path.read_text().splitlines()
    start = lines.index(first)
    block = []
    for line in lines[start:]:
        if not line.startswith(f"{indent}#"):
            break
        block.append(line[len(indent) + 1 :])
    return block


# --- the plan's guard (written first) -------------------------------------------


def test_config_examples_document_egress() -> None:
    s = (EXAMPLE / "switchboard.yaml").read_text()
    for key in EgressSettings.model_fields:
        assert key in s, key
    r = (EXAMPLE / "repos.yaml").read_text()
    assert "egress:" in r and "hosts:" in r and "network: true" not in r
    assert "egress" in RepoConfig.model_fields


def test_deploy_readme_covers_the_upgrade() -> None:
    text = DEPLOY.read_text()
    # The plan's list; "migration 8": M4b's final fix round took 7.
    for needle in ("sbproxy", "sb-netns-exec", "egress-setup", "egress render",
                   "switchboard-egress@", "NetworkNamespacePath", "mcp-pin",
                   "trust-git-config", "upload-capable", "best effort",
                   "migration 8"):  # fmt: skip
        assert needle in text, needle


# --- config examples -----------------------------------------------------------


def test_the_commented_egress_block_loads_with_the_defaults() -> None:
    """Uncommenting the example's `egress:` block gives EgressSettings'
    defaults (the staging dir shown is the one `egress render` and
    egress-setup use when it is unset), one comment line or more per key."""
    block = _commented_block(EXAMPLE / "switchboard.yaml", "# egress:")
    parsed = yaml.safe_load("\n".join(block))["egress"]
    assert set(parsed) == set(EgressSettings.model_fields)
    assert parsed["staging_dir"] == str(egress_cli.DEFAULT_STAGING)
    loaded = EgressSettings.model_validate(parsed)
    assert loaded.mode == EgressSettings().mode == "auto"
    assert loaded.model_hosts == EgressSettings().model_hosts
    assert {k: tuple(v) for k, v in parsed["model_hosts"].items()} == (
        DEFAULT_MODEL_HOSTS
    )
    for i, line in enumerate(block[1:], start=1):
        if re.match(r"^   [a-z_]+:", line):
            assert block[i - 1].startswith("   # "), f"no comment above {line!r}"


def test_the_sandbox_example_lists_no_default_domain() -> None:
    text = (EXAMPLE / "switchboard.yaml").read_text()
    sandbox = yaml.safe_load(text)["sandbox"]
    assert sandbox["network_allowed_domains"] == []
    assert "egress.hosts" in text and "server mode" in text


def test_the_repo_example_shows_egress_exfil_scan_and_offline_validation() -> None:
    """The commented repo entry loads with exact egress hosts, a narrow
    exfil_scan pattern and offline validation commands; the UNUSED network
    opt-ins are not set by it."""
    text = (EXAMPLE / "repos.yaml").read_text()
    for needle in ("egress:", "hosts:", "exfil_scan:", "ignore_paths:",
                   "switchboard repo mcp-pin", "egress render", "egress-setup",
                   "UNUSED"):  # fmt: skip
        assert needle in text, needle
    lines = text.splitlines()
    start = lines.index("# repos:")
    block = "\n".join(line[1:] for line in lines[start:] if line.startswith("#"))
    [raw] = yaml.safe_load(block)["repos"]
    repo = RepoConfig.model_validate(raw)
    assert repo.egress.hosts and not set(repo.egress.hosts) & UPLOAD_CAPABLE
    assert repo.exfil_scan.ignore_paths
    assert ExfilScanConfig.model_validate(raw["exfil_scan"]) == repo.exfil_scan
    assert repo.validation is not None
    assert all(not c.network for c in repo.validation.commands)
    assert "macos_network" not in raw["validation"]
    assert "linux_network" not in raw["validation"]


def test_the_accounts_example_names_model_key_env() -> None:
    text = (EXAMPLE / "accounts.yaml").read_text()
    assert "model_key_env" in text and "model_key_env" in AccountConfig.model_fields
    assert "model key env" in text
    named = re.findall(r"#\s*model_key_env: ([A-Z_]+)", text)
    assert named and set(named) <= set(MODEL_CREDENTIAL_ENVS)


# --- deploy README ---------------------------------------------------------------


def test_deploy_readme_has_the_ten_upgrade_steps_in_order() -> None:
    """Task 10's order: the backstop last, after `egress status` is clean."""
    text = DEPLOY.read_text()
    assert text.count("### Upgrading to M4S") == 1
    upgrade = _section(text, "### Upgrading to M4S")
    order = [
        "Back up the database",
        "useradd --system",
        "install -d -o switchboard -g switchboard -m 0750 "
        "/srv/switchboard/egress-staging",
        "deploy/sb-netns-exec",
        "systemctl daemon-reload",
        "visudo -cf deploy/sudoers",
        "egress render",
        "/usr/local/libexec/switchboard/egress-setup",
        "switchboard egress status",
        "nft -f /etc/switchboard/switchboard.nft",
    ]
    at = [upgrade.index(n) for n in order]
    assert at == sorted(at), dict(zip(order, at, strict=True))
    for needle in ("sbproxy", "migration 8", "network: true", "egress.hosts",
                   "exfil_scan.ignore_paths", "mcp-pin", "trust-git-config",
                   "nested", "model_key_env", "M4S live checklist", "19",
                   "Rollback", "left in place",
                   "systemctl disable --now 'switchboard-egress@*.socket'",
                   "SchemaTooNew", "switchboard.db.pre-m4s",
                   "network_allowed_domains", "wildcard",
                   ):  # fmt: skip
        assert needle in upgrade, needle
    assert not re.search(r"\brm\s", upgrade) and "netns del" not in upgrade


def test_deploy_readme_no_longer_calls_the_nft_file_a_fallback() -> None:
    text = DEPLOY.read_text()
    assert "fallback only" not in text.lower()
    nft = (ROOT / "deploy" / "switchboard.nft").read_text()
    assert 'meta skuid { "sbworker", "sbcodex" } oif != "lo" drop' in nft
    assert 'meta skuid { "sbworker", "sbcodex" } oif != "lo" drop' in text


def test_deploy_readme_layout_and_sudoers_name_the_m4s_files() -> None:
    text = DEPLOY.read_text()
    layout = _section(text, "## Layout")
    for needle in ("sb-netns-exec", "egress-setup", "egress-probe",
                   "/etc/switchboard/egress", "root:sbproxy", "0640",
                   "/srv/switchboard/egress-staging", "/run/netns",
                   "switchboard-netns@.service", "switchboard-egress@.socket",
                   "switchboard-egress@.service", "switchboard.nft",
                   "trusted-config"):  # fmt: skip
        assert needle in layout, needle
    row = next(ln for ln in text.splitlines() if ln.startswith("| `/etc/sudoers.d/"))
    assert "sb-netns-exec" in row and "four" in row
    sudoers = (ROOT / "deploy" / "sudoers").read_text()
    assert sudoers.count("switchboard ALL=") == 4
    wrappers = _section(text, "## 4. Wrappers and sudoers")
    for needle in ("sb-netns-exec", "SB_EGRESS_NS", "setpriv", "env -i",
                   "32 names", "egress-setup", "egress-probe"):  # fmt: skip
        assert needle in wrappers, needle


def test_deploy_readme_explains_egress_and_its_accepted_risks() -> None:
    text = DEPLOY.read_text()
    egress = _section(text, "## 6d. Egress (M4S)")
    for needle in ("sb-ro", "sb-b-<alias>", "127.0.0.1:3128", "CONNECT",
                   "egress.hosts", "egress.model_hosts", "egress render",
                   "egress-setup", "egress status", "--staging",
                   "Adding a repo or changing its hosts", "no longer wanted",
                   "LoadCredential", "systemd 248", "httpProxyPort",
                   "sandbox.network_allowed_domains", "read-only mirror",
                   "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"):  # fmt: skip
        assert needle in egress, needle
    risks = _section(text, "### Accepted risks (M4S)", end="\n### ")
    for needle in ("R1", "model endpoint", "R2", "upload-capable", "best effort",
                   "Codex reads everything", "KERN_PROCARGS2", "model_key_env",
                   "telegram_token_file", "refs", "mirror"):  # fmt: skip
        assert needle in risks, needle


def test_deploy_readme_has_the_m4s_live_checklist_and_item_19() -> None:
    text = DEPLOY.read_text()
    assert text.count("19. Security (M4S)") == 1
    item = text[text.index("19. Security (M4S)") :]
    item = " ".join(item[: item.index("\n### ")].split())
    for needle in ("egress namespaces", "egress probe", "egress backstop",
                   "worker credentials", "rule of two",
                   "M4S live checklist"):  # fmt: skip
        assert needle in item, needle
    live = _section(text, "### M4S live checklist")
    for n in range(1, 25):
        assert f"- (L{n})" in live, f"L{n}"
    for needle in ("ip netns identify", "httpProxyPort", "web_search",
                   "credential fill", "--setting-sources=", "autoMemoryEnabled",
                   "KERN_PROCARGS2", "enableWeakerNestedSandbox"):  # fmt: skip
        assert needle in live, needle


def test_deploy_readme_names_the_codex_trust_change() -> None:
    text = DEPLOY.read_text()
    codex = _section(text, "## 5b. Codex accounts")
    assert "untrusted" in codex and "no trust entry is needed" in codex
    assert "`codex trust <repo>/<account>`" in text


# --- README --------------------------------------------------------------------


def test_readme_security_model() -> None:
    readme = README.read_text()
    section = _section(readme, "## Security", end="\n## Tests")
    for needle in (
        "Rule of Two",
        "Planner",
        "Builder",
        "Reviewer",
        "Stack Reviewer",
        "orchestrator",
        "egress.hosts",
        "nothing is reachable",
        "sb-ro",
        "sb-b-<alias>",
        "offline",
        "agent or CI configuration",
        ".github/",
        "switchboard repo mcp-pin",
        "strict",
        "WebFetch",
        "web search",
        "PreToolUse",
        "setting_sources",
        "repo_instructions_untrusted",
        "model_key_env",
        "credential.helper",
        "SSH_AUTH_SOCK",
        "exfil_scan.ignore_paths",
        "Allow publish",
        "Back to the builder",
        "nested",
        "switchboard repo trust-git-config",
        "user message",
        "Laptop",
        "Server",
        "best effort",
        "switchboard doctor",
    ):
        assert needle in section, needle
    assert "#security" in (ROOT.parent / "README.md").read_text()


def test_readme_no_longer_says_the_repo_setup_loads_from_the_checkout() -> None:
    readme = README.read_text()
    assert 'setting_sources: ["project"]' not in readme
    assert "loads exactly\nas the CLIs load it" not in readme
    assert "Codex itself writes `trust_level" not in readme
    personas = _section(readme, "## Personas, modes and repo-native setup")
    assert "setting_sources" in personas and "[]" in personas
    assert "repo_instructions_untrusted" in personas


def test_readme_documents_the_m4s_commands_and_flags() -> None:
    readme = README.read_text()
    command_line = _section(readme, "## Command line")
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    egress_cli.add_parsers(sub)
    repo = sub.add_parser("repo").add_subparsers(dest="repo_command")
    repo_cli.add_parsers(repo)
    choices = parser._subparsers._group_actions[0].choices
    egress = choices["egress"]._subparsers._group_actions[0].choices
    for name in ("render", "status"):
        assert f"switchboard egress {name}" in command_line, name
        flags = {o for a in egress[name]._actions for o in a.option_strings}
        for flag in flags - {"-h", "--help", "--config"}:
            assert flag in command_line, (name, flag)
    repos = choices["repo"]._subparsers._group_actions[0].choices
    for name in ("mcp-pin", "trust-git-config"):
        assert f"switchboard repo {name}" in command_line, name
        flags = {o for a in repos[name]._actions for o in a.option_strings}
        for flag in flags - {"-h", "--help", "--config"}:
            assert flag in command_line, (name, flag)


def test_the_doctor_lines_with_an_alias_are_documented() -> None:
    """`model key env <alias>` (Task 19) appears for an account with
    model_key_env, as a WARN; the names with a placeholder are in the docs."""
    config = type("C", (), {})()
    config.accounts = [
        AccountConfig(
            alias="claude-a",
            provider="claude",
            config_dir=Path("/x"),
            model_key_env="ANTHROPIC_API_KEY",
        )
    ]
    [check] = doctor._model_key_envs(config)
    assert check.name == "model key env claude-a" and check.warn
    text = DEPLOY.read_text() + README.read_text()
    for name in ("model key env <alias>", "codex trust <repo>/<account>"):
        assert f"`{name}`" in text, name


# --- record, roadmap, index, migration numbers --------------------------------


def test_the_execution_record_index_and_roadmap() -> None:
    text = RECORD.read_text()
    for needle in (
        "## Method",
        "## What shipped",
        "## Rulings",
        "## Decisions as built and deviations",
        "## Tests changed on purpose",
        "## E2E artifacts",
        "## Production bugs found",
        "## Live checklist",
        "## Open items and accepted risks",
        "## Final review",
        "## Post-implementation cleanup proposal",
        "97b6fa6",
        "abd9589",
        "Task 19",
        "Task 20",
        "Task 21",
        "KERN_PROCARGS2",
        "best effort",
    ):
        assert needle in text, needle
    for n in range(1, 22):
        assert f"| {n} |" in text, f"task {n}"
    for n in range(1, 25):
        assert f"L{n}" in text, f"L{n}"
    artifacts = ROOT / "tests" / "e2e" / "artifacts"
    for artifact in sorted(artifacts.glob("m4s_*.e2e.json")):
        assert artifact.name in text, artifact.name
    index = (DOCS / "plans" / "README.md").read_text()
    assert RECORD.name in index
    roadmap = (DOCS / "specs" / "2026-10-01-switchboard-roadmap.md").read_text()
    assert "As built (M4S)" in roadmap
    assert RECORD.name in roadmap
    assert "M5 moves to 9" not in roadmap


def test_the_m4s_docs_use_the_as_built_migration_numbers() -> None:
    """M4b's final fix round took 7: M4S is 8, M4R 9, M5 10."""
    for path in (SPEC, PLAN, RECORD):
        text = " ".join(path.read_text().split())
        for stale in ("migration 7 adds", "Migration 7 adds", "M4S takes 7",
                      "M4S takes migration 7", "M5 shifts to 8", "uses 8",
                      "appends version 7", "test_migration_7", "M5 moves to 9",
                      "Data model: migration 7", "M5 uses migration 8"):  # fmt: skip
            assert stale not in text, (path.name, stale)
    spec = " ".join(SPEC.read_text().split())
    assert "migration 8" in spec and "M4R takes 9" in spec and "M5 takes 10" in spec


def test_the_spec_claims_no_doctor_route_and_a_rollback_with_the_backup() -> None:
    """Product review: there is no `GET /api/doctor`, and an older build
    refuses a schema-8 database, so rollback restores the step-0 backup."""
    spec = " ".join(SPEC.read_text().split())
    assert "`GET /api/doctor` already shows" not in spec
    assert "The old package ignores migration 8's tables." not in spec
    assert "SchemaTooNew" in spec and "Back up the database" in spec


def test_the_spec_no_longer_says_project_settings_stay() -> None:
    """Task 19 replaced `setting_sources=["project"]` with `[]` for every
    role; §4.3 and S5 say so."""
    spec = SPEC.read_text()
    assert '`setting_sources=["project"]` stays' not in spec
    s5 = next(ln for ln in spec.splitlines() if ln.startswith("| S5 |"))
    assert "Task 19" in s5 and "setting_sources=[]" in s5
    section = _section(spec, "### 4.3 Build runs get the policy hook", end="\n## ")
    assert "Task 19" in section and "setting_sources=[]" in section
