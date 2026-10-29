"""stacked PRs Task 1: a composed task's PR stack rows (`compose/records.py`
`pr_stack`, `add_pr_tx`) in isolation.

Ways it could fail, written before the code:
1. a legacy task (its PR in composed_tasks, no row) reads as no stack, or as
   a stack with the wrong head or base;
2. a task with no PR reads as a stack of one;
3. a later PR moves composed_tasks.pr_url/pr_number off the bottom PR (the
   intake write-back and agents' own-PR access read those);
4. positions skip or repeat, or rows come back out of order;
5. a write outside core.tx() is accepted.
"""

import pytest

from switchboard.compose import admit, records
from switchboard.core.service import Core

URL = "https://github.com/o/app/pull/{}"


@pytest.fixture
def cfg(config):
    config.settings.compose.enabled = True
    config.repos[0].github = "o/app"
    return config


@pytest.fixture
def t(core: Core, cfg) -> str:
    got = admit.admit_composed(
        core, cfg, title="Login", repo="app", goal="g",
        started_by="operator", origin="dashboard",
    )  # fmt: skip
    assert got.task is not None, got.error
    return got.task.id


def add(core: Core, t: str, n: int, head: str, base: str) -> records.StackPr:
    with core.tx():
        return records.add_pr_tx(
            core, t, head=head, base=base, number=n, url=URL.format(n),
            head_sha="a" * 40, draft=False,
        )  # fmt: skip


def test_no_pr_is_no_stack(core, t):
    assert records.pr_stack(core, t) == []


def test_a_legacy_pr_reads_as_a_stack_of_one(core, t, cfg):
    with core.tx():
        records.update_tx(core, t, pr_url=URL.format(7), pr_number=7)
    (only,) = records.pr_stack(core, t)
    c = records.get(core, t)
    assert (only.position, only.head, only.base, only.number, only.url) == (
        1, c.branch, cfg.repos[0].default_branch, 7, URL.format(7),
    )  # fmt: skip
    assert only.recorded is False
    assert records.pr_rows(core, t) == []


def test_the_stack_grows_bottom_up_and_keeps_the_bottom_pr(core, t):
    branch = str(records.get(core, t).branch)
    one = add(core, t, 12, branch, "main")
    two = add(core, t, 13, f"{branch}-api", branch)
    assert (one.position, two.position) == (1, 2)
    assert [p.number for p in records.pr_stack(core, t)] == [12, 13]
    c = records.get(core, t)
    assert (c.pr_number, c.pr_url) == (12, URL.format(12))
    assert records.stack_pr_of(core, URL.format(13)) == two
    with core.tx():
        records.set_pr_base_tx(core, t, 2, "main")
    moved = records.pr_stack(core, t)[1]
    assert moved.base == "main" and moved.retargeted_at is not None


def test_writes_need_a_transaction(core, t):
    with pytest.raises(AssertionError):
        records.add_pr_tx(
            core, t, head="h", base="main", number=1, url=URL.format(1),
            head_sha="a" * 40, draft=False,
        )  # fmt: skip
