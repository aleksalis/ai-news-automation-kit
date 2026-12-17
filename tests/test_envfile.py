"""Tests for .env loading. Only temporary files, never the real .env.
The key below is a made-up marker, not a real key."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import tests  # noqa: F401  (blocks the network)
from news_kit import __main__ as cli
from news_kit.envfile import KNOWN_NAMES, load_env_file, parse_env
from news_kit.model import read_api_key

SENTINEL_KEY = "sentinel-key-for-tests-0123456789"
FIXTURE_CONFIG = Path(__file__).resolve().parent / "fixtures" / "valid.yaml"


class LoadEnvFileTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / ".env"
        self.warnings = []

    def load(self, content: bytes | str, env: dict | None = None) -> dict:
        data = content.encode("utf-8") if isinstance(content, str) else content
        self.path.write_bytes(data)
        env = {} if env is None else env
        load_env_file(self.path, self.warnings.append, env)
        return env

    def test_only_known_names_are_loaded(self):
        env = self.load("ANTHROPIC_API_KEY=1\nHTTPS_PROXY=secret-looking\nOTHER=2\n")
        self.assertEqual(env, {"ANTHROPIC_API_KEY": "1"})
        self.assertEqual(len(self.warnings), 1)
        self.assertIn("2 unknown", self.warnings[0])
        self.assertNotIn("PROXY", self.warnings[0])

    def test_an_empty_variable_counts_as_not_set(self):
        for empty in ("", "   "):
            env = self.load("ANTHROPIC_API_KEY=new\n", {"ANTHROPIC_API_KEY": empty})
            self.assertEqual(env, {"ANTHROPIC_API_KEY": "new"})

    def test_env_example_holds_only_the_known_names_without_values(self):
        example = Path(__file__).resolve().parent.parent / ".env.example"
        lines = [
            line
            for line in example.read_text(encoding="utf-8").splitlines()
            if line and not line.startswith("#")
        ]
        self.assertEqual(lines, [f"{name}=" for name in KNOWN_NAMES])

    def test_lines_comments_and_quotes(self):
        env = parse_env(
            "# comment\n\n  # indented comment\nA=1\n B = two words \n"
            "C=\"double\"\nD='single'\nE=x=y\nF=\"unmatched\n"
        )
        self.assertEqual(
            env,
            {"A": "1", "B": "two words", "C": "double", "D": "single",
             "E": "x=y", "F": '"unmatched'},
        )

    def test_unusable_lines_are_skipped(self):
        env = parse_env("no equals sign\n=value\nbad name=1\nEMPTY=\nQ=\"\"\nOK=1\n")
        self.assertEqual(env, {"OK": "1"})

    def test_bom_and_windows_line_ends(self):
        for encoding in ("utf-8-sig", "utf-16"):
            with self.subTest(encoding=encoding):
                env = self.load(
                    "ANTHROPIC_API_KEY=1\r\nTELEGRAM_CHANNEL_ID=2\r\n".encode(encoding)
                )
                self.assertEqual(
                    env, {"ANTHROPIC_API_KEY": "1", "TELEGRAM_CHANNEL_ID": "2"}
                )

    def test_existing_variables_are_not_overwritten(self):
        env = self.load(
            "ANTHROPIC_API_KEY=from-file\nTELEGRAM_CHANNEL_ID=2\n",
            {"ANTHROPIC_API_KEY": "already set"},
        )
        self.assertEqual(
            env, {"ANTHROPIC_API_KEY": "already set", "TELEGRAM_CHANNEL_ID": "2"}
        )

    def test_missing_file_is_silent(self):
        env = {}
        load_env_file(self.path, self.warnings.append, env)
        self.assertEqual((env, self.warnings), ({}, []))

    def test_unreadable_file_warns_without_its_content(self):
        env = self.load(b"ANTHROPIC_API_KEY=" + SENTINEL_KEY.encode() + b"\xff\n")
        self.assertEqual(env, {})
        self.assertEqual(len(self.warnings), 1)
        self.assertNotIn(SENTINEL_KEY, self.warnings[0])

    def test_failure_to_set_does_not_show_the_value(self):
        class Refusing(dict):
            def __setitem__(self, name, value):
                raise ValueError(f"cannot store {value}")

        self.load(f"ANTHROPIC_API_KEY={SENTINEL_KEY}\n", Refusing())
        self.assertEqual(len(self.warnings), 1)
        self.assertNotIn(SENTINEL_KEY, self.warnings[0])


class CommandLineTests(unittest.TestCase):
    def test_key_is_loaded_and_never_printed(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict("os.environ"):
            os.environ.pop("ANTHROPIC_API_KEY", None)
            env_file = Path(folder) / ".env"
            env_file.write_text(
                f"ANTHROPIC_API_KEY={SENTINEL_KEY}\nbroken {SENTINEL_KEY}\n",
                encoding="utf-8",
            )
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.run_from_command_line(
                    ["--config", str(FIXTURE_CONFIG)], env_file=env_file
                )
            self.assertEqual(code, 0)
            self.assertEqual(read_api_key(), SENTINEL_KEY)
            self.assertNotIn(SENTINEL_KEY, out.getvalue() + err.getvalue())

    def test_only_the_project_root_file_is_used(self):
        root = Path(__file__).resolve().parent.parent
        self.assertEqual(cli.ENV_FILE, root / ".env")


if __name__ == "__main__":
    unittest.main()
