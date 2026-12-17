"""A pretend Telegram server for tests, plugged into TelegramBot as its opener.
The token and the chat id are made-up markers."""

from __future__ import annotations

import io
import json
from urllib.error import HTTPError

import tests  # noqa: F401  (blocks the network)

TOKEN = "123456:sentinel-token-for-tests-abcdef"
CHAT_ID = 987654321
STRANGER_ID = 111222333


class FakeTelegram:
    def __init__(self):
        self.updates = []
        self.calls = []  # (method, params)
        # method -> status code, (status, description[, parameters]), exception,
        # or a list of these used one per call (None = success)
        self.failures = {}
        self.chat_type = "channel"
        self.member = {"status": "administrator", "can_post_messages": True}
        self.timeouts = []
        self._next_message_id = 100
        self._next_update_id = 1000

    def __call__(self, request, timeout):
        method = request.full_url.rsplit("/", 1)[1]
        params = json.loads(request.data)
        self.timeouts.append(timeout)
        self.calls.append((method, params))
        failure = self.failures.get(method)
        if isinstance(failure, list):
            failure = failure.pop(0) if failure else None
        if isinstance(failure, BaseException):
            raise failure
        if failure:
            code, *rest = failure if isinstance(failure, tuple) else (failure,)
            body = None
            if rest:
                answer = {"ok": False, "error_code": code, "description": rest[0]}
                if len(rest) > 1:
                    answer["parameters"] = rest[1]
                body = io.BytesIO(json.dumps(answer).encode())
            # The address (with the token) is part of the error, as in urllib.
            raise HTTPError(
                request.full_url, code, f"refused {request.full_url}", {}, body
            )
        if method == "getUpdates":
            result = [
                u for u in self.updates if u["update_id"] >= params.get("offset", 0)
            ]
        elif method == "sendMessage":
            self._next_message_id += 1
            result = {"message_id": self._next_message_id}
        elif method == "getMe":
            result = {"id": 123456, "is_bot": True}
        elif method == "getChat":
            result = {"id": -1001234567890, "type": self.chat_type}
        elif method == "getChatMember":
            result = self.member
        else:
            result = True
        return io.BytesIO(json.dumps({"ok": True, "result": result}).encode())

    def sent(self, method):
        return [params for name, params in self.calls if name == method]

    def _add(self, body):
        self._next_update_id += 1
        self.updates.append({"update_id": self._next_update_id, **body})

    def press(self, data, message_id, user=CHAT_ID, chat=CHAT_ID):
        self._add(
            {
                "callback_query": {
                    "id": f"cb{self._next_update_id}",
                    "from": {"id": user, "first_name": "Someone"},
                    "message": {"message_id": message_id, "chat": {"id": chat}},
                    "data": data,
                }
            }
        )

    def message(self, text, chat=CHAT_ID, kind="private", user=None):
        self._add(
            {
                "message": {
                    "text": text,
                    "chat": {"id": chat, "type": kind},
                    "from": {"id": chat if user is None else user},
                }
            }
        )
