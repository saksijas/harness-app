"""083 T2: the written UI rules say what the brief names, stay short, agree with
each other and point at files that exist. Each check fails again when the docs
drift. Ways it can fail, written first: a file over its line limit; a missing
DESIGN.md section or principle; the nested AGENTS.md and the Claude rule saying
different things; a golden file named that does not exist (T3's are marked);
settings missing a deny rule; the reviewer losing its main fallback; shoot.sh
accepting a missing node_modules or losing its screenshot sizes."""

from __future__ import annotations

import json
import os
import pwd
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SWITCHBOARD = Path(__file__).resolve().parents[1]
REPO = SWITCHBOARD.parent
WEB = SWITCHBOARD / "web-ui"
DESIGN = WEB / "DESIGN.md"
SKILL = REPO / ".agents/skills/switchboard-ui/SKILL.md"
SHOOT = REPO / ".agents/skills/switchboard-ui/scripts/shoot.sh"
RULE_UI = REPO / ".claude/rules/ui.md"
RULE_CSS = REPO / ".claude/rules/css-tokens.md"
NESTED = WEB / "AGENTS.md"
COMPONENTS = WEB / "docs/components.md"
GOLDEN_T3 = ["Tile", "StatCard", "Badge", "Button", "Row", "Stepper", "EmptyState"]
# what the nested AGENTS.md and ui.md must both say (case-insensitive substrings)
ESSENTIALS = [
    "DESIGN.md",
    "var(--*)",
    "--shadow-overlay",
    "focus-visible",
    "icon plus a word",
    "one primary button",
    "never restyle",
    "div onclick",
    "toasts only for confirmations",
    "tabular",
    "pnpm lint:css",
    "shoot.sh",
]


def lines(p: Path) -> int:
    return len(p.read_text().splitlines())


def test_files_exist_and_stay_short():
    limits = {DESIGN: 150, SKILL: 80, RULE_UI: 40, RULE_CSS: 40}
    for path, limit in limits.items():
        assert path.is_file(), path
        assert lines(path) <= limit, f"{path.name}: {lines(path)} lines > {limit}"
    assert NESTED.is_file() and COMPONENTS.is_file()


def test_design_has_principles_and_the_eleven_sections():
    text = DESIGN.read_text()
    for name in [
        "Earn attention",
        "Every action looks actionable",
        "Structure is felt, not seen",
        "State is always visible",
        "Thumb first, keyboard too",
        "One accent",
        "Motion explains",
    ]:
        assert name in text, name
    headings = re.findall(r"^## (\d+)\. (.+)$", text, re.M)
    assert [int(n) for n, _ in headings] == list(range(1, 12)), headings
    titles = [t for _, t in headings]
    for expected in [
        "Look",
        "Tokens",
        "Surfaces",
        "Spacing",
        "Which component",
        "Discipline",
        "Status",
        "Type",
        "Motion",
        "Fast reads",
        "Checklist",
    ]:
        assert any(t.startswith(expected) for t in titles), expected
    # the T1 mapping table is a placeholder the controller fills after T1 merges
    assert "<!-- 083 T1 mapping table goes here -->" in text or "SUBSTITUTED" in text


def test_design_carries_the_component_rules():
    text = DESIGN.read_text().lower()
    for needle in [
        "primary, secondary, ghost",
        "`danger`",
        "one primary button per view",
        "visible labels",
        "rows before cards",
        "toasts only for confirmations and undo",
        "one next action",
        "200 ms",
        "400 ms",
        "120 ms",
        "180 ms",
        "280 ms",
        "reduced-motion",
        "never restyle a component from outside",
        "(1) the component as-is",
        "5+ rows and 3+ columns",
        "icon plus a word",
        "tabular",
        "docs/tokens.md",
    ]:
        assert needle in text, needle
    # every rule names a source
    assert all(
        tag in DESIGN.read_text()
        for tag in ["[platform", "[jo-loans", "[sb", "[research"]
    )


def test_nested_agents_md_and_claude_rule_say_the_same_essentials():
    ui, nested = RULE_UI.read_text().lower(), NESTED.read_text().lower()
    for needle in ESSENTIALS:
        assert needle.lower() in ui, f"ui.md lacks {needle}"
        assert needle.lower() in nested, f"web-ui/AGENTS.md lacks {needle}"
    # the css rule agrees on the token and flat rules
    css = RULE_CSS.read_text().lower()
    for needle in [
        "var(--*)",
        "--shadow-overlay",
        "focus-visible",
        "!important",
        "icon and a word",
    ]:
        assert needle in css, f"css-tokens.md lacks {needle}"


def test_skill_names_golden_files_and_workflow():
    text = SKILL.read_text()
    assert "DESIGN.md" in text and "shoot.sh" in text
    assert "pnpm exec stylelint <files you touched>" in text and "typecheck" in text
    # the workflow is followable today: the gallery is marked, fixtures are documented
    assert "Available after T3" in text and "/_dev/gallery" in text
    assert "SHOOT_API=file.json" in text and "missing fixture" in text
    assert "/tmp/shoot/<route>-<pid>/" in text
    for banned in [
        "Gradients",
        "blur",
        "shadows on in-flow",
        "new accent hues",
        "Emoji",
        "placeholder-only",
        "div onClick",
    ]:
        assert banned.lower() in text.lower(), banned
    for name in GOLDEN_T3:
        assert f"{name}.tsx" in text, name
    # T3's files are marked until T3 creates them; the rest must exist now
    for rel in re.findall(r"`(src/[\w/]+\.tsx)`( \(T3\))?", text):
        path, t3 = rel
        if t3 or Path(path).stem in GOLDEN_T3:
            continue
        assert (WEB / path).is_file(), path
    assert (WEB / "src/components/DecisionCard.tsx").is_file()
    assert (WEB / "src/pages/Worktrees.tsx").is_file()


def test_components_inventory_covers_the_primitives():
    text = COMPONENTS.read_text()
    for name in [
        "Tile",
        "StatCard",
        "Board",
        "Badge",
        "Button",
        "Row",
        "Stepper",
        "EmptyState",
        "DecisionCard",
        "StatusPill",
        "Table",
    ]:
        assert f"`{name}`" in text or name == "Table", name
    for rel in re.findall(r"`((?:components|pages)/\w+\.tsx)`(?! \(T3\))", text):
        # a row that says (T3) is not required to exist yet
        line = next(x for x in text.splitlines() if rel in x)
        if "(T3)" in line:
            continue
        assert (WEB / "src" / rel).is_file(), rel


def test_settings_deny_secrets_and_force_push_and_keep_the_hook():
    d = json.loads((REPO / ".claude/settings.json").read_text())
    deny = d["permissions"]["deny"]
    for rule in [
        "Read(./.env*)",
        "Bash(git push --force*)",
        "Bash(git push -f*)",
        "Bash(git push * -f*)",
        "Bash(git push --force-with-lease*)",
        "Bash(git push * +*)",
    ]:
        assert rule in deny, rule
    assert d["hooks"]["PostToolUse"], "E1's hook must stay"


def test_ui_reviewer_falls_back_to_main_and_adds_the_guidelines_pass():
    text = (REPO / ".claude/agents/ui-reviewer.md").read_text()
    assert "origin/main" in text and "else `main`" in text
    assert "web-interface-guidelines" in text
    assert (
        "guidelines not fetched" in text
    )  # the failure path is a note, not a failed review


def test_links_from_the_entry_points_resolve():
    root = (REPO / "AGENTS.md").read_text()
    assert (
        "switchboard/web-ui/DESIGN.md" in root
        and "switchboard/web-ui/AGENTS.md" in root
    )
    copy = (WEB / "src/COPY.md").read_text()
    link = re.search(r"\]\((\.\./DESIGN\.md)\)", copy)
    assert link and (WEB / "src" / link.group(1)).resolve() == DESIGN.resolve()


# shoot.sh: one test per branch (missing node_modules; the screenshot matrix)
def test_shoot_sh_fails_closed_without_node_modules(tmp_path):
    tree = tmp_path / "repo"
    (tree / ".agents/skills/switchboard-ui/scripts").mkdir(parents=True)
    (tree / "switchboard/web-ui").mkdir(parents=True)
    script = tree / ".agents/skills/switchboard-ui/scripts/shoot.sh"
    shutil.copy(SHOOT, script)
    r = subprocess.run(
        ["bash", str(script), "/x"], capture_output=True, text=True, timeout=30
    )
    assert r.returncode == 1
    assert "node_modules missing" in r.stderr


def test_shoot_sh_covers_two_sizes_two_themes_into_a_per_run_folder():
    sh, spec = SHOOT.read_text(), (WEB / "e2e/shoot.spec.ts").read_text()
    assert 'out="/tmp/shoot/${slug}-$$"' in sh and "rm -rf" not in sh
    assert "empty JSON" not in sh
    assert "SHOOT_OUT" in sh and "SHOOT_OUT" in spec
    assert "width: 390, height: 844" in spec and "width: 1280, height: 800" in spec
    assert '["dark", "light"]' in spec
    assert (WEB / "playwright.shoot.config.ts").is_file()
    assert SHOOT.stat().st_mode & 0o111, "shoot.sh must be executable"


NEEDS_WEB = pytest.mark.skipif(
    not (WEB / "node_modules").is_dir(), reason="web-ui dependencies are not installed"
)


def _browser_cache() -> Path:
    # the suite isolates HOME, so point Playwright at the real browser cache
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    for c in (home / "Library/Caches/ms-playwright", home / ".cache/ms-playwright"):
        if c.is_dir():
            return c
    pytest.skip("Chromium is not installed for Playwright")


@NEEDS_WEB
def test_shoot_sh_runs_on_home_writes_four_shots_and_lists_the_404_paths():
    env = {**os.environ, "PLAYWRIGHT_BROWSERS_PATH": str(_browser_cache())}
    r = subprocess.run(
        ["bash", str(SHOOT), "/"], capture_output=True, text=True, timeout=300, env=env
    )
    assert r.returncode == 0, r.stderr[-800:] + r.stdout[-800:]
    out = Path(re.search(r"^shots: (\S+)$", r.stdout, re.M).group(1))
    assert re.fullmatch(r"/tmp/shoot/home-\d+", str(out)), out
    names = sorted(p.name for p in out.glob("*.png"))
    assert names == [
        "home-dark-1280x800.png",
        "home-dark-390x844.png",
        "home-light-1280x800.png",
        "home-light-390x844.png",
    ]
    assert all((out / n).stat().st_size > 2000 for n in names)
    # Home asks for /api/gate, which has no fixture: the run says so
    assert "no fixture" in r.stdout and "/api/gate" in r.stdout


@NEEDS_WEB
def test_shoot_sh_uses_a_fixture_file_so_the_path_is_no_longer_listed(tmp_path):
    fx = tmp_path / "api.json"
    fx.write_text('{"/api/gate": null}')
    env = {
        **os.environ,
        "PLAYWRIGHT_BROWSERS_PATH": str(_browser_cache()),
        "SHOOT_API": str(fx),
    }
    r = subprocess.run(
        ["bash", str(SHOOT), "/"], capture_output=True, text=True, timeout=300, env=env
    )
    assert r.returncode == 0, r.stderr[-800:] + r.stdout[-800:]
    assert "/api/gate" not in r.stdout


@NEEDS_WEB
def test_shoot_sh_fails_closed_when_the_spec_is_skipped_for_lack_of_chromium(tmp_path):
    env = {**os.environ, "PLAYWRIGHT_BROWSERS_PATH": str(tmp_path)}
    r = subprocess.run(
        ["bash", str(SHOOT), "/"], capture_output=True, text=True, timeout=300, env=env
    )
    assert r.returncode == 1
    assert "no screenshots written" in r.stderr


# One source per fact: DESIGN.md holds the rules; derived files point at its sections.
DERIVED = [RULE_UI, RULE_CSS, NESTED]
CITE = re.compile(r"DESIGN §(\d+)")
MAGIC = re.compile(r"\b\d+ ?ms\b|\b44 ?px\b|\b200\b|\b400\b|\b(640|1024)\b")


def _design_sections() -> set[int]:
    return {int(n) for n in re.findall(r"^## (\d+)\. ", DESIGN.read_text(), re.M)}


def _bullets(text: str) -> list[str]:
    return [x for x in text.splitlines() if x.startswith("- ")]


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    rest = text[start + len(heading) :]
    nxt = re.search(r"^## ", rest, re.M)
    return heading + (rest[: nxt.start()] if nxt else rest)


@pytest.mark.parametrize("path", DERIVED, ids=lambda p: p.name)
def test_every_rule_bullet_cites_an_existing_design_section(path):
    sections = _design_sections()
    bullets = _bullets(path.read_text())
    assert bullets, path
    for b in bullets:
        if b.startswith("- The skill") or b.startswith("- Repo-wide"):
            continue
        cited = {int(n) for n in CITE.findall(b)} | {
            int(n) for n in re.findall(r"§(\d+)", b)
        }
        assert cited, f"{path.name}: no DESIGN § cited: {b}"
        assert cited <= sections, f"{path.name}: unknown section in: {b}"


def test_every_skill_checklist_item_cites_an_existing_design_section():
    text = SKILL.read_text()
    sections = _design_sections()
    items = _bullets(_section(text, "## Checklist"))
    assert len(items) >= 8
    for b in items:
        cited = {int(n) for n in CITE.findall(b)}
        assert cited and cited <= sections, b
    banned = _section(text, "## Banned")
    assert {int(n) for n in CITE.findall(banned.splitlines()[0])} <= sections
    assert CITE.search(banned.splitlines()[0]), "the Banned heading cites DESIGN"


@pytest.mark.parametrize("path", [*DERIVED, SKILL], ids=lambda p: p.name)
def test_derived_files_repeat_no_magic_numbers(path):
    body = re.sub(r"`[^`]*`", "", path.read_text())
    assert not MAGIC.search(body), (path.name, MAGIC.search(body).group(0))


def test_design_states_the_radii_the_tokens_and_the_mapping_table():
    text = DESIGN.read_text()
    assert "`--r-sm` 8" in text and "`--r-md` 12" in text
    assert "`--r-sheet` 14" in text and "`--r-pill`" in text
    for hdr in ["| Role | Jo source | Dark | Light | Flag |"]:
        assert hdr in text
    assert "SUBSTITUTED" in text and "<!-- 083 T1 mapping" not in text


def test_every_token_design_names_exists_in_tokens_css():
    css = (WEB / "src/styles/tokens.css").read_text()
    declared = set(re.findall(r"(--[\w-]+)\s*:", css))
    named = set(re.findall(r"`(--[\w-]+)`", DESIGN.read_text()))
    # --tap is declared; `--*` and the family names written with `..` are not tokens
    assert named - declared == set(), sorted(named - declared)


def test_design_source_tags_cover_tokens_type_and_checklist():
    text = DESIGN.read_text()
    for heading in ["## 2. Tokens", "## 8. Type", "## 11. Checklist"]:
        body = _section(text, heading)
        bullets = [
            x for x in body.splitlines() if x.startswith("- ") or re.match(r"\d+\. ", x)
        ]
        untagged = [x for x in bullets if not re.search(r"\[[a-z]", x)]
        assert not untagged, (heading, untagged)
