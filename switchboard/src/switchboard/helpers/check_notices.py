"""028 Task 3: the operator's notes about classified check failures.

Spec 2026-11-03-028 §6. Each note is sent once, deduped by its attention key
(`attention_items.key` is unique): an inherited failure once per (repo, base
SHA), a broken command once per (repo, command, base SHA). The notice row
and its attention item are written in one transaction and posted after the
commit, like `prwatch.notices`. The text is Core's own: the repo alias,
check names from repos.yaml and a short SHA; a broken command's cause line
goes through `validation.config_error` (paths cut, SHAs dropped).
"""

import logging

from switchboard import attention_store
from switchboard.attention import Event
from switchboard.core.service import Core
from switchboard.prwatch import notices
from switchboard.workflow import validation

log = logging.getLogger(__name__)

INHERITED_KIND = "check.inherited"
BROKEN_KIND = "config_error"
INHERITED_TEXT = (
    "The {repo} checks {names} fail at {sha7} (the base) too: work goes on,"
    " and agents are told they are not theirs to fix."
)
BROKEN_TEXT = (
    "The {repo} check `{name}` can't run at {sha7} either."
    " Fix it in the validator, then Retry."
)


def inherited_key(repo: str, base_sha: str) -> str:
    return f"check_inherited:{repo}:{base_sha}"


def broken_key(repo: str, name: str, base_sha: str) -> str:
    return f"check_broken:{repo}:{name}:{base_sha}"


def _once(core: Core, kind: str, key: str, text: str, task_id: str | None) -> bool:
    if attention_store.item_for_key(core, key) is not None:
        return False
    with core.tx():
        if attention_store.item_for_key(core, key) is not None:
            return False
        channel = "telegram" if notices.bound(core) else "web"
        message_id = core._record_message_tx(
            "core_to_user", channel, text, kind="notice"
        )
        attention_store.record_tx(
            core, Event(kind, key, task_id, core.clock()), message_id=message_id
        )
    notices.post(core, message_id)
    return True


def inherited_once(
    core: Core, *, repo: str, base_sha: str, names: list[str], task_id: str | None
) -> bool:
    """One unread note per (repo, base SHA); True when it was new."""
    text = INHERITED_TEXT.format(repo=repo, names=", ".join(names), sha7=base_sha[:7])
    return _once(core, INHERITED_KIND, inherited_key(repo, base_sha), text, task_id)


def broken_once(
    core: Core,
    *,
    repo: str,
    name: str,
    base_sha: str,
    output: str,
    exit_code: int | None,
    task_id: str | None,
) -> bool:
    """One config-error interrupt per (repo, command, base SHA); True when
    it was new. The config-error text when the output gives a cause."""
    err = validation.config_error(
        repo, name, validation.CommandResult(exit_code, output)
    )
    text = (
        err.text
        if err is not None
        else BROKEN_TEXT.format(repo=repo, name=name, sha7=base_sha[:7])
    )
    return _once(core, BROKEN_KIND, broken_key(repo, name, base_sha), text, task_id)
