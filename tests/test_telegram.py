"""Tests for news_kit/telegram.py. No network: a fake opener answers."""

from __future__ import annotations

import io
import socket
import traceback
import unittest
from http.client import InvalidURL
from pathlib import Path
from urllib.error import URLError

from news_kit import telegram
from news_kit.telegram import TelegramBot, TelegramError, read_token
from tests import NetworkBlocked
from tests.fake_telegram import CHAT_ID, TOKEN, FakeTelegram


class NoNetworkTests(unittest.TestCase):
    def test_every_test_file_turns_the_block_on(self):
        # Running one file with "discover -s tests" imports nothing else.
        for path in Path(__file__).parent.glob("test_*.py"):
            with self.subTest(path.name):
                text = path.read_text(encoding="utf-8")
                self.assertRegex(text, r"(?m)^(import tests\b|from tests\b)")

    def test_a_real_connection_fails(self):
        with self.assertRaises(NetworkBlocked):
            socket.create_connection(("example.com", 443))
        with self.assertRaises(NetworkBlocked):
            TelegramBot(TOKEN).get_updates()


class RequestTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeTelegram()
        self.bot = TelegramBot(TOKEN, opener=self.server)

    def test_every_request_has_a_timeout(self):
        self.bot.get_updates()
        message_id = self.bot.send_message(CHAT_ID, "text", [("Yes", "a:1")])
        self.bot.answer_callback("cb")
        self.bot.set_buttons(CHAT_ID, message_id, [])
        self.assertEqual(self.server.timeouts, [telegram.TIMEOUT_SECONDS] * 4)
        self.assertLess(telegram.POLL_SECONDS, telegram.TIMEOUT_SECONDS)

    def test_parameters(self):
        self.bot.get_updates()
        self.bot.get_updates(7)
        self.bot.send_message(CHAT_ID, "text", [("Yes", "a:1")])
        first, second = self.server.sent("getUpdates")
        self.assertNotIn("offset", first)
        self.assertEqual(second["offset"], 7)
        self.assertEqual(first["allowed_updates"], ["message", "callback_query"])
        sent = self.server.sent("sendMessage")[0]
        self.assertEqual(sent["parse_mode"], "HTML")
        self.assertEqual(
            sent["reply_markup"],
            {"inline_keyboard": [[{"text": "Yes", "callback_data": "a:1"}]]},
        )

    def test_a_too_large_answer_is_refused(self):
        big = b" " * (telegram.MAX_RESPONSE_BYTES + 5)
        bot = TelegramBot(TOKEN, opener=lambda request, timeout: io.BytesIO(big))
        with self.assertRaises(TelegramError) as ctx:
            bot.get_updates()
        self.assertIn("too large", str(ctx.exception))

    def test_redirects_are_refused(self):
        handler = telegram._NoRedirects()
        self.assertIsNone(
            handler.redirect_request(None, None, 302, "", {}, "https://example.com/")
        )

    def test_missing_and_empty_token(self):
        self.assertIsNone(read_token({}))
        self.assertIsNone(read_token({"TELEGRAM_BOT_TOKEN": "  "}))


class PublishPathTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeTelegram()
        self.bot = TelegramBot(TOKEN, opener=self.server)

    def test_special_characters_are_escaped_once(self):
        self.bot.publish_message("@example_channel", 'a < b > c & "d" &amp;')
        sent = self.server.sent("sendMessage")[0]
        self.assertEqual(sent["text"], 'a &lt; b &gt; c &amp; "d" &amp;amp;')
        self.assertEqual(sent["chat_id"], "@example_channel")
        self.assertEqual(sent["parse_mode"], "HTML")
        self.assertNotIn("reply_markup", sent)

    def test_send_message_does_not_escape(self):
        self.bot.send_message(CHAT_ID, "a &lt; b")
        self.assertEqual(self.server.sent("sendMessage")[0]["text"], "a &lt; b")

    def fail(self, failure):
        self.server.failures["sendMessage"] = failure
        with self.assertRaises(TelegramError) as ctx:
            self.bot.publish_message("@example_channel", "text")
        return ctx.exception

    def test_what_a_400_is_about(self):
        cases = {
            "Bad Request: message is too long": telegram.POST_PROBLEM,
            "Bad Request: can't parse entities: x": telegram.POST_PROBLEM,
            "Bad Request: chat not found": telegram.CHAT_PROBLEM,
            "Bad Request: not enough rights to send text": telegram.CHAT_PROBLEM,
            "Bad Request: need administrator rights": telegram.CHAT_PROBLEM,
            "Bad Request: something new": None,
        }
        for description, problem in cases.items():
            with self.subTest(description):
                exc = self.fail((400, description))
                self.assertEqual((exc.problem, exc.refused), (problem, True))
                self.assertNotIn(description, str(exc))

    def test_retry_after_is_read(self):
        exc = self.fail((429, "Too Many Requests", {"retry_after": 17}))
        self.assertEqual((exc.status, exc.retry_after), (429, 17))

    def test_an_unknown_outcome_is_not_a_refusal(self):
        for failure in (500, 502, 302, TimeoutError(), URLError("x"), OSError()):
            with self.subTest(failure=failure):
                self.assertFalse(self.fail(failure).refused)


class TokenNeverLeaksTests(unittest.TestCase):
    def assert_safe(self, call):
        with self.assertRaises(TelegramError) as ctx:
            call()
        exc = ctx.exception
        shown = "".join(traceback.format_exception(exc)) + str(exc) + repr(exc)
        self.assertNotIn("sentinel-token", shown)
        self.assertIsNone(exc.__context__)
        self.assertIsNone(exc.__cause__)
        return exc

    def test_errors_that_quote_the_address(self):
        url = f"https://api.telegram.org/bot{TOKEN}/getUpdates"
        for failure in (401, 429, 500, URLError(url), InvalidURL(url), OSError(url)):
            with self.subTest(failure=failure):
                server = FakeTelegram()
                server.failures["getUpdates"] = failure
                self.assert_safe(TelegramBot(TOKEN, opener=server).get_updates)

    def test_a_programming_error_is_not_a_telegram_error(self):
        server = FakeTelegram()
        server.failures["getUpdates"] = TypeError(f"oops {TOKEN}")
        with self.assertRaises(RuntimeError) as ctx:
            TelegramBot(TOKEN, opener=server).get_updates()
        self.assertNotIsInstance(ctx.exception, TelegramError)
        shown = "".join(traceback.format_exception(ctx.exception))
        self.assertIn("TypeError", shown)
        self.assertNotIn("sentinel-token", shown)

    def test_the_server_text_is_not_shown(self):
        body = ('{"ok": false, "error_code": 400, "description": "bad %s"}' % TOKEN)
        for answer in (body, "not json " + TOKEN, "[]"):
            with self.subTest(answer=answer):
                bot = TelegramBot(
                    TOKEN, opener=lambda r, t, a=answer: io.BytesIO(a.encode())
                )
                self.assert_safe(bot.get_updates)

    def test_a_malformed_token_is_not_echoed(self):
        exc = self.assert_safe(lambda: TelegramBot(TOKEN + " broken"))
        self.assertIn("TELEGRAM_BOT_TOKEN", str(exc))

    def test_repr_hides_the_token(self):
        self.assertNotIn("sentinel", repr(TelegramBot(TOKEN)))


if __name__ == "__main__":
    unittest.main()
