"""083 E1: the after-edit hook lints one web-ui file per edit.

The real script runs under subprocess with the hook JSON on stdin, against a
temp copy of web-ui (SB_WEBUI_DIR). The node_modules of the checkout is linked
in for the lint cases; the "missing" case has none.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.e2e.gh_harness import write_steps_artifact

SWITCHBOARD = Path(__file__).resolve().parents[2]
HOOK = SWITCHBOARD.parent / ".claude" / "hooks" / "after-edit.sh"
REAL_WEB = SWITCHBOARD / "web-ui"


def _run(web: Path, stdin: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "SB_WEBUI_DIR": str(web),
        "CLAUDE_PROJECT_DIR": str(web.parent),
    }
    return subprocess.run(
        [str(HOOK)], input=stdin, capture_output=True, text=True, env=env, timeout=60
    )


def _payload(path: Path) -> str:
    return json.dumps({"tool_name": "Edit", "tool_input": {"file_path": str(path)}})


def _web(tmp: Path, *, modules: bool) -> Path:
    web = tmp / "web-ui"
    (web / "src").mkdir(parents=True)
    shutil.copy(REAL_WEB / "stylelint.config.mjs", web / "stylelint.config.mjs")
    shutil.copy(REAL_WEB / "package.json", web / "package.json")
    if modules:
        os.symlink(REAL_WEB / "node_modules", web / "node_modules")
    return web


def test_after_edit_hook(tmp_path: Path) -> None:
    assert os.access(HOOK, os.X_OK), "hook must be executable"
    steps: list[dict] = []

    # missing node_modules: skip note, exit 0 (needs nothing from the checkout)
    bare = _web(tmp_path / "bare", modules=False)
    css = bare / "src" / "a.css"
    css.write_text(".a { padding: 18px; }\n")
    r = _run(bare, _payload(css))
    assert r.returncode == 0 and "node_modules missing" in r.stderr
    steps.append(
        {"case": "missing node_modules", "exit": r.returncode, "note": "skipped"}
    )

    # unparseable stdin and a non-web-ui / non-lintable file: exit 0
    r = _run(bare, "not json {")
    assert r.returncode == 0 and r.stderr == ""
    steps.append({"case": "unparseable stdin", "exit": r.returncode})
    py = tmp_path / "x.py"
    py.write_text("x = 1\n")
    r = _run(bare, _payload(py))
    assert r.returncode == 0 and r.stderr == ""
    steps.append({"case": "python file", "exit": r.returncode})

    if not (REAL_WEB / "node_modules" / ".bin" / "stylelint").exists():
        pytest.skip("web-ui/node_modules not installed: run pnpm install")
    web = _web(tmp_path / "linked", modules=True)

    bad = web / "src" / "bad.css"
    bad.write_text(".a {\n  color: var(--text);\n  padding: 18px;\n}\n")
    r = _run(web, _payload(bad))
    assert r.returncode == 2, r.stderr
    assert "3:" in r.stderr and "padding" in r.stderr
    steps.append({"case": "padding 18px", "exit": r.returncode, "names_line": "3"})

    good = web / "src" / "good.css"
    good.write_text(
        ".a {\n  color: var(--text);\n  padding: var(--space-2);\n  margin: 0;\n}\n"
    )
    r = _run(web, _payload(good))
    assert r.returncode == 0, r.stderr
    steps.append({"case": "clean css", "exit": r.returncode})

    hexed = web / "src" / "hex.css"
    hexed.write_text(".a { color: var(--text); background: #fff !important; }\n")
    r = _run(web, _payload(hexed))
    assert r.returncode == 2 and "color-no-hex" in r.stderr
    assert "declaration-no-important" in r.stderr
    steps.append({"case": "hex and important", "exit": r.returncode})

    write_steps_artifact("083_after_edit_hook", steps)
