"""Publish a jam output, send it to the orchestrator (047 Task 7; spec §6).

**Publish** goes through the plan docs PR's path (`docs_pr.publish_locked`,
plan D5): Core, never the agent, fetches the default branch, scans the file,
the PR title and body, commits with git plumbing, pushes without force and
creates or adopts the one draft PR of the output's branch
`sb/jam-<jam_id>-<output_id>`. Each output has one branch, one file and one
PR; publishing another version adds a commit to it.

- spec: `<docs dir>/<date>-<slug>-design.md` (`docs_pr.docs_dir`);
- note: `docs/notes/<date>-<slug>.md`;
- an existing path at the base gets `-2`, `-3`, ...; nothing is overwritten;
- roadmap: `docs/superpowers/followups/README.md` with the item inserted
  before `## Done`, numbered after the highest `### NNN`, between markers
  that a later version replaces (`roadmap_insert`).

**Send as task** posts the draft into the orchestrator chat as the
operator's message (they clicked), the draft fenced as data.
"""

import hashlib
import re
from collections.abc import Awaitable, Callable
from typing import Any

from switchboard.core.service import Core
from switchboard.jams import store
from switchboard.workflow import docs_pr, gitops
from switchboard.workflow.docs_pr import DocsPrRefused
from switchboard.workflow.prompting import fence

ROADMAP_PATH = "docs/superpowers/followups/README.md"
NOTES_DIR = "docs/notes"
SEND_LABEL = "jam_output"
SUBJECT = "jam_output"
_ITEM = re.compile(r"^### (\d{3})\b", re.M)
_DONE = re.compile(r"^## Done\b", re.M)
_HEADING3 = re.compile(r"^### .*$", re.M)


def branch_of(jam_id: str, output_id: str) -> str:
    branch = f"sb/jam-{jam_id}-{output_id}"
    if not re.fullmatch(r"sb/jam-j_[0-9a-f]{12}-o_[0-9a-f]{12}", branch):
        raise ValueError(f"unsafe ids {jam_id!r} {output_id!r}")
    return branch


def _markers(output_id: str) -> tuple[str, str]:
    return (
        f"<!-- switchboard jam output {output_id} -->",
        f"<!-- end switchboard jam output {output_id} -->",
    )


def roadmap_insert(readme: str, section: str, title: str, output_id: str) -> str:
    """The README with the item inserted before `## Done` (or replacing the
    same output's earlier insert). Its first `### ` heading becomes
    `### NNN — <title>`, NNN the highest item number + 1. ValueError: no
    `## Done` heading."""
    start, end = _markers(output_id)
    if start in readme and end in readme:
        a = readme.index(start)
        b = readme.index(end) + len(end)
        old = readme[a:b]
        number = (_ITEM.search(old) or _ITEM.search("### 000")).group(1)  # type: ignore[union-attr]
        rest = readme[:a] + readme[b:]
    else:
        rest = readme
        numbers = [int(n) for n in _ITEM.findall(readme)]
        number = f"{max(numbers, default=0) + 1:03d}"
    done = _DONE.search(rest)
    if done is None:
        raise ValueError(f"{ROADMAP_PATH} has no '## Done' heading to insert before")
    heading = f"### {number} — {title}"
    body = section.strip("\n")
    body = (
        _HEADING3.sub(heading, body, count=1)
        if _HEADING3.search(body)
        else (f"{heading}\n\n{body}")
    )
    block = f"{start}\n{body}\n{end}\n\n"
    return rest[: done.start()] + block + rest[done.start() :]


def _exists(repo: Any, base: str, path: str) -> bool:
    code, _, _ = gitops._git_raw(
        repo, ["cat-file", "-e", f"{gitops._sha(base)}:{path}"]
    )
    return code == 0


def _free_path(repo: Any, base: str, path: str) -> str:
    """`path`, or `<stem>-2.md`, `-3`, ... when the base has it already."""
    if not _exists(repo, base, path):
        return path
    stem = path[: -len(".md")]
    n = 2
    while _exists(repo, base, f"{stem}-{n}.md"):
        n += 1
    return f"{stem}-{n}.md"


def _show(repo: Any, base: str, path: str) -> str | None:
    code, out, _ = gitops._git_raw(repo, ["show", f"{gitops._sha(base)}:{path}"])
    return out if code == 0 else None


def doc_for(core: Core, config: Any, jam: store.Jam, out: store.JamOutput) -> Any:
    repo = config.repo(jam.repo)
    date = core.clock().strftime("%Y-%m-%d")

    def path_for(base: str) -> str:
        if out.kind == "roadmap":
            if not _exists(repo, base, ROADMAP_PATH):
                raise DocsPrRefused(
                    f"Repo {repo.alias} has no {ROADMAP_PATH}, so there is no "
                    "roadmap to add the item to. Publish it as a note instead."
                )
            return ROADMAP_PATH
        if out.kind == "spec":
            folder = docs_pr.docs_dir(repo, base)
            return _free_path(repo, base, f"{folder}/{date}-{out.slug}-design.md")
        return _free_path(repo, base, f"{NOTES_DIR}/{date}-{out.slug}.md")

    def data_for(base: str, path: str) -> bytes:
        if out.kind != "roadmap":
            return out.markdown.encode("utf-8")
        readme = _show(repo, base, path)
        if readme is None:
            raise DocsPrRefused(f"{ROADMAP_PATH} could not be read at {base[:12]}.")
        try:
            text = roadmap_insert(readme, out.markdown, out.title, out.output_id)
        except ValueError as exc:
            raise DocsPrRefused(str(exc)) from exc
        return text.encode("utf-8")

    def body_for(path: str) -> str:
        return (
            "A draft from a Switchboard jam.\n\n"
            f"- Jam: `{jam.jam_id}`\n"
            f"- Output: `{out.output_id}` ({out.kind}, version {out.version})\n"
            f"- File: `{path}`\n\n"
            "The jam's agent wrote it (read-only); Switchboard committed it and "
            "opened this draft. Review it like any other change.\n"
        )

    return docs_pr.Doc(
        subject=(SUBJECT, out.output_id),
        repo=repo,
        text=out.markdown,
        sha256=hashlib.sha256(out.markdown.encode("utf-8")).hexdigest(),
        branch=branch_of(jam.jam_id, out.output_id),
        title=out.title,
        body_for=body_for,
        message=(
            f"docs: {out.title}\n\nFrom Switchboard jam {jam.jam_id}, output "
            f"{out.output_id} version {out.version}.\n"
        ),
        path_for=path_for,
        where="the draft (revise it in the jam)",
        data_for=data_for,
        receipt_extra={"output_id": out.output_id, "version": out.version},
        already="This version is already on {base} at {path}; nothing to publish.",
    )


async def publish(
    engine: Any, jam_id: str, output_id: str, version: int,
    *, allow_findings: str | None = None,
) -> store.JamOutput:  # fmt: skip
    """Publish that version (see the module docstring); the stored row.
    docs_pr's DocsPrRefused (and its Stale / NeedsConfirm) or DocsPrFailed."""
    core: Core = engine.core
    jam = store.get(core, jam_id)
    out = store.version_of(core, output_id, version)
    if out.jam_id != jam.jam_id:
        raise DocsPrRefused(f"output {output_id} is not this jam's")
    if out.unformatted:
        raise DocsPrRefused(
            "This draft could not be formatted; ask the jam for the draft again "
            "before publishing it."
        )
    repo = engine.config.repo(jam.repo)
    if repo.github is None:
        raise DocsPrRefused(
            f"Repo {repo.alias} has no github: in repos.yaml, so there is "
            "nowhere to open a PR."
        )
    if engine.github is None:
        raise DocsPrRefused(
            "GitHub is not connected (run `switchboard github login`), so no PR "
            "can be opened."
        )
    receipt = await docs_pr.publish_locked(
        engine, doc_for(core, engine.config, jam, out), allow_findings
    )
    with core.tx():
        store.set_published_tx(
            core, output_id, version, pr_url=str(receipt["url"]),
            branch=str(receipt["branch"]), path=str(receipt["path"]),
        )  # fmt: skip
    return store.version_of(core, output_id, version)


async def send_as_task(
    core: Core,
    chat: Callable[[str, list[str]], Awaitable[None]] | None,
    jam_id: str,
    output_id: str,
    version: int,
) -> store.JamOutput:
    """The draft into the orchestrator chat as the operator's message.
    ValueError: the orchestrator is off, another jam's output."""
    if chat is None:
        raise ValueError("the orchestrator is off; there is no one to send it to")
    jam = store.get(core, jam_id)
    out = store.version_of(core, output_id, version)
    if out.jam_id != jam.jam_id:
        raise ValueError(f"output {output_id} is not this jam's")
    text = (
        f"Brief from jam {jam.title} ({out.kind} '{out.title}', version "
        f"{out.version}):\n\n{fence(SEND_LABEL, out.markdown)}"
    )
    await chat(text, [])
    with core.tx():
        store.set_sent_tx(core, output_id, version)
    return store.version_of(core, output_id, version)
