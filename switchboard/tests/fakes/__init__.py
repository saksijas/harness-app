"""Fakes at the external boundaries, and the one way to install the fake gh."""

import sys
from pathlib import Path

FAKE_GH = Path(__file__).parent / "fake_gh.py"


def install_fake_gh(exe: Path) -> Path:
    """`exe`: tests/fakes/fake_gh.py, run by the test's own interpreter. Never
    its `#!/usr/bin/env python3`: a python3 first on PATH older than 3.10
    (macOS's /usr/bin/python3) cannot run the fake, every gh call fails, and
    push_branch refuses (fail closed). That is how 072's first build lost 12
    E2E cases."""
    exe.write_text(f"#!{sys.executable}\n" + FAKE_GH.read_text().split("\n", 1)[1])
    exe.chmod(0o755)
    return exe
