"""The only module that talks to the Telegram Bot API and knows the bot token.

The token is part of every request address. So an error never holds the
address, the original exception or the text sent by the server: only the method
name, the error class and the HTTP status code. The server's text is only
matched against known phrases, to tell what a refusal is about.

Every request has a timeout and a limit on the size of the answer. Redirects are
refused, so a request cannot be sent on to another server.
"""

from __future__ import annotations

import html
import json
import os
import re
from http.client import HTTPException
from typing import Any, Callable, Mapping
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

TOKEN_ENV = "TELEGRAM_BOT_TOKEN"
CHAT_ID_ENV = "TELEGRAM_APPROVAL_CHAT_ID"
CHANNEL_ID_ENV = "TELEGRAM_CHANNEL_ID"

BASE_URL = "https://api.telegram.org"
TIMEOUT_SECONDS = 30.0
MAX_RESPONSE_BYTES = 10 * 1024 * 1024  # 100 updates with long messages fit
# How long getUpdates waits for news on Telegram's side. Must be well below
# TIMEOUT_SECONDS.
POLL_SECONDS = 5
# Both kinds are asked for every time: Telegram remembers the last list.
ALLOWED_UPDATES = ("message", "callback_query")

_TOKEN_RE = re.compile(r"[0-9]+:[A-Za-z0-9_-]+")

_HINTS = {
    401: "Check TELEGRAM_BOT_TOKEN.",
    403: "The bot may not write to this chat. Send /start to the bot.",
    404: "Check TELEGRAM_BOT_TOKEN.",
    409: "Another program reads this bot's updates, or a webhook is set.",
    429: "Too many requests. Try again later.",
}


# What a refusal with status 400 is about. The Bot API documentation does not
# list error texts: these come from the source of Telegram's Bot API server and
# the libraries under it. A text that matches nothing stays "unknown", so a
# changed wording never marks a good post.
POST_PROBLEM, CHAT_PROBLEM = "post", "chat"
# This many refusals in a row with an unrecognised reason stop the sending: the
# chat is then more likely at fault than the messages.
MAX_UNKNOWN_REFUSALS = 2
_PROBLEM_PHRASES = {
    POST_PROBLEM: (
        "message is too long",
        "text is too long",
        "message text is empty",
        "can't parse entities",
    ),
    CHAT_PROBLEM: (
        "chat not found",
        "not enough rights",
        "need administrator rights",
        "have no rights",
        "chat_write_forbidden",
        "chat_admin_required",
        "group chat was upgraded",
    ),
}


class TelegramError(Exception):
    """A request failed. The message is safe to print: no address, no token."""

    def __init__(
        self,
        message: str,
        status: int | None = None,
        problem: str | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.problem = problem  # POST_PROBLEM, CHAT_PROBLEM or None (unknown)
        self.retry_after = retry_after  # seconds, sent with status 429

    @property
    def refused(self) -> bool:
        """Telegram said no, so nothing was done. Otherwise (timeout, broken
        connection, server error, unreadable answer) the outcome is unknown."""
        return self.status is not None and 400 <= self.status < 500


def _refusal_details(body: bytes) -> tuple[str | None, int | None]:
    """What a refusal is about and how long to wait. No server text is kept."""
    problem = retry_after = None
    try:
        answer = json.loads(body)
        description = str(answer.get("description", "")).lower()
        for kind, phrases in _PROBLEM_PHRASES.items():
            if any(phrase in description for phrase in phrases):
                problem = kind
                break
        seconds = (answer.get("parameters") or {}).get("retry_after")
        if isinstance(seconds, int):
            retry_after = seconds
    except (ValueError, TypeError, AttributeError):
        pass
    return problem, retry_after


def read_token(env: Mapping[str, str] | None = None) -> str | None:
    """The token from the environment, or None if missing or empty."""
    source = os.environ if env is None else env
    return source.get(TOKEN_ENV, "").strip() or None


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError with the 3xx code


def _default_open(request: Request, timeout: float):
    return build_opener(_NoRedirects).open(request, timeout=timeout)


class TelegramBot:
    def __init__(
        self, token: str, opener: Callable[[Request, float], Any] = _default_open
    ) -> None:
        # Checked first: a token with a space or a line break would make the
        # network library quote the whole address in its error.
        if not _TOKEN_RE.fullmatch(token):
            raise TelegramError(
                f"{TOKEN_ENV} does not look like a bot token "
                "(digits, a colon, then letters, digits, '_' or '-')."
            )
        self._token = token
        self._open = opener

    def __repr__(self) -> str:
        return "TelegramBot(token hidden)"

    def _call(self, method: str, params: Mapping[str, Any]) -> Any:
        status: int | None = None
        problem: str | None = None
        bug: str | None = None
        body = b""
        data = json.dumps(params).encode("utf-8")
        try:
            request = Request(
                f"{BASE_URL}/bot{self._token}/{method}",
                data=data,
                headers={"Content-Type": "application/json"},
            )
            with self._open(request, TIMEOUT_SECONDS) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            status, problem = exc.code, "HTTPError"
            try:
                body = exc.read(MAX_RESPONSE_BYTES)
            except (OSError, HTTPException):
                body = b""  # the status alone is enough
        except (OSError, HTTPException) as exc:  # network and protocol problems
            problem = type(exc).__name__
        except Exception as exc:  # a mistake in the program, not a failed request
            bug = type(exc).__name__
        # Raised outside "except", so the original exception, whose message may
        # quote the address, is not attached.
        if bug is not None:
            # Not a TelegramError: nobody may ignore it.
            raise RuntimeError(f"Unexpected {bug} in Telegram {method}.")
        if problem is None and len(body) > MAX_RESPONSE_BYTES:
            problem = "the answer is too large"
        if problem is None:
            try:
                answer = json.loads(body)
                if answer["ok"] is True:
                    return answer["result"]
                code = answer.get("error_code")
                status = code if isinstance(code, int) else None
                problem = "the request was refused"
            except (ValueError, KeyError, TypeError, AttributeError):
                problem = "the answer cannot be read"
        text = f"Telegram {method} failed: {problem}"
        if status is not None:
            text += f", status {status}"
        hint = _HINTS.get(status)
        about, retry_after = _refusal_details(body) if status else (None, None)
        raise TelegramError(
            f"{text}." + (f" {hint}" if hint else ""), status, about, retry_after
        )

    def get_updates(self, offset: int = 0) -> list[dict]:
        """At most 100 unconfirmed updates. An offset confirms the older ones."""
        params: dict[str, Any] = {
            "timeout": POLL_SECONDS,
            "allowed_updates": list(ALLOWED_UPDATES),
        }
        if offset:
            params["offset"] = offset
        result = self._call("getUpdates", params)
        if not isinstance(result, list):
            raise TelegramError("Telegram getUpdates failed: the answer cannot be read.")
        return result

    def send_message(
        self, chat_id: int, text: str, buttons: list[tuple[str, str]] | None = None
    ) -> int:
        """Send HTML text (the caller escapes it). Returns the message id.

        `buttons` is one row of (label, callback data).
        """
        params: dict[str, Any] = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
        if buttons:
            params["reply_markup"] = _keyboard(buttons)
        result = self._call("sendMessage", params)
        message_id = result.get("message_id") if isinstance(result, dict) else None
        if not isinstance(message_id, int):
            raise TelegramError("Telegram sendMessage failed: the answer cannot be read.")
        return message_id

    def publish_message(self, chat_id: int | str, text: str) -> int:
        """Send plain text to the channel (an id or @name). It is escaped here."""
        return self.send_message(chat_id, html.escape(text, quote=False))

    def get_me(self) -> dict:
        return self._get("getMe", {})

    def get_chat(self, chat_id: int | str) -> dict:
        return self._get("getChat", {"chat_id": chat_id})

    def get_chat_member(self, chat_id: int | str, user_id: int) -> dict:
        return self._get("getChatMember", {"chat_id": chat_id, "user_id": user_id})

    def _get(self, method: str, params: Mapping[str, Any]) -> dict:
        result = self._call(method, params)
        if not isinstance(result, dict):
            raise TelegramError(f"Telegram {method} failed: the answer cannot be read.")
        return result

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        """Stop the loading indicator on a button; `text` is shown briefly."""
        params = {"callback_query_id": callback_id}
        if text:
            params["text"] = text
        self._call("answerCallbackQuery", params)

    def set_buttons(
        self, chat_id: int, message_id: int, buttons: list[tuple[str, str]]
    ) -> None:
        """Replace the buttons under a message; an empty list removes them."""
        self._call(
            "editMessageReplyMarkup",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "reply_markup": _keyboard(buttons),
            },
        )


def _keyboard(buttons: list[tuple[str, str]]) -> dict:
    row = [{"text": label, "callback_data": data} for label, data in buttons]
    return {"inline_keyboard": [row] if row else []}
