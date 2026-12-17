"""Tests for --save-chat-id. Only temporary .env files, never the real one."""

from __future__ import annotations

import codecs
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from news_kit import __main__ as cli
from news_kit.chat_setup import find_private_start_chats
from news_kit.envfile import EnvFileError, set_env_value
from news_kit.telegram import TelegramBot
from tests.fake_telegram import CHAT_ID, STRANGER_ID, TOKEN, FakeTelegram

FIXTURE_CONFIG = Path(__file__).resolve().parent / "fixtures" / "valid.yaml"
OTHER_KEY = "sentinel-key-for-tests-0123456789"
ORIGINAL = (
    "# my settings\r\n"
    f"TELEGRAM_BOT_TOKEN={TOKEN}\r\n"
    "TELEGRAM_APPROVAL_CHAT_ID=\r\n"
    f'ANTHROPIC_API_KEY="{OTHER_KEY}"\r\n'
    "\r\n"
    "odd line without equals"
)


class TempFileCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / ".env"


class SetValueTests(TempFileCase):
    def test_only_the_one_line_changes(self):
        for bom, encoding in (
            (b"", "utf-8"),
            (codecs.BOM_UTF8, "utf-8"),
            (codecs.BOM_UTF16_LE, "utf-16-le"),
        ):
            with self.subTest(bom=bom):
                self.path.write_bytes(bom + ORIGINAL.encode(encoding))
                set_env_value(self.path, "TELEGRAM_APPROVAL_CHAT_ID", "42")
                expected = ORIGINAL.replace("CHAT_ID=\r\n", "CHAT_ID=42\r\n")
                self.assertEqual(self.path.read_bytes(), bom + expected.encode(encoding))

    def test_a_missing_line_is_added(self):
        self.path.write_bytes(b"A=1")
        set_env_value(self.path, "TELEGRAM_APPROVAL_CHAT_ID", "42")
        self.assertEqual(self.path.read_bytes(), b"A=1\nTELEGRAM_APPROVAL_CHAT_ID=42\n")

    def test_an_existing_value_is_kept(self):
        self.path.write_bytes(b"TELEGRAM_APPROVAL_CHAT_ID=1\n")
        with self.assertRaises(EnvFileError):
            set_env_value(self.path, "TELEGRAM_APPROVAL_CHAT_ID", "42")
        self.assertEqual(self.path.read_bytes(), b"TELEGRAM_APPROVAL_CHAT_ID=1\n")

    def test_a_failed_write_leaves_the_file_as_it_was(self):
        self.path.write_bytes(ORIGINAL.encode())
        with mock.patch("news_kit.envfile.os.replace", side_effect=OSError("no")):
            with self.assertRaises(EnvFileError):
                set_env_value(self.path, "TELEGRAM_APPROVAL_CHAT_ID", "42")
        self.assertEqual(self.path.read_bytes(), ORIGINAL.encode())
        self.assertEqual([p.name for p in self.path.parent.iterdir()], [".env"])


class FindChatTests(unittest.TestCase):
    def test_only_private_start_messages_count(self):
        server = FakeTelegram()
        server.message("/start", chat=-100, kind="group", user=STRANGER_ID)
        server.message("hello", chat=STRANGER_ID)
        server.message("/started", chat=STRANGER_ID)
        server.message("/start")
        server.message("/start again")
        server.press("a:1", 5)
        server.updates.append({"update_id": 1, "message": {"chat": {}}})
        self.assertEqual(find_private_start_chats(server.updates), {CHAT_ID})


class CommandTests(TempFileCase):
    def setUp(self):
        super().setUp()
        self.path.write_bytes(ORIGINAL.encode())
        self.server = FakeTelegram()

    def run_cli(self):
        out, err = io.StringIO(), io.StringIO()
        bot = lambda token: TelegramBot(token, opener=self.server)
        with mock.patch.dict("os.environ", {}, clear=True), \
                mock.patch.object(cli, "TelegramBot", bot), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.run_from_command_line(
                ["--config", str(FIXTURE_CONFIG), "--save-chat-id"],
                env_file=self.path,
            )
        return code, out.getvalue() + err.getvalue()

    def assert_no_secrets(self, output):
        for secret in ("sentinel-token", OTHER_KEY, str(CHAT_ID), str(STRANGER_ID)):
            self.assertNotIn(secret, output)
        # The token stays only on its own line of .env.
        self.assertEqual(self.path.read_bytes().count(TOKEN.encode()), 1)

    def test_saves_the_id_without_showing_it(self):
        self.server.message("/start")
        code, output = self.run_cli()
        self.assertEqual(code, 0)
        self.assert_no_secrets(output)
        self.assertEqual(
            self.path.read_bytes(),
            ORIGINAL.replace("CHAT_ID=\r\n", f"CHAT_ID={CHAT_ID}\r\n").encode(),
        )
        self.assertEqual(self.server.sent("sendMessage")[0]["chat_id"], CHAT_ID)
        self.assertNotIn("offset", self.server.sent("getUpdates")[0])

        self.server.calls.clear()
        code, output = self.run_cli()  # a second time: nothing to do
        self.assertEqual((code, self.server.calls), (0, []))
        self.assert_no_secrets(output)

    def test_no_start_or_two_chats_save_nothing(self):
        for chats in ((), (CHAT_ID, STRANGER_ID)):
            with self.subTest(chats=len(chats)):
                self.server = FakeTelegram()
                for chat in chats:
                    self.server.message("/start", chat=chat)
                code, output = self.run_cli()
                self.assertEqual(code, 1)
                self.assert_no_secrets(output)
                self.assertEqual(self.path.read_bytes(), ORIGINAL.encode())

    def test_failures_show_no_secrets(self):
        self.server.message("/start")
        for method in ("getUpdates", "sendMessage"):
            with self.subTest(method=method):
                self.path.write_bytes(ORIGINAL.encode())
                self.server.failures = {method: 401}
                _, output = self.run_cli()
                self.assertIn("401", output)
                self.assert_no_secrets(output)


if __name__ == "__main__":
    unittest.main()
