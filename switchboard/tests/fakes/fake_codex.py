# switchboard/tests/fakes/fake_codex.py
import json
import os
import sys
from pathlib import Path
from typing import Any

SERVER = Path(__file__).with_name("fake_codex_app_server.py")


class FakeCodex:
    """Command + env that launch the scripted app-server as a real subprocess."""

    def __init__(self, tmp_path: Path, script: dict[str, Any] | None = None) -> None:
        self.script_path = tmp_path / "fake_codex_script.json"
        self.log_path = tmp_path / "fake_codex.log"
        self.script_path.write_text(json.dumps(script or {}))
        self.log_path.write_text("")
        self.command = [sys.executable, str(SERVER)]
        self.env = {
            "PATH": os.environ.get("PATH", ""),
            "FAKE_CODEX_SCRIPT": str(self.script_path),
            "FAKE_CODEX_LOG": str(self.log_path),
        }

    def records(self) -> list[dict[str, Any]]:
        lines = self.log_path.read_text().splitlines()
        return [json.loads(line) for line in lines if line]

    def received(self, method: str) -> list[dict[str, Any]]:
        return [
            r["recv"].get("params", {})
            for r in self.records()
            if r.get("recv", {}).get("method") == method
        ]
