"""The only module that knows about Anthropic.

The rest of the program sees a small interface: `complete(system, user)`
returns a `Reply`, and every failure is a `ModelError`. To use another AI
provider, write a class with the same `complete` method.

The API key is read here, in one place, from the ANTHROPIC_API_KEY
environment variable. It is passed to the client explicitly and is never
printed, logged or stored. Error messages hold only the error class, the
HTTP status code and the request id.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol

API_KEY_ENV = "ANTHROPIC_API_KEY"

# Fixed on purpose: an environment variable (ANTHROPIC_BASE_URL) must not be
# able to redirect requests, and with them the key, to another server.
BASE_URL = "https://api.anthropic.com"

TIMEOUT_SECONDS = 30.0
MAX_RETRIES = 2
# Thinking tokens count against max_tokens. At effort medium an answer for one
# short post has used more than 600 tokens of thinking, and 1000 was probably too
# little. This is only a ceiling: what is billed is what the model uses.
MAX_TOKENS = 4000

# Reply outcomes.
OK = "ok"
TRUNCATED = "truncated"  # the model hit max_tokens
REFUSED = "refused"  # the model declined to answer


class ModelError(Exception):
    """The model could not be used.

    retryable=True: the problem may pass (overload, network, rate limit), so
    the item is tried again in the next run.
    retryable=False: fatal (invalid key, wrong model name, other 4xx), so the
    rest of the run should stop.

    The message never contains the key or the request text.
    """

    def __init__(self, message: str, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class Reply:
    text: str
    outcome: str  # OK, TRUNCATED or REFUSED
    # Tokens billed for this answer; 0 if the provider did not say.
    input_tokens: int = 0
    output_tokens: int = 0  # includes thinking
    thinking_tokens: int = 0  # the part of output_tokens spent on thinking


class TextModel(Protocol):
    """What the rest of the program needs from an AI model."""

    def complete(self, system: str, user: str) -> Reply: ...


def read_api_key(env: Mapping[str, str] | None = None) -> str | None:
    """The key from the environment, or None if missing, empty or only spaces."""
    source = os.environ if env is None else env
    key = source.get(API_KEY_ENV, "").strip()
    return key or None


def _describe_error(exc: BaseException) -> str:
    """Class, status code and request id only. Never the message text."""
    parts = [type(exc).__name__]
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        parts.append(f"status {status}")
    request_id = getattr(exc, "request_id", None)
    if isinstance(request_id, str) and request_id:
        parts.append(f"request id {request_id}")
    return ", ".join(parts)


def _is_retryable(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        # Timeout, conflict, rate limit, and server-side problems (500, 529...).
        return status in (408, 409, 429) or status >= 500
    # No HTTP status: the request did not get an answer (network, timeout).
    name = type(exc).__name__
    return name in ("APIConnectionError", "APITimeoutError") or isinstance(
        exc, (ConnectionError, TimeoutError)
    )


def _make_client(api_key: str, max_retries: int) -> Any:
    try:
        import anthropic
    except ImportError:
        raise ModelError(
            "The 'anthropic' library is not installed. "
            "Install it with: pip install -r requirements.txt",
            retryable=False,
        ) from None
    return anthropic.Anthropic(
        api_key=api_key,
        base_url=BASE_URL,
        timeout=TIMEOUT_SECONDS,
        max_retries=max_retries,
    )


class AnthropicModel:
    def __init__(
        self,
        model_name: str,
        api_key: str,
        *,
        effort: str,
        client_factory: Callable[..., Any] | None = None,
        max_retries: int = MAX_RETRIES,
        schema: dict | None = None,
    ) -> None:
        """With `schema`, the answer is JSON of that shape (structured outputs)."""
        self._schema = schema
        self._effort = effort
        self._model_name = model_name
        self._api_key = api_key
        self._client_factory = client_factory
        self._max_retries = max_retries
        self._client: Any = None

    def _get_client(self) -> Any:
        if self._client is None:
            if self._client_factory is None:
                self._client = _make_client(self._api_key, self._max_retries)
            else:
                # Same arguments as the real client gets, so a test can check them.
                self._client = self._client_factory(
                    api_key=self._api_key,
                    base_url=BASE_URL,
                    timeout=TIMEOUT_SECONDS,
                    max_retries=self._max_retries,
                )
        return self._client

    def complete(self, system: str, user: str) -> Reply:
        client = self._get_client()
        output_config: dict = {"effort": self._effort}
        if self._schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": self._schema}
        try:
            # No temperature, top_p, top_k, prefill or forced tool_choice.
            response = client.messages.create(
                model=self._model_name,
                max_tokens=MAX_TOKENS,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_config=output_config,
            )
        except ModelError:
            raise
        except Exception as exc:  # the library's errors are many; see _is_retryable
            raise ModelError(
                f"Model API error: {_describe_error(exc)}.",
                retryable=_is_retryable(exc),
            ) from None

        stop_reason = getattr(response, "stop_reason", None)
        usage = getattr(response, "usage", None)
        tokens = {
            name: getattr(usage, name, 0) or 0
            for name in ("input_tokens", "output_tokens")
        }
        details = getattr(usage, "output_tokens_details", None)
        tokens["thinking_tokens"] = getattr(details, "thinking_tokens", 0) or 0
        if stop_reason == "refusal":
            return Reply("", REFUSED, **tokens)
        text = "".join(
            block.text
            for block in getattr(response, "content", [])
            if getattr(block, "type", None) == "text"
        ).strip()
        if stop_reason == "max_tokens":
            return Reply(text, TRUNCATED, **tokens)
        return Reply(text, OK, **tokens)
