"""Tests for news_kit/model.py. A fake client stands in for the Anthropic library:
no network, no real key. The key below is a made-up marker, not a real key."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

import tests  # noqa: F401  (blocks the network)
from news_kit import model as model_module
from news_kit.model import (
    BASE_URL,
    MAX_RETRIES,
    MAX_TOKENS,
    OK,
    REFUSED,
    TIMEOUT_SECONDS,
    TRUNCATED,
    AnthropicModel,
    ModelError,
    read_api_key,
)

SENTINEL_KEY = "sentinel-key-for-tests-0123456789"


def response(text="Hello", stop_reason="end_turn", blocks=None):
    if blocks is None:
        blocks = [SimpleNamespace(type="text", text=text)]
    return SimpleNamespace(content=blocks, stop_reason=stop_reason)


class FakeClient:
    """Records how it was built and called. `result` is a response or an exception."""

    def __init__(self, result=None, **init_kwargs):
        self.init_kwargs = init_kwargs
        self.result = result if result is not None else response()
        self.calls = []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


def make_model(result=None):
    holder = {}

    def factory(**kwargs):
        holder["client"] = FakeClient(result, **kwargs)
        return holder["client"]

    model = AnthropicModel(
        "claude-haiku-5-5", SENTINEL_KEY, effort="low", client_factory=factory
    )
    return model, holder


class StatusError(Exception):
    def __init__(self, message, status_code, request_id="req_test_1"):
        super().__init__(message)
        self.status_code = status_code
        self.request_id = request_id


class APIConnectionError(Exception):
    pass


class ApiKeyTests(unittest.TestCase):
    def test_missing_empty_and_spaces_mean_no_key(self):
        self.assertIsNone(read_api_key({}))
        self.assertIsNone(read_api_key({"ANTHROPIC_API_KEY": ""}))
        self.assertIsNone(read_api_key({"ANTHROPIC_API_KEY": "   \n"}))

    def test_key_is_trimmed(self):
        self.assertEqual(read_api_key({"ANTHROPIC_API_KEY": f" {SENTINEL_KEY} "}), SENTINEL_KEY)


class RequestParameterTests(unittest.TestCase):
    def test_client_gets_key_fixed_url_timeout_and_retries(self):
        model, holder = make_model()
        model.complete("system text", "user text")
        init = holder["client"].init_kwargs
        self.assertEqual(init["api_key"], SENTINEL_KEY)
        self.assertEqual(init["base_url"], BASE_URL)
        self.assertEqual(init["base_url"], "https://api.anthropic.com")
        self.assertEqual(init["timeout"], 30.0)
        self.assertEqual(init["max_retries"], 2)
        self.assertEqual((TIMEOUT_SECONDS, MAX_RETRIES), (30.0, 2))

    def test_environment_cannot_redirect_requests(self):
        with mock.patch.dict("os.environ", {"ANTHROPIC_BASE_URL": "https://evil.example"}):
            model, holder = make_model()
            model.complete("s", "u")
        self.assertEqual(holder["client"].init_kwargs["base_url"], BASE_URL)

    def test_request_has_the_planned_shape(self):
        model, holder = make_model()
        model.complete("system text", "user text")
        (call,) = holder["client"].calls
        self.assertEqual(call["model"], "claude-haiku-5-5")
        self.assertEqual(call["max_tokens"], MAX_TOKENS)
        self.assertEqual(MAX_TOKENS, 4000)  # room for thinking, still a ceiling
        self.assertEqual(call["output_config"], {"effort": "low"})
        self.assertEqual(call["system"], "system text")
        self.assertEqual(call["messages"], [{"role": "user", "content": "user text"}])

    def test_effort_can_be_set(self):
        client = FakeClient()
        model = AnthropicModel(
            "m", SENTINEL_KEY, client_factory=lambda **_: client, effort="medium"
        )
        model.complete("s", "u")
        self.assertEqual(client.calls[0]["output_config"], {"effort": "medium"})

    def test_no_sampling_parameters_prefill_or_forced_tool(self):
        model, holder = make_model()
        model.complete("s", "u")
        (call,) = holder["client"].calls
        for name in ("temperature", "top_p", "top_k", "tool_choice", "tools", "thinking"):
            self.assertNotIn(name, call)
        self.assertEqual(call["messages"][-1]["role"], "user")  # no assistant prefill

    def test_client_is_built_once(self):
        built = []

        def factory(**kwargs):
            built.append(kwargs)
            return FakeClient(**kwargs)

        model = AnthropicModel("m", SENTINEL_KEY, effort="low", client_factory=factory)
        model.complete("s", "u")
        model.complete("s", "u")
        self.assertEqual(len(built), 1)


class ReplyTests(unittest.TestCase):
    def test_thinking_tokens_are_read_when_reported(self):
        result = response()
        result.usage = SimpleNamespace(
            input_tokens=10,
            output_tokens=50,
            output_tokens_details=SimpleNamespace(thinking_tokens=30),
        )
        model, _ = make_model(result)
        self.assertEqual(model.complete("s", "u").thinking_tokens, 30)

    def test_ok_reply(self):
        model, _ = make_model(response("  A post.  "))
        reply = model.complete("s", "u")
        self.assertEqual((reply.text, reply.outcome), ("A post.", OK))

    def test_only_text_blocks_are_used(self):
        blocks = [
            SimpleNamespace(type="thinking", thinking="private"),
            SimpleNamespace(type="text", text="One."),
            SimpleNamespace(type="text", text=" Two."),
        ]
        model, _ = make_model(response(blocks=blocks))
        self.assertEqual(model.complete("s", "u").text, "One. Two.")

    def test_max_tokens_is_truncated(self):
        model, _ = make_model(response("Cut off", stop_reason="max_tokens"))
        reply = model.complete("s", "u")
        self.assertEqual(reply.outcome, TRUNCATED)

    def test_refusal(self):
        model, _ = make_model(response("", stop_reason="refusal"))
        reply = model.complete("s", "u")
        self.assertEqual((reply.text, reply.outcome), ("", REFUSED))

    def test_ok_with_no_text_blocks_is_empty_text(self):
        model, _ = make_model(response(blocks=[]))
        reply = model.complete("s", "u")
        self.assertEqual((reply.text, reply.outcome), ("", OK))


class ErrorTests(unittest.TestCase):
    def error_for(self, exc):
        model, _ = make_model(exc)
        with self.assertRaises(ModelError) as ctx:
            model.complete("s", "u")
        return ctx.exception

    def test_temporary_errors_are_retryable(self):
        for status in (408, 409, 429, 500, 502, 529):
            with self.subTest(status=status):
                self.assertTrue(self.error_for(StatusError("x", status)).retryable)
        self.assertTrue(self.error_for(APIConnectionError("down")).retryable)
        self.assertTrue(self.error_for(TimeoutError("slow")).retryable)

    def test_fatal_errors_are_not_retryable(self):
        for status in (400, 401, 403, 404, 422):
            with self.subTest(status=status):
                self.assertFalse(self.error_for(StatusError("x", status)).retryable)

    def test_message_has_class_status_and_request_id_only(self):
        error = self.error_for(
            StatusError(f"bad key {SENTINEL_KEY} and the request text", 401, "req_abc")
        )
        text = str(error)
        self.assertIn("StatusError", text)
        self.assertIn("status 401", text)
        self.assertIn("req_abc", text)
        self.assertNotIn(SENTINEL_KEY, text)
        self.assertNotIn("request text", text)

    def test_missing_library_is_a_clear_fatal_error(self):
        with mock.patch.dict("sys.modules", {"anthropic": None}):
            model = AnthropicModel("m", SENTINEL_KEY, effort="low")
            with self.assertRaises(ModelError) as ctx:
                model.complete("s", "u")
        self.assertFalse(ctx.exception.retryable)
        self.assertIn("pip install", str(ctx.exception))
        self.assertNotIn(SENTINEL_KEY, str(ctx.exception))

    def test_module_exposes_no_key_after_use(self):
        model, _ = make_model()
        model.complete("s", "u")
        self.assertFalse(
            any(SENTINEL_KEY in str(v) for k, v in vars(model_module).items() if k.isupper())
        )




class UsageAndRetryTests(unittest.TestCase):
    def test_token_numbers_are_in_the_reply(self):
        for stop_reason in ("end_turn", "max_tokens", "refusal"):
            with self.subTest(stop_reason=stop_reason):
                result = response(stop_reason=stop_reason)
                result.usage = SimpleNamespace(input_tokens=12, output_tokens=34)
                model, _ = make_model(result)
                reply = model.complete("s", "u")
                self.assertEqual((reply.input_tokens, reply.output_tokens), (12, 34))

    def test_automatic_retries_can_be_turned_off(self):
        built = {}

        def factory(**kwargs):
            built.update(kwargs)
            return FakeClient()

        AnthropicModel(
            "m", SENTINEL_KEY, effort="low", client_factory=factory, max_retries=0
        ).complete("s", "u")
        self.assertEqual(built["max_retries"], 0)


if __name__ == "__main__":
    unittest.main()
