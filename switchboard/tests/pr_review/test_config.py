from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from switchboard.pr_review.config import (
    DEFAULT_REPOS,
    PrReviewConfig,
    PrReviewConfigError,
    RepoRules,
    load_pr_review_config,
)

REPO = "example-org/example-repo"

RULES_YAML = r"""
repos:
  - example-org/example-repo
  - example-org/other-repo
rules:
  example-org/example-repo:
    guidance_paths:
      - CLAUDE.md
      - REVIEW.md
      - .claude/rules
    passes:
      - name: pricing
        pattern: (sizer|pricing|fee|rate-?lock)
        ignore_case: true
      - name: rollout
        pattern: (prisma/migrations|/migrations/|feature-?flag)
        ignore_case: true
      - name: ui-primitives
        pattern: (packages/ui/|global\.css$|theme)
    lender_check:
      production: \b(acme|prodco|pc)\b
      test: \b(?:sandbox|acme[\s-]+testing)\b
      categories: [pricing, auth-tenant, audience]
      verify_question: >-
        For example-repo: is the lender example a production lender (Acme,
        ProdCo), not Sandbox or "Acme testing"?
"""

FORMER_PASSES = (
    ("pricing", r"(sizer|pricing|fee|rate-?lock)", re.IGNORECASE),
    ("rollout", r"(prisma/migrations|/migrations/|feature-?flag)", re.IGNORECASE),
    ("ui-primitives", r"(packages/ui/|global\.css$|theme)", 0),
)


def write_config(root: Path, text: str = RULES_YAML) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pr-review.yaml").write_text(text, encoding="utf-8")
    return root


@pytest.fixture
def config(tmp_path: Path) -> PrReviewConfig:
    loaded = load_pr_review_config(write_config(tmp_path))
    assert loaded is not None
    return loaded


@pytest.fixture
def rules(config: PrReviewConfig) -> RepoRules:
    return config.rules_for(REPO)


def test_passes_compile_to_the_former_patterns_and_flags(rules: RepoRules) -> None:
    compiled = [(rule.name, rule.compiled()) for rule in rules.passes]
    assert [name for name, _ in compiled] == [name for name, _, _ in FORMER_PASSES]
    for (_, actual), (_, pattern, flags) in zip(compiled, FORMER_PASSES, strict=True):
        expected = re.compile(pattern, flags)
        assert (actual.pattern, actual.flags) == (expected.pattern, expected.flags)


def test_guidance_paths_and_lender_check_load_verbatim(rules: RepoRules) -> None:
    raw = yaml.safe_load(RULES_YAML)["rules"][REPO]
    assert rules.guidance_paths == tuple(raw["guidance_paths"])
    check = rules.lender_check
    assert check is not None
    assert check.production == raw["lender_check"]["production"]
    assert check.test == raw["lender_check"]["test"]
    assert check.categories == tuple(raw["lender_check"]["categories"])
    assert check.names_production("Acme loan")
    assert not check.names_production("Sandbox loan")


def test_unlisted_repo_has_no_rules(config: PrReviewConfig) -> None:
    other = config.rules_for("example-org/other-repo")
    assert other.passes == () and other.lender_check is None
    assert config.rules_for("EXAMPLE-ORG/EXAMPLE-REPO").passes


def test_rules_for_an_unserved_repo_is_refused(tmp_path: Path) -> None:
    text = "repos: [a/b]\nrules:\n  c/d:\n    guidance_paths: [CLAUDE.md]\n"
    with pytest.raises(PrReviewConfigError, match="not in repos"):
        load_pr_review_config(write_config(tmp_path, text))


def test_a_present_file_must_list_repos(tmp_path: Path) -> None:
    with pytest.raises(PrReviewConfigError, match="repos is required"):
        load_pr_review_config(write_config(tmp_path, "limits: {max_minutes: 10}\n"))


def test_default_repos_is_empty() -> None:
    assert DEFAULT_REPOS == ()


def test_bad_regex_and_path_are_refused() -> None:
    with pytest.raises(ValidationError):
        RepoRules.model_validate({"passes": [{"name": "x", "pattern": "("}]})
    with pytest.raises(ValidationError):
        RepoRules.model_validate({"guidance_paths": ["../secrets"]})


def test_missing_file_is_off(tmp_path: Path) -> None:
    assert load_pr_review_config(tmp_path) is None


def test_malformed_yaml_raises_named_error(tmp_path: Path) -> None:
    write_config(tmp_path, "repos: [a/b]\nlimits:\n  max_minutes: lots\n")
    with pytest.raises(PrReviewConfigError) as caught:
        load_pr_review_config(tmp_path)
    assert "pr-review.yaml" in str(caught.value)
    assert "max_minutes" in str(caught.value)


def test_unparseable_yaml_raises_named_error(tmp_path: Path) -> None:
    write_config(tmp_path, "repos: [a/b\n")
    with pytest.raises(PrReviewConfigError, match=r"pr-review\.yaml"):
        load_pr_review_config(tmp_path)


def test_enabled_defaults_false(tmp_path: Path) -> None:
    loaded = load_pr_review_config(write_config(tmp_path, "repos: [a/b]\n"))
    assert loaded is not None
    assert loaded.enabled is False
    assert loaded.drain_minutes == 20
    assert loaded.limits.review_concurrency == 3


def test_switchboard_aliases_accepted(tmp_path: Path) -> None:
    text = (
        "enabled: true\nrepos: [a/b]\n"
        "accounts: {codex: [codex-a], claude: [claude-a, claude-b], fallback: any}\n"
    )
    loaded = load_pr_review_config(write_config(tmp_path, text))
    assert loaded is not None and loaded.enabled
    assert loaded.accounts.claude_aliases() == ("claude-a", "claude-b")
    assert loaded.accounts.codex_aliases() == ("codex-a",)


def test_example_file_loads_and_is_off() -> None:
    root = Path(__file__).resolve().parents[2] / "config.example"
    loaded = load_pr_review_config(root)
    assert loaded is not None and loaded.enabled is False
    assert loaded.accounts.claude_aliases() == ("claude-a", "claude-b", "claude-c")
    assert loaded.accounts.codex_aliases() == ("codex-a",)
