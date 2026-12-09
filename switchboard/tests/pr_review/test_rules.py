"""INFRA-890 S4: a served repository's PR review rules are configuration.

The guidance paths, the triage domain passes, the production-lender check
and the verifier's extra question used to be code constants keyed by a
repository's short name. They are now ``rules.<owner/repo>`` in
``config/pr-review.yaml``; these tests write a fixture of the same shape
and show it reproduces the constant form exactly (pattern text and regex
flags), and that a present file must name its ``repos``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from switchboard.pr_review.config import (
    PrReviewConfig,
    RepoRules,
    load_pr_review_config,
)
from switchboard.pr_review.findings import Finding, apply_repo_rules
from switchboard.pr_review.github import PrRef, PullRequest
from switchboard.pr_review.prompts import verify_prompt
from switchboard.pr_review.triage import DiffFile, triage
from switchboard.pr_review.workspace import Checkout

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


def finding(category: str, example: str | None, fid: str = "F1") -> Finding:
    return Finding(
        id=fid,
        severity="blocking",
        category=category,
        title=f"{category} finding",
        body="body",
        path="src/fee.ts",
        line=3,
        evidence=("src/fee.ts:3",),
        fix="fix",
        lender_example=example,
    )


# -- triage, the lender check and the verifier prompt use them ---------------


def test_triage_runs_the_configured_passes_in_order(rules: RepoRules) -> None:
    files = (
        DiffFile("packages/ui/theme.ts", 4, 1),
        DiffFile("src/pricing/fee.ts", 3, 1),
        DiffFile("README.md", 1, 0),
    )
    result = triage(files=files, title="t", passes=rules.passes)
    assert result.passes == ("pricing", "ui-primitives")
    assert triage(files=files, title="t").passes == ()


def test_lender_check_keeps_drops_and_withholds_like_the_former_rule(
    rules: RepoRules,
) -> None:
    findings = (
        finding("pricing", "Acme > Conventional 30y", "F1"),
        finding("pricing", "Acme testing > Conventional 30y", "F2"),
        finding("audience", None, "F3"),
        finding("correctness", None, "F4"),
        finding("pricing", "Sandbox and ProdCo both", "F5"),
    )
    result = apply_repo_rules(rules.lender_check, findings)
    assert [f.id for f in result.kept] == ["F1", "F4", "F5"]
    assert result.dropped == (
        {
            "id": "F2",
            "title": "pricing finding",
            "reason": "only reproduces on a test lender",
        },
    )
    assert result.not_verified == (
        "F3 not verified: no production Lender > credit box example (audience finding)",
    )
    unchanged = apply_repo_rules(None, findings)
    assert unchanged.kept == findings
    assert (unchanged.dropped, unchanged.not_verified) == ((), ())


def test_verify_prompt_asks_the_configured_question_for_its_categories(
    rules: RepoRules, tmp_path: Path
) -> None:
    pr = PullRequest(
        PrRef("example-org", "example-repo", 7),
        "t",
        "b",
        "author-a",
        "a" * 40,
        "b" * 40,
        "feature",
        "main",
        "open",
    )
    checkout = Checkout(
        dir=tmp_path,
        scratch_dir=tmp_path,
        inputs_dir=tmp_path,
        git_dir=tmp_path,
        diff_path=tmp_path / "pr.diff",
        diff_stat="",
        numstat="",
        commit_log="",
        merge_base="c" * 40,
        head_sha="a" * 40,
        guidance_files=(),
        removed_instruction_files=(),
    )
    check = rules.lender_check
    assert check is not None

    def prompt(category: str, lender: object) -> str:
        return verify_prompt(
            repo_name="example-repo",
            pr=pr,
            checkout=checkout,
            finding=finding(category, None),
            lender=lender,  # type: ignore[arg-type]
        )

    question = f"\n6. {check.verify_question}\n"
    assert question in prompt("pricing", check)
    assert "\n6. " not in prompt("correctness", check)
    assert "\n6. " not in prompt("pricing", None)

    # The verifier gets the reviewer's checklist, so a rule kept outside the
    # repository is not refuted as made up (Harness #1222).
    assert "<reviewer-checklist>" not in prompt("pricing", None)
    with_rules = verify_prompt(
        repo_name="example-repo",
        pr=pr,
        checkout=checkout,
        finding=finding("pricing", None),
        checklist="- A new sizer concept blocks until signed off.",
    )
    assert "A new sizer concept blocks" in with_rules
    assert "never a refutation" in with_rules


# -- the release id covers the resolved rules (INFRA-890 correction 736ad1f3) -


def test_release_id_changes_when_only_the_rules_change(tmp_path: Path) -> None:
    from switchboard.pr_review.knowledge import release_id, rules_digest

    base = load_pr_review_config(write_config(tmp_path / "a")).rules_for(REPO)
    edited_yaml = RULES_YAML.replace("      - REVIEW.md\n", "      - EXTRA.md\n", 1)
    assert edited_yaml != RULES_YAML
    edited = load_pr_review_config(write_config(tmp_path / "b", edited_yaml)).rules_for(
        REPO
    )
    assert base != edited

    def release(rules: RepoRules) -> str:
        return release_id(code="c", prompts="p", profile="f", rules=rules_digest(rules))

    assert release(base) == release(base)
    assert release(base) != release(edited)
