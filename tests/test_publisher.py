"""Tests for news_kit/publisher.py and the --publish commands. No network."""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from urllib.error import URLError

from news_kit import __main__ as cli
from news_kit.config import ConfigError, parse_config
from news_kit.publisher import (
    PAUSE_SECONDS,
    is_channel_id,
    mark_published,
    retry_publish,
    run_publish,
)
from news_kit.state import State, StateError, format_time, load_state, save_state
from news_kit.telegram import TelegramBot
from tests.fake_telegram import CHAT_ID, TOKEN, FakeTelegram

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
CHANNEL = "-1009876543210"
FIXTURE_CONFIG = Path(__file__).resolve().parent / "fixtures" / "valid.yaml"
TOO_LONG = (400, "Bad Request: message is too long")
ODD = (400, "Bad Request: something new")


def entry(entry_id="aaaa", hours_ago=1, **fields):
    data = {
        "id": entry_id,
        "link": f"https://example.com/{entry_id}",
        "status": "approved",
        "added_at": format_time(NOW - timedelta(days=1)),
        "updated_at": format_time(NOW - timedelta(hours=hours_ago)),
        "draft": f"Post {entry_id}",
    }
    data.update(fields)
    return data


class PublishCase(unittest.TestCase):
    def setUp(self):
        self.server = FakeTelegram()
        self.bot = TelegramBot(TOKEN, opener=self.server)
        self.state = State(queue=[entry()])
        self.saved = []  # statuses at every save
        self.warnings = []
        self.pauses = []

    def save(self):
        self.saved.append([e["status"] for e in self.state.queue])

    def publish(self, limit=5, save=None):
        return run_publish(
            self.state,
            "en",
            self.bot,
            CHANNEL,
            CHAT_ID,
            limit,
            NOW,
            save or self.save,
            self.warnings.append,
            self.pauses.append,
        )

    def posts(self):
        return [
            p["text"]
            for p in self.server.sent("sendMessage")
            if p["chat_id"] == CHANNEL
        ]

    def statuses(self):
        return [e["status"] for e in self.state.queue]


class PublishTests(PublishCase):
    def test_a_post_appears_once(self):
        self.assertEqual(self.publish().published, 1)
        self.assertEqual(self.publish().published, 0)
        self.assertEqual(self.posts(), ["Post aaaa"])
        self.assertEqual(self.state.queue[0]["published_at"], format_time(NOW))
        self.assertEqual(self.saved, [["publishing"], ["published"]])

    def test_only_approved_posts_are_sent(self):
        self.state.queue = [
            entry("pend", status="pending"),
            entry("reje", status="rejected"),
            entry("done", status="published"),
            entry("bad0", publish_refused=True),
        ]
        self.assertEqual(self.publish().published, 0)
        self.assertEqual(self.server.calls, [])

    def test_special_characters_are_escaped(self):
        self.state.queue = [entry(draft="a < b > c & d")]
        self.publish()
        self.assertEqual(self.posts(), ["a &lt; b &gt; c &amp; d"])

    def test_limit_order_and_pause(self):
        self.state.queue = [entry("new0", 1), entry("old0", 3), entry("mid0", 2)]
        result = self.publish(limit=2)
        self.assertEqual(self.posts(), ["Post old0", "Post mid0"])
        self.assertEqual((result.published, result.waiting), (2, 1))
        self.assertEqual(self.pauses, [PAUSE_SECONDS])

    def test_nothing_is_sent_if_the_state_cannot_be_saved(self):
        def broken():
            raise StateError("disk")

        with self.assertRaises(StateError):
            self.publish(save=broken)
        self.assertEqual(self.posts(), [])

    def test_a_failed_save_after_sending_does_not_repeat_the_post(self):
        disk = []

        def save():
            if disk:
                raise StateError("disk")
            disk.extend(dict(e) for e in self.state.queue)

        with self.assertRaises(StateError):
            self.publish(save=save)
        self.assertIn("WAS published", self.warnings[0])
        self.state = State(queue=disk)  # what the next run reads
        self.publish()
        self.assertEqual(self.posts(), ["Post aaaa"])


class UnknownOutcomeTests(PublishCase):
    def test_no_automatic_retry(self):
        for failure in (TimeoutError(), URLError("x"), 500):
            with self.subTest(failure=failure):
                self.setUp()
                self.state.queue.append(entry("bbbb"))
                self.server.failures["sendMessage"] = [failure]
                result = self.publish()
                self.assertEqual((result.unknown, result.published), (1, 0))
                self.assertIsNotNone(result.error)
                self.assertEqual(self.statuses(), ["publishing", "approved"])
                self.assertIn("--retry-publish aaaa", self.warnings[0])
                self.publish()
                self.assertEqual(self.posts(), ["Post aaaa", "Post bbbb"])
                self.assertEqual(self.statuses(), ["publishing", "published"])

    def test_the_approval_chat_is_told_once(self):
        self.state.queue = [entry(status="publishing")]  # as after a crash
        self.publish()
        self.publish()
        notices = self.server.sent("sendMessage")
        self.assertEqual([n["chat_id"] for n in notices], [CHAT_ID])
        self.assertIn("--retry-publish aaaa", notices[0]["text"])
        self.assertEqual(len(self.warnings), 2)

    def test_retry_puts_it_back(self):
        self.state.queue = [entry(status="publishing", unknown_notified=True)]
        self.assertIsNotNone(retry_publish(self.state, "aaaa", NOW))
        self.publish()
        self.assertEqual(self.posts(), ["Post aaaa"])
        self.assertIsNone(retry_publish(self.state, "aaaa", NOW))
        self.assertIsNone(retry_publish(self.state, "none", NOW))


    def test_mark_published(self):
        self.state.queue = [entry(status="publishing", unknown_notified=True)]
        self.assertIsNotNone(mark_published(self.state, "aaaa", NOW))
        stored = self.state.queue[0]
        self.assertEqual(stored["status"], "published")
        self.assertEqual(stored["published_at"], format_time(NOW))
        self.assertEqual(stored["updated_at"], format_time(NOW))
        self.assertNotIn("unknown_notified", stored)
        self.publish()
        self.assertEqual((self.server.calls, self.warnings), ([], []))

    def test_mark_published_only_for_an_unknown_outcome(self):
        for status in ("pending", "approved", "rejected", "published"):
            self.state.queue = [entry(status=status)]
            before = dict(self.state.queue[0])
            self.assertIsNone(mark_published(self.state, "aaaa", NOW), status)
            self.assertEqual(self.state.queue[0], before)
        self.assertIsNone(mark_published(self.state, "none", NOW))


class RefusalTests(PublishCase):
    def setUp(self):
        super().setUp()
        self.state.queue = [entry("aaaa", 3), entry("bbbb", 2), entry("cccc", 1)]

    def test_a_bad_post_is_marked_and_the_others_go(self):
        self.server.failures["sendMessage"] = [TOO_LONG]
        result = self.publish()
        self.assertEqual((result.refused, result.published, result.error), (1, 2, None))
        self.assertTrue(self.state.queue[0]["publish_refused"])
        self.publish()
        self.assertEqual(len(self.posts()), 3)

    def test_chat_rights_and_rate_limit_stop_at_once(self):
        for failure in (
            (400, "Bad Request: chat not found"),
            (400, "Bad Request: need administrator rights in the channel chat"),
            (403, "Forbidden: bot is not a member of the channel chat"),
            (429, "Too Many Requests", {"retry_after": 31}),
        ):
            with self.subTest(failure=failure):
                self.setUp()
                self.server.failures["sendMessage"] = failure
                result = self.publish()
                self.assertEqual(len(self.posts()), 1)
                self.assertEqual(self.statuses(), ["approved"] * 3)
                self.assertFalse(any("publish_refused" in e for e in self.state.queue))
                self.assertEqual(
                    self.state.queue[0]["updated_at"], entry("x", 3)["updated_at"]
                )
                self.assertNotIn(CHANNEL, result.error)
                if failure[0] == 429:
                    self.assertIn("31 seconds", result.error)

    def test_two_unknown_refusals_in_a_row_stop(self):
        self.server.failures["sendMessage"] = ODD
        result = self.publish()
        self.assertEqual(len(self.posts()), 2)
        self.assertIn("TELEGRAM_CHANNEL_ID", result.error)
        self.assertEqual(self.statuses(), ["approved"] * 3)

    def test_a_single_unknown_refusal_does_not_stop(self):
        self.server.failures["sendMessage"] = [ODD, None, ODD]
        result = self.publish()
        self.assertEqual((result.published, result.error), (1, None))


class ChannelCheckTests(PublishCase):
    def test_nothing_is_touched_if_the_channel_is_wrong(self):
        changes = (
            lambda s: setattr(s, "chat_type", "supergroup"),
            lambda s: setattr(s, "member", {"status": "member"}),
            lambda s: setattr(s, "member", {"status": "administrator"}),
            lambda s: s.failures.update(getChat=(400, "Bad Request: chat not found")),
        )
        for change in changes:
            self.setUp()
            change(self.server)
            result = self.publish()
            self.assertIsNotNone(result.error)
            self.assertEqual((self.posts(), self.saved), ([], []))

    def test_channel_ids(self):
        for good in ("@example_channel", "-1001234567890"):
            self.assertTrue(is_channel_id(good), good)
        for bad in ("", "123456", "-123456", "@ab", "@a b", "example", "-100", "@x/y"):
            self.assertFalse(is_channel_id(bad), bad)


class CommandTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "state.json"
        save_state(self.path, State(queue=[entry(), entry("bbbb", status="publishing")]))
        self.config = Path(folder.name) / "config.yaml"
        text = FIXTURE_CONFIG.read_text(encoding="utf-8")
        self.config.write_text(
            text.replace("type: threads", "type: telegram"), encoding="utf-8"
        )
        self.server = FakeTelegram()

    def run_cli(self, *args, env=None):
        output = io.StringIO()
        bot = lambda token: TelegramBot(token, opener=self.server)
        with mock.patch.dict("os.environ", env or {}, clear=True), mock.patch.object(
            cli, "TelegramBot", bot
        ), mock.patch.object(cli.time, "sleep"), contextlib.redirect_stdout(
            output
        ), contextlib.redirect_stderr(output):
            code = cli.main(
                ["--config", str(self.config), "--state", str(self.path), *args]
            )
        return code, output.getvalue()

    ENV = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHANNEL_ID": CHANNEL}

    def test_dry_run_needs_nothing_and_changes_nothing(self):
        before = self.path.read_bytes()
        code, output = self.run_cli("--publish", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("Post aaaa", output)
        self.assertNotIn("Post bbbb", output)
        self.assertIn("--retry-publish bbbb", output)
        self.assertEqual(self.server.calls, [])
        self.assertEqual(self.path.read_bytes(), before)

    def test_publish_and_retry_show_no_secrets(self):
        code, first = self.run_cli("--publish", env=self.ENV)
        self.assertEqual(code, 0)
        code, second = self.run_cli("--retry-publish", "bbbb")
        self.assertEqual(code, 0)
        self.assertEqual(load_state(self.path).queue[1]["status"], "approved")
        for secret in ("sentinel", CHANNEL):
            self.assertNotIn(secret, first + second + self.path.read_text("utf-8"))

    def test_missing_or_wrong_settings(self):
        for env in ({}, {**self.ENV, "TELEGRAM_CHANNEL_ID": "987654321"}):
            code, output = self.run_cli("--publish", env=env)
            self.assertEqual(code, 1)
            self.assertNotIn("987654321", output)
        self.assertEqual(self.server.calls, [])

    def test_retry_of_an_unknown_id(self):
        self.assertEqual(self.run_cli("--retry-publish", "zzzz")[0], 1)

    def test_mark_published_command(self):
        code, output = self.run_cli("--mark-published", "bbbb")
        self.assertEqual(code, 0, output)
        stored = load_state(self.path).queue[1]
        self.assertEqual(stored["status"], "published")
        self.assertIn("published_at", stored)
        before = self.path.read_bytes()
        for entry_id in ("aaaa", "bbbb", "zzzz"):
            self.assertEqual(self.run_cli("--mark-published", entry_id)[0], 1)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.server.calls, [])

    def test_the_limit_setting(self):
        base = {
            "sources": [
                {
                    "name": "A",
                    "url": "https://example.com/f",
                    "terms_url": "https://example.com/t",
                }
            ],
            "publisher": {"type": "telegram"},
            "max_per_run": 1,
            "style": "s",
            "model": "m",
        }
        self.assertEqual(parse_config(base).publish_max_per_run, 5)
        with self.assertRaises(ConfigError):
            parse_config({**base, "publish_max_per_run": 0})


if __name__ == "__main__":
    unittest.main()
