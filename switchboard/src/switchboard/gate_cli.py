"""034 Task 4: `switchboard gate [--json]` prints the gate checklist and the
interrupt counter (spec 2026-11-03-034): the text Telegram's `/gate` shows
(`core.gate.text`), or with `--json` the API's `GET /api/gate`. Read-only:
results are recorded on the web, in Telegram or in chat, where who recorded
them is known (D8). Opens Core like `switchboard grants`.
"""

import argparse
import json

from switchboard.config import Config, add_config_argument


def add_parsers(sub: argparse._SubParsersAction) -> None:
    top = sub.add_parser(
        "gate", help="the 034 gate checklist (k/n) and interrupts per day"
    )
    top.add_argument("--json", action="store_true")
    add_config_argument(top)


def run(args: argparse.Namespace, config: Config) -> int:
    from switchboard.core import gate
    from switchboard.grants_cli import _core, _refuse
    from switchboard.web.gate_api import gate_out

    core = _core(config)
    if isinstance(core, str):
        return _refuse(core)
    try:
        if args.json:
            print(json.dumps(gate_out(core).model_dump(), indent=2, sort_keys=True))
        else:
            print(gate.text(core))
        return 0
    finally:
        core.conn.close()
