"""Thin async client for the Telegram Bot API: long polling, plain-text sends."""

import logging
from typing import Any

import httpx

# httpx logs every request URL at INFO, and Bot API URLs contain the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

POLL_TIMEOUT = 30
Buttons = list[list[dict[str, str]]]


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

    async def answer_callback_query(
        self, callback_query_id: str, text: str = ""
    ) -> None:
        await self.call(
            "answerCallbackQuery",
            {"callback_query_id": callback_query_id, "text": text},
        )
