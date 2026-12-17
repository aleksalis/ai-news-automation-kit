"""Tests for news_kit/approval.py and the --approve command. No network."""

from __future__ import annotations

import contextlib
import io
import logging
import tempfile
import traceback
import unittest
from datetime import datetime, timedelta, timezone
from http.client import InvalidURL
from pathlib import Path
from unittest import mock

from news_kit import __main__ as cli
from news_kit.approval import MESSAGE_MAX_CHARS, build_card, run_approval
from news_kit.config import ConfigError, parse_config
from news_kit.drafter import ELLIPSIS, text_length
from news_kit.messages import TEXTS
from news_kit.state import State, StateError, format_time, load_state, save_state
from news_kit.telegram import TelegramBot, TelegramError
from tests.fake_telegram import CHAT_ID, STRANGER_ID, TOKEN, FakeTelegram

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
FIXTURE_CONFIG = Path(__file__).resolve().parent / "fixtures" / "valid.yaml"
LINK = "https://example.com/news/1?a=1&b=2"


def entry(entry_id="aaaa", **fields):
    data = {
        "id": entry_id,
        "title": "Example headline",
        "link": LINK,
        "source": "Sample One",
        "summary": "Growth was <5% & flat.",
        "status": "pending",
        "added_at": format_time(NOW - HOUR),
        "draft": f"Short <draft>\n\nSource: Sample One\n{LINK}",
        "draft_mode": "headline",
    }
    data.update(fields)
    return data


class ApprovalCase(unittest.TestCase):
    def setUp(self):
        self.server = FakeTelegram()
        self.bot = TelegramBot(TOKEN, opener=self.server)
        self.state = State(queue=[entry()])
        self.saved = []
        self.warnings = []

    def run_pass(self, now=NOW, save=None):
        return run_approval(
            self.state,
            "en",
            self.bot,
            CHAT_ID,
            now,
            save or (lambda: self.saved.append(self.state.to_dict())),
            self.warnings.append,
        )

    def send_card(self):
        """First pass: the card goes out. Returns its message id."""
        self.run_pass()
        self.server.calls.clear()
        return self.state.queue[0]["message_id"]

    def answers(self):
        return [p.get("text", "") for p in self.server.sent("answerCallbackQuery")]


class SendTests(ApprovalCase):
    def test_a_card_is_sent_once(self):
        result = self.run_pass()
        self.assertEqual(result.sent, 1)
        sent = self.server.sent("sendMessage")[0]
        self.assertEqual(sent["chat_id"], CHAT_ID)
        self.assertIn("Short &lt;draft&gt;", sent["text"])
        self.assertIn("a=1&amp;b=2", sent["text"])
        self.assertIn("Growth was &lt;5% &amp; flat.", sent["text"])
        buttons = sent["reply_markup"]["inline_keyboard"][0]
        self.assertEqual(
            [(b["text"], b["callback_data"]) for b in buttons],
            [("Approve", "a:aaaa"), ("Reject", "r:aaaa")],
        )
        self.assertEqual(self.run_pass().sent, 0)
        self.assertEqual(len(self.server.sent("sendMessage")), 1)

    def test_special_characters_are_escaped(self):
        self.state.queue = [
            entry(draft="Draft: a < b > c & d", summary="Feed: e < f > g & h")
        ]
        self.run_pass()
        text = self.server.sent("sendMessage")[0]["text"]
        self.assertIn("Draft: a &lt; b &gt; c &amp; d", text)
        self.assertIn("Feed: e &lt; f &gt; g &amp; h", text)
        self.assertNotIn("<", text)
        self.assertNotIn(">", text)

    def test_entries_without_a_draft_or_decided_are_not_sent(self):
        no_draft = entry("bbbb")
        del no_draft["draft"]
        self.state.queue = [no_draft, entry("cccc", status="rejected")]
        self.assertEqual(self.run_pass().sent, 0)

    def test_a_temporary_failure_stops_and_the_next_run_sends(self):
        self.state.queue.append(entry("bbbb"))
        self.server.failures["sendMessage"] = 429
        result = self.run_pass()
        self.assertIn("429", result.error)
        self.assertEqual(len(self.server.sent("sendMessage")), 1)
        del self.server.failures["sendMessage"]
        self.assertEqual(self.run_pass().sent, 2)

    def test_one_refused_message_does_not_block_the_others(self):
        self.state.queue.append(entry("bbbb"))
        self.server.failures["sendMessage"] = [400]
        result = self.run_pass()
        self.assertEqual((result.error, result.sent, len(self.warnings)), (None, 1, 1))

    def test_a_bad_draft_is_marked_and_not_sent_again(self):
        self.state.queue.append(entry("bbbb"))
        self.server.failures["sendMessage"] = [
            (400, "Bad Request: message is too long")
        ]
        self.assertEqual(self.run_pass().sent, 1)
        self.assertTrue(self.state.queue[0]["card_refused"])
        self.assertEqual(self.run_pass().sent, 0)
        self.assertEqual(len(self.server.sent("sendMessage")), 2)

    def test_a_chat_problem_or_two_refusals_stop_the_sending(self):
        for failure, tries in (((400, "Bad Request: chat not found"), 1), (400, 2)):
            with self.subTest(failure=failure):
                self.setUp()
                self.state.queue += [entry("bbbb"), entry("cccc")]
                self.server.failures["sendMessage"] = failure
                self.assertIsNotNone(self.run_pass().error)
                self.assertEqual(len(self.server.sent("sendMessage")), tries)
                self.assertFalse(any("card_refused" in e for e in self.state.queue))

    def test_nothing_changes_if_presses_cannot_be_read(self):
        self.server.failures["getUpdates"] = 409
        with self.assertRaises(TelegramError):
            self.run_pass()
        self.assertEqual(self.saved, [])
        self.assertEqual(self.server.sent("sendMessage"), [])


class PressAfterPublishingTests(ApprovalCase):
    def test_an_old_button_still_works(self):
        for status in ("publishing", "published"):
            with self.subTest(status=status):
                self.setUp()
                message_id = self.send_card()
                self.state.queue[0]["status"] = status
                self.server.press("r:aaaa", message_id)
                self.run_pass(NOW + HOUR)
                self.assertEqual(self.state.queue[0]["status"], status)
                self.assertEqual(self.answers(), ["Already decided"])
                markup = self.server.sent("editMessageReplyMarkup")[0]["reply_markup"]
                button = markup["inline_keyboard"][0][0]
                self.assertEqual(button["text"], TEXTS["en"]["approved_button"])


class UnknownEntryTests(ApprovalCase):
    def test_old_buttons_are_removed_silently(self):
        self.state.queue = []
        self.server.press("a:gone", 55)
        self.server.press("x:gone", 56)  # a "decided" mark stays
        self.run_pass()
        self.assertEqual(self.answers(), ["", ""])
        removed = self.server.sent("editMessageReplyMarkup")
        self.assertEqual([p["message_id"] for p in removed], [55])
        self.assertEqual(removed[0]["reply_markup"], {"inline_keyboard": []})
        self.assertEqual(self.server.sent("sendMessage"), [])


class PressTests(ApprovalCase):
    def test_approve_and_reject(self):
        for action, status in (("a", "approved"), ("r", "rejected")):
            with self.subTest(status=status):
                self.setUp()
                message_id = self.send_card()
                self.server.press(f"{action}:aaaa", message_id)
                self.run_pass(NOW + HOUR)
                item = self.state.queue[0]
                self.assertEqual(item["status"], status)
                self.assertEqual(item["updated_at"], format_time(NOW + HOUR))
                self.assertEqual(self.answers(), [status.capitalize()])
                edit = self.server.sent("editMessageReplyMarkup")[0]
                self.assertEqual(edit["message_id"], message_id)
                self.assertEqual(
                    edit["reply_markup"]["inline_keyboard"][0][0]["callback_data"],
                    "x:aaaa",
                )

    def test_the_last_press_of_a_batch_wins(self):
        message_id = self.send_card()
        self.server.press("a:aaaa", message_id)
        self.server.press("r:aaaa", message_id)
        self.server.updates.reverse()  # the order of update_id counts
        result = self.run_pass()
        self.assertEqual(self.state.queue[0]["status"], "rejected")
        self.assertEqual((result.approved, result.rejected), (0, 1))
        self.assertEqual(self.answers(), ["Rejected", "Rejected"])

    def test_a_saved_decision_does_not_change(self):
        message_id = self.send_card()
        self.server.press("a:aaaa", message_id)
        self.run_pass(NOW + HOUR)
        self.server.calls.clear()
        self.server.press("r:aaaa", message_id)
        self.server.press("x:aaaa", message_id)
        self.run_pass(NOW + 2 * HOUR)
        item = self.state.queue[0]
        self.assertEqual(
            (item["status"], item["updated_at"]), ("approved", format_time(NOW + HOUR))
        )
        self.assertEqual(self.answers(), ["Already decided", "Already decided"])
        self.assertEqual(self.server.sent("sendMessage"), [])

    def test_strangers_are_ignored_completely(self):
        message_id = self.send_card()
        self.server.press("a:aaaa", message_id, user=STRANGER_ID)
        self.server.press("a:aaaa", message_id, chat=STRANGER_ID)
        self.server.press("a:aaaa", message_id, user=STRANGER_ID, chat=STRANGER_ID)
        self.server.message("hello", chat=STRANGER_ID)
        self.run_pass()
        self.assertEqual(self.state.queue[0]["status"], "pending")
        self.assertEqual([name for name, _ in self.server.calls], ["getUpdates"])
        self.assertNotIn(str(STRANGER_ID), str(self.state.to_dict()))
        self.assertEqual(self.state.telegram_offset, self.server.updates[-1]["update_id"] + 1)

    def test_unknown_entry_and_bad_data_change_nothing(self):
        message_id = self.send_card()
        self.server.press("a:zzzz", message_id)
        self.server.press("nonsense", message_id)
        self.server.updates.append({"update_id": 5000, "callback_query": {"id": 1}})
        self.run_pass()
        self.assertEqual(self.state.queue[0]["status"], "pending")
        self.assertEqual(self.answers(), ["", ""])

    def test_a_press_on_another_message_does_not_count(self):
        # For example after a state reset, when the item was collected again.
        self.server.press("a:aaaa", 55)
        self.run_pass()
        self.assertEqual(self.state.queue[0]["status"], "pending")
        self.assertEqual(self.answers(), ["This message is outdated"])

    def test_refused_answers_are_ignored(self):
        message_id = self.send_card()
        self.server.press("a:aaaa", message_id)
        self.server.failures["answerCallbackQuery"] = 400
        self.server.failures["editMessageReplyMarkup"] = 400
        result = self.run_pass()
        self.assertEqual((result.approved, result.error), (1, None))
        self.assertEqual(self.warnings, [])


    def test_programming_errors_are_not_hidden(self):
        for method in ("answerCallbackQuery", "editMessageReplyMarkup"):
            with self.subTest(method=method):
                self.setUp()
                message_id = self.send_card()
                self.server.press("a:aaaa", message_id)
                self.server.failures[method] = TypeError("a bug")
                with self.assertRaises(RuntimeError):
                    self.run_pass()


class PressCountTests(ApprovalCase):
    def dropped(self, result):
        return {name: count for name, count in result.dropped.items() if count}

    def test_nothing_received(self):
        result = self.run_pass()
        self.assertEqual((result.updates, result.presses, result.matched), (0, 0, 0))
        self.assertEqual(self.dropped(result), {})

    def test_every_reason_is_counted(self):
        self.state.queue.append(entry("bbbb", status="rejected"))
        message_id = self.send_card()
        self.server.message("hello")  # an update, but not a press
        self.server.press("a:aaaa", message_id, user=STRANGER_ID)
        self.server.updates.append({"update_id": 5000, "callback_query": {"id": 1}})
        self.server.press("a:zzzz", message_id)
        self.server.press("a:bbbb", message_id)
        self.server.press("a:aaaa", message_id + 50)
        self.server.press("q:aaaa", message_id)
        self.server.press("a:aaaa", message_id)
        self.server.press("r:aaaa", message_id)
        result = self.run_pass()
        self.assertEqual((result.updates, result.presses, result.matched), (9, 8, 2))
        self.assertEqual(self.dropped(result), dict.fromkeys(result.dropped, 1))
        self.assertEqual((result.approved, result.rejected), (0, 1))

    def test_the_line_holds_only_counts(self):
        message_id = self.send_card()
        self.server.press("a:aaaa", message_id)
        self.assertEqual(
            self.run_pass().press_line(),
            "Presses: 1 updates received, 1 button presses, 1 matched, 0 dropped "
            "(wrong chat 0, unreadable 0, unknown entry 0, already decided 0, "
            "other message 0, unknown button 0)",
        )


class OffsetTests(ApprovalCase):
    def test_a_failed_save_loses_nothing(self):
        message_id = self.send_card()
        before = self.state.to_dict()
        self.server.press("a:aaaa", message_id)

        def broken():
            raise StateError("disk full")

        with self.assertRaises(StateError):
            self.run_pass(save=broken)
        self.assertEqual([name for name, _ in self.server.calls], ["getUpdates"])

        # The next run starts from the file as it was and gets the press again.
        self.state = State(
            queue=before["queue"],
            telegram_offset=before["telegram_offset"],
        )
        self.state.queue[0].update(status="pending")
        self.state.queue[0].pop("updated_at", None)
        self.assertEqual(self.run_pass().approved, 1)

    def test_the_offset_is_taken_from_the_state(self):
        self.state.telegram_offset = 500
        self.state.last_update_at = format_time(NOW - HOUR)
        self.run_pass()
        self.assertEqual(self.server.sent("getUpdates")[0]["offset"], 500)

    def test_an_old_offset_is_not_used(self):
        self.state.telegram_offset = 500
        self.state.last_update_at = format_time(NOW - timedelta(days=7))
        self.run_pass()
        self.assertNotIn("offset", self.server.sent("getUpdates")[0])


class ResendAndResetTests(ApprovalCase):
    def test_drafts_are_sent_again_after_a_long_break(self):
        old_id = self.send_card()
        self.assertEqual(self.run_pass(NOW + 23 * HOUR).sent, 0)
        result = self.run_pass(NOW + 48 * HOUR)
        self.assertEqual((result.resent, result.sent), (1, 1))
        self.assertNotEqual(self.state.queue[0]["message_id"], old_id)
        removed = self.server.sent("editMessageReplyMarkup")[0]
        self.assertEqual(removed["reply_markup"], {"inline_keyboard": []})

    def test_regular_runs_never_send_again(self):
        self.send_card()
        for hours in range(2, 72, 2):
            self.assertEqual(self.run_pass(NOW + hours * HOUR).sent, 0)

    def test_the_reset_notice_is_sent_once(self):
        self.state = State(reset_notice=True)
        self.server.failures["sendMessage"] = 500
        self.run_pass()
        self.assertTrue(self.state.reset_notice)
        del self.server.failures["sendMessage"]
        self.server.calls.clear()
        self.run_pass()
        self.run_pass()
        texts = [p["text"] for p in self.server.sent("sendMessage")]
        self.assertEqual(texts, [TEXTS["en"]["state_reset_notice"]])
        self.assertFalse(self.state.reset_notice)


class CardTests(unittest.TestCase):
    def test_only_the_description_is_shortened(self):
        draft = "d" * 3000 + "\n" + LINK
        card = build_card(entry(draft=draft, summary="s" * 2000), TEXTS["en"])
        self.assertEqual(text_length(card), MESSAGE_MAX_CHARS)
        self.assertTrue(card.startswith(draft))
        self.assertTrue(card.endswith(ELLIPSIS))

    def test_no_room_leaves_the_draft_whole(self):
        draft = "d" * MESSAGE_MAX_CHARS
        item = entry(draft=draft, draft_from_full_text=True)
        self.assertEqual(build_card(item, TEXTS["en"]), draft)
        self.assertIsNone(build_card(entry(draft=draft + "d"), TEXTS["en"]))

    def test_full_text_note_and_language(self):
        card = build_card(entry(draft_from_full_text=True), TEXTS["ru"])
        self.assertIn(TEXTS["ru"]["full_text_note"], card)
        self.assertIn(TEXTS["ru"]["description_header"], card)

    def test_both_languages_have_the_same_texts(self):
        self.assertEqual(set(TEXTS["en"]), set(TEXTS["ru"]))

    def test_language_setting(self):
        data = {
            "sources": [
                {"name": "A", "url": "https://example.com/a", "terms_url": "https://example.com/t"}
            ],
            "publisher": {"type": "telegram"},
            "max_per_run": 1,
            "style": "s",
            "model": "m",
        }
        self.assertEqual(parse_config(data).language, "en")
        self.assertEqual(parse_config({**data, "language": "ru"}).language, "ru")
        with self.assertRaises(ConfigError):
            parse_config({**data, "language": "xx"})


class CommandTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "state.json"
        save_state(self.path, State(queue=[entry()]))
        self.server = FakeTelegram()

    def run_cli(self, *extra, env=None):
        env = (
            {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_APPROVAL_CHAT_ID": str(CHAT_ID)}
            if env is None
            else env
        )
        out, err, log = io.StringIO(), io.StringIO(), io.StringIO()
        handler = logging.StreamHandler(log)
        logging.getLogger().addHandler(handler)
        bot = lambda token: TelegramBot(token, opener=self.server)
        try:
            with mock.patch.dict("os.environ", env, clear=True), \
                    mock.patch.object(cli, "TelegramBot", bot), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(
                    ["--config", str(FIXTURE_CONFIG), "--state", str(self.path),
                     "--approve", *extra]
                )
        finally:
            logging.getLogger().removeHandler(handler)
        return code, out.getvalue() + err.getvalue() + log.getvalue()

    def assert_no_secrets(self, output):
        for text in (output, self.path.read_text(encoding="utf-8")):
            self.assertNotIn("sentinel-token", text)
            self.assertNotIn(str(CHAT_ID), text)

    def test_send_then_approve(self):
        code, output = self.run_cli()
        self.assertEqual(code, 0)
        self.assert_no_secrets(output)
        message_id = load_state(self.path).queue[0]["message_id"]
        self.server.press("a:aaaa", message_id)
        code, output = self.run_cli()
        self.assertIn("1 approved", output)
        self.assertEqual(output.count("Presses: "), 1)
        self.assertIn("1 button presses, 1 matched, 0 dropped", output)
        self.assertEqual(load_state(self.path).queue[0]["status"], "approved")
        self.assert_no_secrets(output)

    def test_failures_show_no_secrets(self):
        for method in ("getUpdates", "sendMessage"):
            for failure in (401, OSError(f"{TOKEN} {CHAT_ID}")):
                with self.subTest(method=method, failure=failure):
                    self.server.failures = {method: failure}
                    code, output = self.run_cli()
                    self.assertEqual(code, 1)
                    self.assert_no_secrets(output)

    def test_exceptions_that_quote_the_address(self):
        # (exception class, does it count as a failed request)
        cases = ((InvalidURL, True), (OSError, True), (ValueError, False), (RuntimeError, False))
        methods = ("getUpdates", "sendMessage", "answerCallbackQuery", "editMessageReplyMarkup")
        for error, is_request_failure in cases:
            for method in methods:
                with self.subTest(error=error.__name__, method=method):
                    self.check_leaky_opener(error, method, is_request_failure)

    def check_leaky_opener(self, error, method, is_request_failure):
        save_state(self.path, State(queue=[entry()]))
        self.server = fake = FakeTelegram()
        if method in ("answerCallbackQuery", "editMessageReplyMarkup"):
            self.run_cli()  # the card goes out first
            fake.press("a:aaaa", load_state(self.path).queue[0]["message_id"])
        quoted = []

        def leaky(request, timeout):
            if request.full_url.endswith("/" + method):
                quoted.append(f"failed: {request.full_url}")
                raise error(quoted[-1])
            return fake(request, timeout)

        self.server = leaky
        try:
            code, output = self.run_cli()
        except RuntimeError as exc:
            # Not swallowed by _quietly, and nothing in it shows the token.
            self.assertFalse(is_request_failure)
            self.assertNotIsInstance(exc, TelegramError)
            self.assertIn(error.__name__, str(exc))
            self.assert_no_secrets(
                str(exc) + repr(exc) + "".join(traceback.format_exception(exc))
            )
        else:
            self.assertTrue(is_request_failure, "a programming error was swallowed")
            # A refused answer or button change is ignored; anything else fails.
            cosmetic = method in ("answerCallbackQuery", "editMessageReplyMarkup")
            self.assertEqual(code, 0 if cosmetic else 1)
            self.assert_no_secrets(output)
        self.assertIn("sentinel-token", quoted[0])  # the trap really held the token

    def test_missing_or_wrong_settings_make_no_request(self):
        for env in (
            {},
            {"TELEGRAM_BOT_TOKEN": TOKEN},
            {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_APPROVAL_CHAT_ID": "@name"},
        ):
            code, output = self.run_cli(env=env)
            self.assertEqual(code, 1)
            self.assert_no_secrets(output)
        self.assertEqual(self.server.calls, [])

    def test_dry_run_needs_no_token_and_changes_nothing(self):
        before = self.path.read_bytes()
        code, output = self.run_cli("--dry-run", env={})
        self.assertEqual(code, 0)
        self.assertIn("1 drafts would be sent", output)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.server.calls, [])

    def test_a_damaged_state_is_reported_to_the_chat(self):
        self.path.write_text("{broken", encoding="utf-8")
        self.server.failures = {"getUpdates": 500}
        self.run_cli()  # fails, but the need to notify is already saved
        self.assertTrue(load_state(self.path).reset_notice)
        self.server.failures = {}
        self.run_cli()
        self.assertEqual(
            self.server.sent("sendMessage")[0]["text"], TEXTS["en"]["state_reset_notice"]
        )
        self.assertFalse(load_state(self.path).reset_notice)


if __name__ == "__main__":
    unittest.main()
