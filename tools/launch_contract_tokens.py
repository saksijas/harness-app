"""INFRA-545: approximate launch-contract tokens per launched role prompt.

The launch contract is what a seat is handed at launch: the role prompt
(with its generated command card) plus, for the Builder and the Reviewer,
the packaged review contract ``seat_packages`` appends after a ``---``
separator. The per-project checklist pointer and the opt-in long-wait
line are one line each and left out.

Tokens are APPROXIMATED as characters / 4 (no tokenizer dependency);
compare numbers from this script only with each other.

Usage::

    uv run python tools/launch_contract_tokens.py            # working tree
    uv run python tools/launch_contract_tokens.py --ref origin/main
"""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

from hermes_orchestrator.capabilities import CARD_TARGETS
from hermes_orchestrator.seat_packages import REVIEW_CONTRACT_ROLES

REPO_ROOT = Path(__file__).resolve().parents[1]

#: prompt file -> seat-package role (``harness`` is the operational lane):
#: the capability registry's own card targets, never a copy.
PROMPTS: dict[str, str] = CARD_TARGETS

REVIEW_CONTRACT = "review-contract.md"


def _read(name: str, ref: str | None) -> str:
    if ref is None:
        return (REPO_ROOT / "prompts" / name).read_text(encoding="utf-8")
    return subprocess.run(
        ["git", "-C", str(REPO_ROOT), "show", f"{ref}:prompts/{name}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def launch_contract(name: str, ref: str | None = None) -> str:
    text = _read(name, ref)
    if PROMPTS[name] in REVIEW_CONTRACT_ROLES:
        contract = _read(REVIEW_CONTRACT, ref).strip()
        text = f"{text.rstrip(chr(10))}\n\n---\n\n{contract}\n"
    return text


def approx_tokens(text: str) -> int:
    return round(len(text) / 4)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ref", default=None, help="measure a git ref")
    args = parser.parse_args()
    print(f"{'prompt':26} {'lines':>6} {'chars':>7} {'~tokens':>8}")
    for name in PROMPTS:
        text = launch_contract(name, args.ref)
        print(
            f"{name:26} {len(text.splitlines()):>6} {len(text):>7} "
            f"{approx_tokens(text):>8}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
