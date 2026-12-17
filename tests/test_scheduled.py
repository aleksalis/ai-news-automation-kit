"""What the scheduled run needs: age limit, first run, warnings, post limit.

No network, no keys: saved data, fake Telegram, temporary folders.
"""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest import mock

import tests  # noqa: F401  (blocks the network)
from news_kit import __main__ as cli
from news_kit import collector
from news_kit.config import (
    ConfigError,
    load_config,
    parse_config,
    scheduled_run_problems,
)
from news_kit.state import State, format_time, load_state, save_state
from news_kit.telegram import TelegramBot
from tests.fake_telegram import CHAT_ID, TOKEN, FakeTelegram

UTC = timezone.utc

CONFIG = """\
sources:
  - name: Sample
    url: https://feeds.test/one.xml
    terms_url: https://feeds.test/terms
    rewrite_allowed: false
max_per_run: 10
style: "Short."
model: claude-haiku-5-5
publisher:
  type: telegram
"""


def feed(*ages_in_days):
    """A feed with one item per age; None means an item without a date."""
    items = []
    for number, age in enumerate(ages_in_days):
        date = ""
        if age is not None:
            moment = datetime.now(UTC) - timedelta(days=age)
            date = f"<pubDate>{format_datetime(moment)}</pubDate>"
        items.append(
            f"<item><title>Item {number}</title>"
            f"<link>https://feeds.test/{number}</link>{date}</item>"
        )
    return f'<rss version="2.0"><channel>{"".join(items)}</channel></rss>'.encode()


def raw_config(**extra):
    data = {
        "sources": [
            {"name": "S", "url": "https://feeds.test/a", "terms_url": "https://feeds.test/t"}
        ],
        "publisher": {"type": "telegram"},
        "max_per_run": 1,
        "style": "Short.",
        "model": "claude-haiku-5-5",
    }
    data.update(extra)
    return data


def entry(entry_id, status, days_old, **fields):
    moment = format_time(datetime.now(UTC) - timedelta(days=days_old))
    return {
        "id": entry_id,
        "title": f"Title {entry_id}",
        "link": f"https://feeds.test/{entry_id}",
        "source": "Sample",
        "status": status,
        "added_at": moment,
        **fields,
    }


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.path = self.dir / "state.json"
        self.config = self.dir / "config.yaml"
        self.config.write_text(CONFIG, encoding="utf-8")
        self.server = FakeTelegram()
        self.data = feed(0, 10, None)

    def run_cli(self, *args, env=None):
        real = collector.collect_all
        out, err = io.StringIO(), io.StringIO()
        bot = lambda token: TelegramBot(token, opener=self.server)
        fake = lambda config, **kwargs: real(config, fetch=lambda url: self.data, **kwargs)
        with mock.patch.dict("os.environ", env or {}, clear=True), \
                mock.patch.object(cli, "collect_all", side_effect=fake), \
                mock.patch.object(cli, "TelegramBot", bot), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(
                ["--config", str(self.config), "--state", str(self.path), *args]
            )
        return code, out.getvalue() + err.getvalue()

    def titles(self):
        return [e["title"] for e in load_state(self.path).queue]


class AgeAndFirstRunTests(Case):
    def test_old_items_are_remembered_but_not_queued(self):
        code, out = self.run_cli("--collect")
        self.assertEqual(code, 0)
        self.assertEqual(self.titles(), ["Item 0", "Item 2"])  # no date: kept
        self.assertIn("Too old: 1 items", out)
        self.assertEqual(len(load_state(self.path).seen), 3)

    def test_zero_turns_the_age_limit_off(self):
        self.config.write_text(CONFIG + "max_age_days: 0\n", encoding="utf-8")
        self.run_cli("--collect")
        self.assertEqual(len(self.titles()), 3)

    def test_first_run_only_remembers(self):
        code, out = self.run_cli("--collect", "--first-run-remember")
        self.assertEqual(code, 0)
        self.assertIn("Collected: 0 items", out)
        self.assertIn("First run: 3 items", out)
        self.assertEqual(self.titles(), [])
        self.assertEqual(len(load_state(self.path).seen), 3)

        self.data = feed(0, 10, None, 0)  # one item is new
        _, out = self.run_cli("--collect", "--first-run-remember")
        self.assertEqual(self.titles(), ["Item 3"])
        self.assertNotIn("First run", out)

    def test_after_a_damaged_state_it_only_remembers_again(self):
        self.path.write_text("garbage", encoding="utf-8")
        self.run_cli("--collect", "--first-run-remember")
        self.assertEqual(self.titles(), [])


class ExpiryTests(Case):
    def setUp(self):
        super().setUp()
        self.data = feed()
        save_state(
            self.path,
            State(
                queue=[
                    entry("old", "pending", 8),
                    entry("lost", "approved", 15, draft="Text"),
                    entry("no", "rejected", 15),
                ]
            ),
        )

    def test_expired_entries_are_reported(self):
        code, out = self.run_cli("--collect")
        self.assertEqual(code, 0)
        self.assertIn("Expired without a decision: 1", out)
        self.assertIn("never published", out)
        self.assertIn("https://feeds.test/lost", out)
        state = load_state(self.path)
        self.assertEqual(state.queue, [])
        self.assertEqual(
            state.lost_approved,
            [{"title": "Title lost", "link": "https://feeds.test/lost"}],
        )

    def test_the_approval_chat_is_told_once(self):
        self.run_cli("--collect")
        env = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_APPROVAL_CHAT_ID": str(CHAT_ID)}
        self.run_cli("--approve", env=env)
        self.run_cli("--approve", env=env)
        sent = self.server.sent("sendMessage")
        self.assertEqual(len(sent), 1)
        self.assertIn("https://feeds.test/lost", sent[0]["text"])
        self.assertEqual(load_state(self.path).lost_approved, [])

    def test_a_dry_run_keeps_everything(self):
        before = self.path.read_bytes()
        self.run_cli("--collect", "--dry-run")
        self.assertEqual(self.path.read_bytes(), before)


class DraftAndPublishTests(Case):
    def test_every_draft_is_saved_at_once(self):
        save_state(self.path, State(queue=[entry("a", "pending", 0), entry("b", "pending", 0)]))
        real = cli.save_state
        drafts = []

        def counting(path, state):
            drafts.append(sum(1 for e in state.queue if e.get("draft")))
            real(path, state)

        with mock.patch.object(cli, "save_state", counting):
            code, _ = self.run_cli("--draft")
        self.assertEqual(code, 0)
        self.assertEqual(drafts[:2], [1, 2])

    def test_max_posts_lowers_the_limit_of_the_config(self):
        save_state(
            self.path,
            State(queue=[entry(str(n), "approved", 0, draft="Text") for n in range(5)]),
        )
        code, out = self.run_cli("--publish", "--dry-run", "--max-posts", "3")
        self.assertEqual(code, 0)
        self.assertIn("3 posts would be published", out)

    def test_max_posts_never_raises_the_limit(self):
        self.config.write_text(CONFIG + "publish_max_per_run: 1\n", encoding="utf-8")
        save_state(
            self.path,
            State(queue=[entry(str(n), "approved", 0, draft="Text") for n in range(3)]),
        )
        _, out = self.run_cli("--publish", "--dry-run", "--max-posts", "3")
        self.assertIn("1 posts would be published", out)


class DisabledSourceQueueTests(Case):
    def test_a_queued_entry_is_still_approved_and_published(self):
        self.config.write_text(
            CONFIG.replace(
                "rewrite_allowed: false",
                "rewrite_allowed: false\n    enabled: false",
            ),
            encoding="utf-8",
        )
        save_state(self.path, State(queue=[entry("aaaa", "pending", 0, source="Sample")]))
        env = {
            "TELEGRAM_BOT_TOKEN": TOKEN,
            "TELEGRAM_APPROVAL_CHAT_ID": str(CHAT_ID),
            "TELEGRAM_CHANNEL_ID": "@test_channel",
        }

        def step(command):
            code, out = self.run_cli(command, env=env)
            self.assertEqual(code, 0, out)

        step("--collect")
        self.assertEqual(self.titles(), ["Title aaaa"])
        step("--draft")
        step("--approve")
        self.server.press("a:aaaa", load_state(self.path).queue[0]["message_id"])
        step("--approve")
        self.assertEqual(load_state(self.path).queue[0]["status"], "approved")
        with mock.patch.object(cli.time, "sleep"):
            step("--publish")
        self.assertEqual(load_state(self.path).queue[0]["status"], "published")
        posts = [
            p for p in self.server.sent("sendMessage") if p["chat_id"] == "@test_channel"
        ]
        self.assertEqual(len(posts), 1)
        self.assertIn("https://feeds.test/aaaa", posts[0]["text"])


class SettingsCheckTests(Case):
    def test_a_real_file_passes(self):
        code, out = self.run_cli("--check-config")
        self.assertEqual(code, 0, out)
        self.assertIn("fit for the scheduled run", out)

    def test_example_placeholders_are_refused(self):
        self.config.write_text(
            CONFIG.replace("feeds.test/one.xml", "example.com/feed.xml"), encoding="utf-8"
        )
        code, out = self.run_cli("--check-config")
        self.assertEqual(code, 1)
        self.assertIn("example placeholder", out)

    def test_other_publishers_and_automatic_approval_are_refused(self):
        config = parse_config(raw_config(publisher={"type": "threads"}, approval="auto"))
        self.assertEqual(len(scheduled_run_problems(config)), 2)

    def test_a_file_that_is_not_utf8_gives_a_message(self):
        self.config.write_bytes("style: тест".encode("cp1251"))
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.config)
        self.assertIn("not UTF-8", str(ctx.exception))

    def test_max_age_days_is_checked(self):
        self.assertEqual(parse_config(raw_config()).max_age_days, 3)
        for bad in (-1, 1.5, "3", True, 1000):
            with self.subTest(bad):
                with self.assertRaises(ConfigError):
                    parse_config(raw_config(max_age_days=bad))


if __name__ == "__main__":
    unittest.main()
