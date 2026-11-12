"""Reviewer-wiki pages (079 D2; port of control-center `wiki/pages.ts`).

A page is `<kind dir>/<slug>.md`: YAML frontmatter (`title, kind, repos,
paths, keywords, entities, updated`), then `## Brief` (the only part a prompt
ever gets), `## Facts`, `## What has gone wrong`, `## Related` and, on a stub,
`## Wanted`. Root files `index.md` and `log.md` are not pages. Pure.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Final

import yaml

#: Folder -> the kind its pages must declare.
KIND_DIRS: Final = {"repos": "repo", "products": "product", "entities": "entity"}
KINDS: Final = tuple(KIND_DIRS.values())
INDEX, LOG = "index.md", "log.md"
ROOT_FILES: Final = (INDEX, LOG)
PAGE_PATH = re.compile(r"^(repos|products|entities)/[a-z0-9][a-z0-9-]*\.md$")
_FM = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?", re.DOTALL)
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HEAD = re.compile(r"^##\s+(.+?)\s*$")


@dataclass(frozen=True)
class Frontmatter:
    title: str
    kind: str
    repos: tuple[str, ...]
    paths: tuple[str, ...]
    keywords: tuple[str, ...]
    entities: tuple[str, ...]
    updated: str


@dataclass(frozen=True)
class Page:
    rel: str  # `repos/fee-rounding.md`
    text: str
    fm: Frontmatter | None
    fm_error: str | None
    sections: dict[str, str] = field(default_factory=dict)

    @property
    def name(self) -> str:  # `repos/fee-rounding`
        return self.rel.removesuffix(".md")

    @property
    def slug(self) -> str:
        return self.name.rsplit("/", 1)[-1]

    @property
    def brief(self) -> str:
        return self.sections.get("Brief", "")


def is_page_path(rel: str) -> bool:
    return PAGE_PATH.fullmatch(rel) is not None


def _strings(value: object) -> tuple[str, ...] | None:
    if value is None:
        return ()
    if isinstance(value, list) and all(isinstance(x, str) for x in value):
        return tuple(x.strip() for x in value if x.strip())
    return None


def parse_frontmatter(text: str) -> tuple[Frontmatter | None, str | None, str]:
    """(frontmatter, why it did not parse, the body after it)."""
    m = _FM.match(text)
    if m is None:
        return None, "no frontmatter (--- ... --- at the top)", text
    body = text[m.end() :]
    try:
        raw = yaml.safe_load(m.group(1))
    except yaml.YAMLError as exc:
        return None, f"frontmatter is not YAML: {str(exc).splitlines()[0]}", body
    if not isinstance(raw, dict):
        return None, "frontmatter is not a mapping", body
    lists = {
        k: _strings(raw.get(k)) for k in ("repos", "paths", "keywords", "entities")
    }
    updated = raw.get("updated")
    day = updated.isoformat() if isinstance(updated, date) else str(updated or "")
    bad = [f"{k} (a list of strings)" for k, v in lists.items() if v is None]
    title = raw.get("title")
    if not isinstance(title, str) or not title.strip():
        bad.insert(0, "title")
    if not isinstance(raw.get("kind"), str):
        bad.append("kind")
    if not _DAY.fullmatch(day):
        bad.append("updated (YYYY-MM-DD)")
    if bad:
        return None, f"frontmatter: missing or bad {', '.join(bad)}", body
    assert isinstance(title, str)
    return (
        Frontmatter(
            title=title.strip(),
            kind=str(raw["kind"]),
            repos=lists["repos"] or (),
            paths=lists["paths"] or (),
            keywords=lists["keywords"] or (),
            entities=lists["entities"] or (),
            updated=day,
        ),
        None,
        body,
    )


def sections_of(body: str) -> dict[str, str]:
    """`## Heading` -> its body (trimmed); text before the first is under ''."""
    out: dict[str, list[str]] = {}
    head = ""
    for line in body.split("\n"):
        m = _HEAD.match(line)
        if m is not None and not line.startswith("###"):
            head = m.group(1)
            out.setdefault(head, [])
        else:
            out.setdefault(head, []).append(line)
    return {k: "\n".join(v).strip() for k, v in out.items()}


def parse_page(rel: str, text: str) -> Page:
    fm, error, body = parse_frontmatter(text)
    return Page(rel=rel, text=text, fm=fm, fm_error=error, sections=sections_of(body))


def is_stub(page: Page) -> bool:
    """No Brief yet (or one that says it is a stub): never injected."""
    brief = re.sub(r"<!--.*?-->", "", page.brief, flags=re.DOTALL).strip()
    return brief == "" or re.match(r"^_?\(?stub\b", brief, re.IGNORECASE) is not None
