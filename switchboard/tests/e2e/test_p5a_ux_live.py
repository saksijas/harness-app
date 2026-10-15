"""P5a Task 6, live: the real browser. `uv run pytest -m live
tests/e2e/test_p5a_ux_live.py` (needs `pnpm install` and `pnpm run build` in
web-ui/ and a Chromium for Playwright). The demo daemon, Playwright and axe are
real; the model is the world's fake."""

import json
import sys
from pathlib import Path

import pytest

from switchboard.improve import ux
from tests.e2e.p5a_harness import ImproveWorld

pytestmark = pytest.mark.live


def test_real_browser_review(tmp_path, monkeypatch):
    # The world points HOME at a temp dir; Playwright's browsers live under
    # the real one.
    cache = "Library/Caches" if sys.platform == "darwin" else ".cache"
    monkeypatch.setenv(
        "PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / cache / "ms-playwright")
    )
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        settings = w.config.settings.improve
        capture = w.call(
            ux.NodeCapturer().capture, list(settings.ux_routes), list(ux.SIZES),
            tmp_path / "shots",
        )  # fmt: skip
        assert len(capture.shots) == len(settings.ux_routes) * 2
        assert all(s.path.stat().st_size > 1000 for s in capture.shots)
        # the whole run, with the real capturer and a scripted model
        w.script_model("ux", json.dumps({"findings": []}))
        made = w.call(
            ux.run_ux, w.core, settings, now=w.clock(), judge=w.ux_judge,
            capturer=ux.NodeCapturer(),
        )  # fmt: skip
        assert made == len([f for f in w.findings()])
        assert (w.core.get_kv(ux.LAST_KEY) or "").startswith("ok") or "no spare" in (
            w.core.get_kv(ux.LAST_KEY) or ""
        )
    finally:
        w.stop()
