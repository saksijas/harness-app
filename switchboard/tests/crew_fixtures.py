"""052: the fake crew for tests (tests/fakes/fake_crew.py), installed into a
temp dir as an executable with this interpreter's shebang. Never the real
crew; CREW_HOME is a temp dir, never ~/.crew."""

import json
import stat
import sys
from pathlib import Path
from typing import Any

from switchboard.config import CrewSettings

SOURCE = Path(__file__).parent / "fakes" / "fake_crew.py"


class FakeCrew:
    def __init__(self, root: Path) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.home = root / "crew-home"
        self.home.mkdir(exist_ok=True)
        self.bin = root / "crew"
        self.bin.write_text(f"#!{sys.executable}\n" + SOURCE.read_text())
        self.bin.chmod(self.bin.stat().st_mode | stat.S_IXUSR)

    @property
    def config(self) -> dict[str, Any]:
        """The `crew:` block, as switchboard.yaml holds it."""
        return {"enabled": True, "bin": str(self.bin), "home": str(self.home),
                "timeout_s": 5}  # fmt: skip

    @property
    def settings(self) -> CrewSettings:
        return CrewSettings(**self.config)

    @property
    def state(self) -> dict[str, Any]:
        p = self.home / "fake_crew.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def set(self, **kw: Any) -> None:
        """Change the fake's state; like crew v1.1, a stop-all change also
        writes or removes `$CREW_HOME/stop-all`."""
        s = self.state
        s.update(kw)
        (self.home / "fake_crew.json").write_text(json.dumps(s))
        if "stop_all" in kw:
            row = kw["stop_all"]
            if row:
                self.flag_file.write_text(json.dumps({
                    "by": row.get("by"), "at": row.get("at"),
                    "reason": row.get("reason") or None,
                }) + "\n")  # fmt: skip
            else:
                self.flag_file.unlink(missing_ok=True)

    @property
    def flag_file(self) -> Path:
        return self.home / "stop-all"

    def calls(self) -> list[dict[str, Any]]:
        p = self.home / "fake_crew_calls.jsonl"
        if not p.exists():
            return []
        return [json.loads(line) for line in p.read_text().splitlines()]

    def commands(self) -> list[list[str]]:
        return [c["argv"] for c in self.calls()]

    def stops(self) -> list[dict[str, Any]]:
        return list(self.state.get("stops", []))

    # 054: crew's learner, as far as a test needs it
    def knobs(self) -> dict[str, dict[str, Any]]:
        return dict(self.state.get("knobs", {}))

    def metrics(self, day: str) -> dict[str, float]:
        return dict(self.state.get("metrics", {}).get(day, {}))

    def trial(self, name: str, direction: int) -> Any:
        """One learner step of `name` (crew's `Knob.step`: an eighth of the
        range, at least 1; the next or previous choice), written to the lock
        as a trial does. None (nothing written) when it is at its bound."""
        k = self.knobs()[name]
        lock = self.state.get("lock", {})
        v = lock.get(name, k["value"])
        if k.get("choices"):
            i = k["choices"].index(v) + direction if v in k["choices"] else -1
            new = k["choices"][i] if 0 <= i < len(k["choices"]) else None
        else:
            v = min(max(v, k["min"]), k["max"])
            size = max(1, (k["max"] - k["min"]) // 8)
            new = min(max(v + direction * size, k["min"]), k["max"])
            new = None if new == v else new
        if new is not None:
            self.set(lock={**lock, name: new})
        return new

    # end 054


def fake_crew(root: Path) -> FakeCrew:
    return FakeCrew(root)
