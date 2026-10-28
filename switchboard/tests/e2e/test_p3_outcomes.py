"""P3 Task 8: prompt-digest labels on runs and review outcomes at read time.

Ways it can fail, written before the code:
1. a run's `run.created` event carries no digest (or an empty one), so an
   outcome cannot be traced to the prompts that produced it;
2. the digest does not change when a prompt file, `prompting.py` or a persona
   row changes (every prompt edit would share one score), or changes when
   nothing did (noise);
3. a finding is counted as fixed when the builder disputed it and the
   re-review dropped it (a dismissed finding read as a win), or one still open
   is counted as fixed;
4. a finding of a verdict that never went into a correction is counted as
   posted (an approved review has none, and a stale verdict never reached the
   builder);
5. an operator override (the cap question answered `publish_draft`) is read as
   still open;
6. the table or CLI writes to the live database, or mislabels runs made before
   the digest existed.

031 Task 14: 1 and 3 to 6 were read on Deliver's review loop and went with
it (review_outcomes reads an older daemon's verdicts only); 2 stays.
"""

import shutil

from switchboard.evals import digests


def test_digest_changes_with_prompt_files(tmp_path):
    """Scenario: the digest follows prompt files and prompting.py only."""
    wf = tmp_path / "workflow"
    (wf / "prompts").mkdir(parents=True)
    shutil.copy(digests._WORKFLOW / "prompts" / "followup-v1.md", wf / "prompts")
    (wf / "prompting.py").write_text("X = 1\n")
    base = digests.prompt_files_digest(workflow_dir=wf)
    assert base == digests.prompt_files_digest(workflow_dir=wf)
    (wf / "prompts" / "followup-v1.md").write_text("changed\n")
    edited = digests.prompt_files_digest(workflow_dir=wf)
    assert edited != base
    (wf / "prompting.py").write_text("X = 2\n")
    assert digests.prompt_files_digest(workflow_dir=wf) != edited
    assert digests.prompt_files_digest().startswith("sha256:")
    # a persona never enters the prompt digest, only its own digest
    assert digests.persona_digest("a") != digests.persona_digest("b")
