"""Shared fakes for the Telegram channel tests (not a test module)."""

import asyncio
from types import SimpleNamespace
from typing import Any

from switchboard import attention_store  # Pair Task 3
from switchboard.attention import Event  # Pair Task 3
from switchboard.channels.telegram import TelegramChannel
from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect, new_id  # Pair Task 3: new_id
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo

CHAT = 42
BASE = "https://box.ts.net"


class FakeApi:
    """Stands in for TelegramApi: records calls, scripts failures and updates."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.edits: list[tuple[int, int, str]] = []
        self.acks: list[tuple[str, str]] = []
        self.failures: list[BaseException] = []  # raised by the next sends
        self.updates: list[list[dict[str, Any]]] = []  # batches for get_updates
        self.offsets: list[int | None] = []
        self.closed = False
        self._next_id = 100
        # mockups Task 5: sendPhoto / sendMediaGroup calls, each as
        # {method, items: [[sha256 prefix, caption]], silent, before} where
        # `before` is how many messages `sent` held (the text sent next).
        self.photos: list[dict[str, Any]] = []
        self.photo_failures: list[BaseException] = []  # raised by the next ones
        # end mockups Task 5

    # mockups Task 5
    def _photo(self, method: str, items: list[tuple[bytes, str]], silent: bool):
        import hashlib

        if self.photo_failures:
            raise self.photo_failures.pop(0)
        self.photos.append(
            {
                "method": method,
                "items": [[hashlib.sha256(p).hexdigest()[:12], c] for p, c in items],
                "silent": silent,
                "before": len(self.sent),
            }
        )
        message_id = self._next_id
        self._next_id += len(items)
        return message_id

    async def send_photo(self, chat_id, png, caption="", *, disable_notification=False):
        mid = self._photo("sendPhoto", [(png, caption)], disable_notification)
        return {"message_id": mid}

    async def send_media_group(self, chat_id, items, *, disable_notification=False):
        mid = self._photo("sendMediaGroup", list(items), disable_notification)
        return [{"message_id": mid + i} for i in range(len(items))]

    # end mockups Task 5

    async def send_message(
        self, chat_id, text, *, buttons=None, reply_to=None, disable_notification=False
    ):
        if self.failures:
            raise self.failures.pop(0)
        message_id = self._next_id
        self._next_id += 1
        self.sent.append(
            {
                "chat_id": chat_id,
                "text": text,
                "buttons": buttons,
                "reply_to": reply_to,
                "message_id": message_id,
                "disable_notification": disable_notification,  # Pair Task 3
            }
        )
        return {"message_id": message_id}

    async def edit_message_text(self, chat_id, message_id, text):
        self.edits.append((chat_id, message_id, text))

    async def answer_callback_query(self, callback_query_id, text=""):
        self.acks.append((callback_query_id, text))

    async def get_updates(self, offset, timeout=30):
        self.offsets.append(offset)
        if self.updates:
            return self.updates.pop(0)
        await asyncio.sleep(0.01)  # an idle long poll must yield to the loop
        return []

    async def close(self):
        self.closed = True


def make_env(tmp_path, config) -> SimpleNamespace:
    make_repo(config.repos[0].path)
    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, config.accounts)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"claude": fake})
    fake.callbacks = manager
    env = SimpleNamespace(
        core=core, manager=manager, fake=fake, api=FakeApi(),
        sleeps=[], clock=[0.0], user_texts=[], user_message_ids=[],
    )  # fmt: skip

    async def sleep(seconds: float) -> None:
        env.sleeps.append(seconds)
        env.clock[0] += seconds

    async def on_user_text(text: str, message_id: str | None = None) -> None:
        env.user_texts.append(text)
        env.user_message_ids.append(message_id)

    def new_channel() -> TelegramChannel:
        return TelegramChannel(
            manager, env.api, chat_id=CHAT, base_url=BASE,
            on_user_text=on_user_text, sleep=sleep, monotonic=lambda: env.clock[0],
        )  # fmt: skip

    env.new_channel = new_channel
    env.channel = new_channel()
    manager.listeners.append(env.channel.listener)
    return env


async def ask_decision(env, question="Colour?", options=("red", "blue")):
    run = await env.manager.start_task(env.core.create_task("Fix readme", "app").id)
    body = {
        "questions": [
            {
                "question": question,
                "options": [{"label": o} for o in options],
                "multiSelect": False,
            }
        ]
    }
    pending = env.fake.ask(run.id, "decision", body)
    await asyncio.sleep(0)  # the question is raised and the listener has run
    return run, env.core.pending_question_for(run.id), pending


# Pair Task 3
def post(env, text, *, channel=None, **kw):
    """`text` through the gate as a reply to the operator (no task, so
    never held): what the send-side tests post."""
    item = attention_store.gate(
        env.core,
        Event("chat.reply", f"reply:{new_id('rp')}", None, env.core.clock()),
    )
    (channel or env.channel).post(text, item=item, **kw)


# end Pair Task 3
