"""The operator-facing label of every question action (M4 final product).

One table, `action_labels.json`, for Telegram (`channels/render.py`) and the
dashboard (`web-ui/src/components/QuestionCard.tsx` imports the same file),
so a button reads the same wherever the operator answers."""

import json
from pathlib import Path

TABLE_PATH = Path(__file__).with_name("action_labels.json")

ACTION_LABELS: dict[str, str] = json.loads(TABLE_PATH.read_text())
