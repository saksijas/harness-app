"""A stand-in for the platform's scripts/crew/crew.py (088 T5). The adapter's
child env is exact, so the mode comes from a `.fake_mode` file in the cwd."""

import json
import os
import sys
import time
from pathlib import Path

mode = Path(".fake_mode").read_text().strip() if Path(".fake_mode").exists() else "ok"
args = sys.argv[1:]
item = {
    "person": "Mustafa", "issue": "JO-1", "kind": "T2", "question": "Ship it?",
    "default": None, "byDate": None, "ageHours": 1.5, "pr": None,
    "subject": None, "askId": "c-1", "title": "A title",
    "url": "https://linear.app/x/JO-1",
}  # fmt: skip
doc = {
    "asOf": "2026-11-17T10:00:00Z", "since": "2026-11-16T10:00:00Z",
    "nextSitting": "2026-11-17T14:00:00Z", "items": [item], "unread": [],
}  # fmt: skip

if mode == "env":
    print(json.dumps({"env": dict(os.environ), "args": args, "cwd": os.getcwd()}))
elif mode == "stderr":  # 088 R2: a failure with a key on stderr
    for n in range(30):
        print(f"trace line {n}", file=sys.stderr)
    print(f"leak {os.environ.get('LINEAR_API_KEY')}", file=sys.stderr)
    print(json.dumps({"reason": "bridge rule: KeyError: 'x'"}))
    sys.exit(2)
elif mode == "sleep":
    time.sleep(60)
elif mode == "credential":
    print("host: credential SLACK_USER_TOKEN")
    sys.exit(2)
elif mode == "rule_credential":
    reason = "host: credential LINEAR_API_KEY"
    print(json.dumps({"linear": "skipped", "slack": "skipped", "ruling": None,
                      "line": None, "reason": reason}))  # fmt: skip
    sys.exit(2)
elif mode == "partial":
    doc["unread"] = ["the alarms: store unreadable"]
    print(json.dumps(doc))
    sys.exit(1)
elif args[0] == "rule" and mode == "refuse":
    print(json.dumps({"linear": "skipped", "slack": "skipped", "ruling": None,
                      "line": None, "reason": "already ruled"}))  # fmt: skip
    sys.exit(1)
elif args[0] == "rule":
    print(json.dumps({"linear": "posted", "slack": "posted", "ruling": "r-1",
                      "line": "ruled: yes", "reason": None, "args": args}))  # fmt: skip
else:
    print(json.dumps({**doc, "args": args}))
