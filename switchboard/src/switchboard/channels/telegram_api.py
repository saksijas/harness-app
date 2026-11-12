"""Thin async client for the Telegram Bot API: long polling, plain-text sends."""

import json  # mockups Task 5
import logging
from typing import Any

import httpx

# httpx logs every request URL at INFO, and Bot API URLs contain the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

POLL_TIMEOUT = 30
Buttons = list[list[dict[str, str]]]
MAX_CAPTION = 1024  # mockups Task 5


class TelegramError(Exception):
    def __init__(
        self,
        method: str,
        status: int,
        description: str,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(f"{method}: {status} {description}")
        self.method = method
        self.status = status
        self.description = description
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        return self.status == 429 or self.status >= 500


class TelegramApi:
    def __init__(
        self,
        token: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url: str = "https://api.telegram.org",
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=f"{base_url}/bot{token}/",
            transport=transport,
            # The read timeout must outlast the long poll, or every idle poll
            # ends in ReadTimeout.
            timeout=httpx.Timeout(10.0, read=POLL_TIMEOUT + 15),
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def call(self, method: str, payload: dict[str, Any]) -> Any:
        response = await self._client.post(method, json=payload)
        return self._result(method, response)

    # mockups Task 5: photos are uploaded as multipart form data.
    async def call_multipart(
        self,
        method: str,
        data: dict[str, str],
        files: dict[str, tuple[str, bytes, str]],
    ) -> Any:
        response = await self._client.post(method, data=data, files=files)
        return self._result(method, response)

    # end mockups Task 5

    def _result(self, method: str, response: httpx.Response) -> Any:
        try:
            data = response.json()
        except ValueError:
            raise TelegramError(
                method, response.status_code, "non-JSON response"
            ) from None
        if not isinstance(data, dict) or not data.get("ok"):
            data = data if isinstance(data, dict) else {}
            params = data.get("parameters") or {}
            raise TelegramError(
                method,
                int(data.get("error_code") or response.status_code),
                str(data.get("description", "")),
                params.get("retry_after"),
            )
        return data["result"]

    async def get_updates(
        self, offset: int | None, timeout: int = POLL_TIMEOUT
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is not None:
            payload["offset"] = offset
        return await self.call("getUpdates", payload)

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        buttons: Buttons | None = None,
        reply_to: int | None = None,
        disable_notification: bool = False,  # Pair Task 3: a silent push
    ) -> dict[str, Any]:
        # Plain text on purpose: agent output breaks any parse_mode.
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "link_preview_options": {"is_disabled": True},
        }
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        if reply_to is not None:
            payload["reply_parameters"] = {
                "message_id": reply_to,
                "allow_sending_without_reply": True,
            }
        # Pair Task 3
        if disable_notification:
            payload["disable_notification"] = True
        # end Pair Task 3
        return await self.call("sendMessage", payload)

    # mockups Task 5: design mockups as photos (PNG bytes), before the
    # question they belong to. Captions are plain text, cut to Telegram's 1024.
    async def send_photo(
        self,
        chat_id: int,
        png: bytes,
        caption: str = "",
        *,
        disable_notification: bool = False,
    ) -> dict[str, Any]:
        data = {"chat_id": str(chat_id), "caption": caption[:MAX_CAPTION]}
        if disable_notification:
            data["disable_notification"] = "true"
        return await self.call_multipart(
            "sendPhoto", data, {"photo": ("mockup.png", png, "image/png")}
        )

    async def send_media_group(
        self,
        chat_id: int,
        items: list[tuple[bytes, str]],
        *,
        disable_notification: bool = False,
    ) -> list[dict[str, Any]]:
        """An album of 2 to 10 photos, each (png, caption)."""
        media = [
            {"type": "photo", "media": f"attach://p{i}", "caption": c[:MAX_CAPTION]}
            for i, (_, c) in enumerate(items)
        ]
        data = {"chat_id": str(chat_id), "media": json.dumps(media)}
        if disable_notification:
            data["disable_notification"] = "true"
        files = {
            f"p{i}": (f"mockup-{i}.png", png, "image/png")
            for i, (png, _) in enumerate(items)
        }
        return await self.call_multipart("sendMediaGroup", data, files)

    # end mockups Task 5

    async def edit_message_text(self, chat_id: int, message_id: int, text: str) -> None:
        # Omitting reply_markup removes the inline keyboard.
        await self.call(
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "link_preview_options": {"is_disabled": True},
            },
        )

    # 086 T5: swap a message's inline keyboard (an approval card's More /
    # Back); the text stays as it is.
    async def edit_message_reply_markup(
        self, chat_id: int, message_id: int, buttons: Buttons
    ) -> None:
        await self.call(
            "editMessageReplyMarkup",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "reply_markup": {"inline_keyboard": buttons},
            },
        )

    # end 086 T5

    async def answer_callback_query(
        self, callback_query_id: str, text: str = ""
    ) -> None:
        await self.call(
            "answerCallbackQuery",
            {"callback_query_id": callback_query_id, "text": text},
        )
