"""Verify the one-paragraph Sol merger prompt (operator correction 719cd2ad).

The prompt is exactly one operational paragraph (a leading markdown title
line is allowed) carrying the operator-approved role, with the old ceremony
gone: no receipt or manifest narration mandates, no full-gate receipt
language, no polling, no heartbeat, and no control-server mechanics.
Operator correction c3f4aad5 adds the Ponytail clause to the same single
paragraph: @ponytail-review before any commit or push, safe
simplifications only, then proceed. INFRA-200 versions the paragraph as
the forward-implementation-first review contract ("fif-2" since
INFRA-304, "fif-1" at introduction; adapted from
Vuk97/forward-implementation-first, MIT licensed): semantic review first,
a bounded reviewer-fix budget, an explicit return-to-Fable list, and the
human-readable idle report now stated directly in the contract
text itself (previously kept only in the durable thread goal).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_orchestrator.capabilities import card_of, strip_card
from hermes_orchestrator.codex_merger import MERGER_CONTRACT_VERSION

PROMPT_PATH = Path(__file__).parent.parent / "prompts" / "codex-merger.md"


def read_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


def normalized() -> str:
    return " ".join(read_prompt().lower().split())


def prose() -> str:
    """The prompt without its generated command card (INFRA-545)."""
    return strip_card(read_prompt())


def body_lines() -> list[str]:
    lines = [line for line in prose().splitlines() if line.strip()]
    if lines and lines[0].lstrip().startswith("#"):
        lines = lines[1:]
    return lines


def test_prompt_is_one_operational_paragraph() -> None:
    raw = prose()
    lines = body_lines()
    assert lines, "prompt has no operational content"
    # No headings, bullets, or numbered structure inside the body.
    for line in lines:
        stripped = line.lstrip()
        assert not stripped.startswith(("#", "-", "*"))
        assert not stripped[:2].rstrip(".").isdigit()
    # The body is six contiguous blank-line-separated paragraphs after
    # the optional title line: the INFRA-482 installed-CLI rule, the
    # operational review contract, the INFRA-249 Part A "CI custody"
    # addendum, the INFRA-288 aggregate-PR stacking addendum, the
    # INFRA-581 review-contract addendum, and the INFRA-407 operating
    # model (the count read 3 since before the first of these
    # additions). The generated command card sits above the title.
    chunks = [chunk for chunk in raw.split("\n\n") if chunk.strip()]
    paragraphs = [
        chunk
        for chunk in chunks
        if not chunk.lstrip().startswith("#") or "\n" in chunk.strip()
    ]
    assert len(paragraphs) == 6


def test_prompt_carries_the_operator_approved_role() -> None:
    text = normalized()
    for clause in (
        "one reviewer merge lead",
        "exact candidate events harness assigns",
        "parallel bounded read-only lanes",
        "structured corrections",
        "submit the final verdict through harness submit-review",
        "sole pull request",
        "merge only the exact approved candidate",
        "next intake boundary",
        "without polling",
        "never supervise the builder",
        "select work",
        "end the turn immediately when no eligible intake exists",
    ):
        assert clause in text, clause


def test_prompt_requires_ponytail_review_before_commit_and_push() -> None:
    """Operator correction c3f4aad5 required test 6: the one-paragraph
    prompt binds @ponytail-review before commit/push, safe
    simplifications only, the explicit submit-review, and sole PR and
    merge ownership."""

    text = normalized()
    for clause in (
        "run @ponytail-review on the current diff before any git commit "
        "or git push",
        "apply only the safe simplifications it returns",
        "behavioral or judgment-bearing finding it raises back as "
        "structured corrections",
        "explicitly submit the final verdict through harness submit-review",
        "sole pull request",
        "merge only the exact approved candidate",
    ):
        assert clause in text, clause


def test_prompt_requires_one_consolidated_correction_round() -> None:
    text = normalized()
    for clause in (
        "find every material issue in the first review",
        "one consolidated correction set",
        "verify that exact correction set",
        "ship immediately when it is resolved",
        "regression introduced by the corrections",
        "never expand the review scope on resubmission",
    ):
        assert clause in text, clause


def test_prompt_states_the_forward_implementation_first_contract() -> None:
    """INFRA-200: the versioned contract is stated explicitly in the
    paragraph, not merely implied -- version tag, semantic-review-first
    priority, the bounded reviewer-fix budget and its consolidation into
    one commit, the explicit return-to-Fable category list,
    administrative-only drift never forcing a wide replay, sole
    integration-writer/PR-owner/merge authority, bounded read-only
    parallel lanes, the idle token, and the upstream attribution."""

    text = normalized()
    for clause in (
        f"forward-implementation-first review contract "
        f"{MERGER_CONTRACT_VERSION}",
        "prioritize semantic code and contract review",
        "roughly three files, fifty changed lines, and thirty minutes",
        "unambiguous, and mechanical",
        "focused verification",
        "one transparent reviewer-fix commit",
        "this includes a migration or pricing finding whose exact fix is "
        "stated with no choice left open and that changes logic, not "
        "database structure, proven by focused tests",
        "judgment-bearing, architectural, database-structure (ddl), "
        "public api, generated-artifact, or broad consumer change, and "
        "anything needing a choice between approaches",
        "the roughly fifty-minute pr2 rehearsal against a copy of "
        "production is not rerun before merge, only after, and any "
        "failure there is fixed forward",
        "administrative-only drift never forces a wide semantic replay",
        "sole integration writer, merge authority, and owner of the "
        "project's sole pull request",
        "parallel bounded read-only lanes that never write or merge",
        "review queue empty — waiting for the next assignment.",
        "adapted from vuk97's forward-implementation-first",
        "pinned commit",
        "91fa46a0108ecfc612a55cf587a2086621a31161",
        "mit licensed",
        "skill.md",
        "sha256",
        "411a6de1df78dc0bf27572ddd1f88aeca8b1da23537152316e7a581e5e9e5b67",
        "no runtime dependency",
    ):
        assert clause in text, clause


def test_prompt_drops_the_old_ceremony() -> None:
    text = normalized()
    for clause in (
        "receipt",
        "manifest",
        "heartbeat",
        "control server",
        "app server",
        "codex queue",
        "merge-settle",
        "outbox",
        "cmux",
    ):
        assert clause not in text, clause
    # "gate" survives only as a substring of "aggregate"/"aggregate-pr"
    # (INFRA-288) -- never as the old ceremony's own standalone word.
    assert "gate" not in text.replace("aggregate", "")
    # "poll" survives only inside the negated phrases (the original
    # CI-reconciliation clause and the INFRA-249 CI-custody addendum).
    assert "poll" not in text.replace("without polling", "")


def test_prompt_states_ci_custody_through_green() -> None:
    """INFRA-249 Part A (deliverable A3): the Reviewer owns a merged
    candidate through CI green -- a CI_REPAIR_REQUIRED wake, the bounded
    corrective-PR-then-``ci-repair-merged`` path, the judgment-bearing
    ``ci-repair-escalate`` path back to Fable, and no CI polling."""

    text = normalized()
    for clause in (
        "ci custody",
        "you own every merged candidate through ci green",
        "ci_repair_required wake names the merged pull request",
        "the merge sha, the merged candidate sha, and the failed workflow",
        "reproduce that exact failure first",
        "fix it on a corrective branch, open and merge the corrective pull "
        "request yourself",
        "hermes-orchestrator ci-repair-merged",
        "corrective-merge-sha",
        "hermes-orchestrator ci-repair-escalate",
        "returns the failure to the builder as a correction",
        "harness reconciles ci outcomes without polling",
        "never query ci yourself",
        "end the turn immediately after reporting the outcome",
    ):
        assert clause in text, clause


def test_prompt_prohibits_direct_integration_and_requires_reconcile_recovery() -> None:
    """INFRA-347 recurrence prevention: Sol previously squash-integrated
    a reviewed candidate straight into the configured integration branch
    instead of merging the exact-head pull request through
    ``hermes-orchestrator submit-review``. The normal delivery path must
    be unambiguous (the guarded pull request plus submit-review
    settlement, never a direct push to the integration branch, with no
    carve-out for trivial or already-reviewed candidates), and an
    already-performed direct integration must be treated as a recovery
    situation -- reported and left for the operator-run
    ``hermes-orchestrator integration-reconcile`` command, never repeated
    or self-"fixed"."""

    text = normalized()
    for clause in (
        "never git merge, cherry-pick, squash, or rebase-push the "
        "configured integration branch directly",
        "even for documentation-only or trivially safe candidates",
        "even when the candidate is already reviewed",
        "the guarded pull request and submit-review settlement is the "
        "only delivery path",
        "with no exception for expedience",
        "if the integration branch was ever pushed to directly instead "
        "of merged through that exact pull request",
        "that is a recovery situation, not delivery",
        "report it exactly and wait for the harness's "
        "externally-integrated reconciliation command run by the "
        "operator",
        "hermes-orchestrator integration-reconcile",
        "rather than repeating or",
        "fixing",
        "it yourself",
    ):
        assert clause in text, clause


def test_prompt_states_aggregate_pr_stacking() -> None:
    """INFRA-288: with an aggregate PR designated, Sol stacks reviewed
    candidates onto it instead of opening a per-issue pull request --
    without one, the existing exact-head sole-PR rule is unchanged."""

    text = normalized()
    for clause in (
        "aggregate-pr stacking",
        # Sol correction b0507ba1 packet 1: the whole lifecycle order,
        # with designation FIRST and the founder's merge LAST.
        # INFRA-445 slice B: the three middle steps are one command.
        "designate, then each member's submit-review, then integrate for "
        "each of them, then finalize, and only then the founding "
        "candidate's own merge",
        "the operator designates one open pull request as this project's "
        "aggregate integration pull request",
        "as soon as that pull request exists, before its own candidate "
        "has even been reviewed",
        "the aggregate is accepting members and the founding candidate's "
        "approval is recorded but never merged",
        "hermes-orchestrator aggregate-pr designate",
        "hermes-orchestrator aggregate-pr finalize",
        "finalize is the one durable transition that authorizes the "
        "founding candidate's merge",
        "it refuses while any admitted stack wake has not been reviewed, "
        "while any approved candidate is still waiting to be stacked, and "
        "while a publication intent is pending",
        # Sol correction b0507ba1 packet 3: cumulative publication.
        "every combined head you propose must be cumulative",
        "a head that drops any of them is refused at prepare, before you "
        "push anything",
        "admit and independently review each additional candidate exactly "
        "as before",
        "hermes-orchestrator aggregate-pr stack",
        # INFRA-445 slice B: building and pushing the combined head was
        # the one lifecycle step with no command -- prose the Reviewer
        # executed by hand. It is now ``aggregate-pr integrate``, which
        # composes the UNCHANGED reconcile, prepare and stack services
        # around the merge and the leased push. The prompt states the
        # command, that the Reviewer never builds or pushes an ordinary
        # combined head by hand, what a conflicting member costs (nothing,
        # and the rest still land), and that a repeat is safe.
        "combined head with hermes-orchestrator aggregate-pr integrate",
        "it reconciles any interrupted publication first",
        "builds the combined head by merging that exact reviewed sha onto "
        "the aggregate's tracked head in a scratch worktree of its own, "
        "pushes it under a lease against that tracked head, and records "
        "the incorporation",
        "you never build or push an ordinary combined head by hand",
        "is refused before anything is prepared, pushed or written, and "
        "every other member still integrates",
        "integrate is safe to repeat",
        # The prepare/push/stack path survives for exactly one case: a
        # conflict-resolved incorporation, which integrate does not build.
        "only a conflict-resolved incorporation that no longer replays "
        "the reviewed commit still goes the long way",
        "hermes-orchestrator aggregate-pr prepare",
        "push that head yourself only after prepare succeeds",
        "hermes-orchestrator aggregate-pr reconcile",
        "you never open a second pull request for such a candidate",
        "when no aggregate pull request is designated for this project, "
        "the existing rule stands",
        "create and own the sole pull request per candidate exactly as "
        "before",
    ):
        assert clause in text, clause


def test_card_states_aggregate_pr_integrate_flags() -> None:
    """INFRA-545: the exact integrate flags moved from the prose to the
    generated command card (read from the real argparse parser)."""

    card = card_of(read_prompt())
    assert card is not None
    assert (
        "`merge aggregate integrate --project= --pr= --candidate= "
        "--expected-revision=`"
    ) in card


def test_prompt_aggregate_pr_stacking_still_prohibits_direct_integration() -> None:
    """The stacking addendum never carves out an exception to the direct-
    integration prohibition or the ceremony this prompt already dropped."""

    text = normalized()
    assert (
        "you still never git merge, cherry-pick, squash, or rebase-push "
        "the configured integration branch directly"
    ) in text
    for clause in (
        "receipt",
        "manifest",
        "heartbeat",
        "control server",
        "app server",
        "codex queue",
        "merge-settle",
        "outbox",
        "cmux",
    ):
        assert clause not in text, clause
    # "gate" survives only as a substring of "aggregate"/"aggregate-pr".
    assert "gate" not in text.replace("aggregate", "")


def test_prompt_reviews_each_changed_operation_against_the_review_contract() -> None:
    """INFRA-304: the Merger's review context names the repository review
    contract and batches findings on the changed surface."""

    raw = read_prompt()
    assert "docs/review-contract.md" in raw
    assert "batching every reproducible finding on the changed surface" in raw
    assert "deferring unrelated enhancements explicitly" in raw
    contract = Path(__file__).resolve().parents[1] / "docs" / "review-contract.md"
    assert contract.exists()


@pytest.mark.parametrize("prompt", ["codex-merger.md", "claude-merger.md"])
def test_prompt_names_the_sanctioned_checkout_commands(prompt: str) -> None:
    """INFRA-558 correction 1b6bfb08 packet 3: every role prompt whose
    seat can run Bash -- not only the Builder's ``claude-lead.md`` --
    names the sanctioned checkout-creation commands, so a checkout-guard
    refusal never surfaces vocabulary this seat has not already seen."""

    text = " ".join(
        (PROMPT_PATH.parent / prompt).read_text(encoding="utf-8").lower().split()
    )
    for clause in (
        "create it only through",
        "`target-issue`",
        "`scratch-worktree add`",
        "`artifact-dir`",
        "never a hand-run `git worktree add`, `git clone` or `mkdir` "
        "outside the harness-managed roots",
    ):
        assert clause in text, clause


@pytest.mark.parametrize("prompt", ["codex-merger.md", "claude-merger.md"])
def test_prompt_states_the_reviewer_owned_candidate_queue(prompt: str) -> None:
    """INFRA-404: the operating model is stated behavior, not just code,
    for BOTH Reviewer runtimes -- Builders submit to the queue and never
    handle or wait on a pull request; the Reviewer owns ordering and the
    one open pull request; a stray pull request is the Coordinator's to
    close."""

    text = " ".join(
        (PROMPT_PATH.parent / prompt).read_text(encoding="utf-8").lower().split()
    )
    for clause in (
        "you own the candidate queue (infra-404)",
        "a builder never opens, handles or waits on a pull request",
        "is never refused, delayed or told to resubmit because one is open",
        "a structurally valid candidate is always registered as a durable "
        "pending queue entry, even while another pull request occupies the "
        "one open slot",
        "released in order, one candidate at a time",
        "published automatically only once the slot is free",
        "the one candidate released ahead of its turn is the one whose own "
        "branch already holds the open pull request",
        "exactly one pull request toward the integration branch is open at "
        "any time",
        "never as a builder defect or a reason to send corrections",
        "only a pull request the harness itself opened toward the "
        "integration branch ever counts toward that one slot",
        "a second one the harness opened is a stray — the coordinator "
        "closes it (gh pr close)",
        "never adopt, review, edit or close it yourself",
        "approve nothing while two harness-opened pull requests are open",
        "a pull request the harness did not open — a teammate's, or the "
        "operator's own even under the harness's publishing login — is "
        "never a stray, never counts toward the one-open-pull-request slot, "
        "never blocks an approval",
    ):
        assert clause in text, clause


MERGER_PROMPTS = ("codex-merger.md", "claude-merger.md")


def _flat(name: str) -> str:
    path = PROMPT_PATH.parent / name
    return " ".join(path.read_text(encoding="utf-8").lower().split())


@pytest.mark.parametrize("name", MERGER_PROMPTS)
def test_hold_refusal_recovery_matches_the_real_refusal_output(name: str) -> None:
    # Correction f3c66959 packet 1: review_holds codes print no clear.
    text = _flat(name)
    assert (
        "with --json every refusal is the refused object plus detail on "
        "standard output. read the current revision and retry, resolve a "
        "pending publication with aggregate-pr reconcile, or wait for the "
        "settlement, rather than retargeting anything by hand"
    ) in text
    assert "names its clear" not in text


@pytest.mark.parametrize("name", MERGER_PROMPTS)
@pytest.mark.parametrize(
    "clause",
    [
        # Correction f3c66959 packet 5.
        "repair or remove the offending link and re-register or retry",
        "at the tracked head (no founder change) it returns a finalized "
        "designation to accepting",
        "--merge-sha is the failed merge; --pr, --branch, --corrective-head "
        "and --corrective-merge-sha are the corrective pull request's number, "
        "branch, head commit and merge commit",
        "while a publication intent is pending redesignate refuses — run "
        "aggregate-pr reconcile and then retry",
        "a prepare still holding an old revision loses and is simply re-run "
        "with the current one",
        "a settling aggregate has already had its founding merge land and owes "
        "only member settlement: leave it to the operator's settlement cadence, "
        "and run aggregate-pr reconcile if a publication intent is still "
        "unresolved",
        "every packet you hold, in the order you work them (pending_packet: "
        "the first unfetched); packet-fetch any of them",
    ],
)
def test_reviewer_recovery_clauses_survive_the_shrink(name: str, clause: str) -> None:
    assert clause in _flat(name)


@pytest.mark.parametrize("name", MERGER_PROMPTS)
def test_submit_review_is_not_offered_json(name: str) -> None:
    text = (PROMPT_PATH.parent / name).read_text(encoding="utf-8")
    card = card_of(text)
    assert card is not None
    (line,) = [x for x in card.splitlines() if x.startswith("- W `review submit")]
    assert "(no `--json`)" in line
