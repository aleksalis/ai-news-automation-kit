"""Tests for config loading. No network, no real keys."""

from __future__ import annotations

import contextlib
import copy
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import tests  # noqa: F401  (blocks the network)
from news_kit.__main__ import main
from news_kit.config import ConfigError, load_config, parse_config

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"

VALID = {
    "sources": [
        {
            "name": "S",
            "url": "https://example.com/f.xml",
            "terms_url": "https://example.com/t",
        }
    ],
    "max_per_run": 2,
    "style": "Short.",
    "model": "claude-haiku-5-5",
    "publisher": {"type": "telegram"},
}


def variant(**changes):
    data = copy.deepcopy(VALID)
    for key, value in changes.items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    return data


class LabelsTests(unittest.TestCase):
    def test_defaults(self):
        config = parse_config(variant())
        self.assertEqual(config.source_label, "Source:")
        self.assertEqual(config.ai_label, "Prepared with AI")

    def test_custom_labels_are_trimmed(self):
        config = parse_config(
            variant(labels={"source": " Via ", "prepared_with_ai": "Made with a model"})
        )
        self.assertEqual(config.source_label, "Via")
        self.assertEqual(config.ai_label, "Made with a model")

    def test_one_label_may_be_left_out(self):
        config = parse_config(variant(labels={"source": "From:"}))
        self.assertEqual(config.source_label, "From:")
        self.assertEqual(config.ai_label, "Prepared with AI")

    def test_bad_labels_are_reported(self):
        bad = [
            {"source": ""},
            {"source": "   "},
            {"prepared_with_ai": 5},
            {"prepared_with_ai": None},
            {"colour": "red"},
            "text",
            ["a"],
        ]
        for labels in bad:
            with self.subTest(labels=labels):
                with self.assertRaises(ConfigError) as ctx:
                    parse_config(variant(labels=labels))
                self.assertIn("labels", str(ctx.exception))

    def test_example_config_has_the_default_labels(self):
        config = load_config(ROOT / "config.yaml")
        self.assertEqual(config.source_label, "Source:")
        self.assertEqual(config.ai_label, "Prepared with AI")


class EffortTests(unittest.TestCase):
    def test_default_is_medium(self):
        self.assertEqual(parse_config(variant()).effort, "medium")

    def test_low_and_medium_are_accepted(self):
        for value in ("low", "medium"):
            with self.subTest(value=value):
                self.assertEqual(parse_config(variant(effort=value)).effort, value)

    def test_other_values_are_reported(self):
        for value in ("high", "Low", "", 1, True, ["low"]):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError) as ctx:
                    parse_config(variant(effort=value))
                self.assertIn("'effort' must be one of: low, medium.", str(ctx.exception))

    def test_check_config_shows_the_message(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.yaml"
            text = (ROOT / "config.yaml").read_text(encoding="utf-8")
            path.write_text(
                text.replace("effort: medium", "effort: high"), encoding="utf-8"
            )
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(["--config", str(path), "--check-config"])
        self.assertEqual(code, 1)
        self.assertIn("'effort' must be one of: low, medium.", err.getvalue())

    def test_example_config_has_the_chosen_model_and_effort(self):
        config = load_config(ROOT / "config.yaml")
        self.assertEqual((config.model, config.effort), ("claude-sonnet-5-5", "medium"))


class PostMaxCharsTests(unittest.TestCase):
    def test_defaults_by_publisher(self):
        self.assertEqual(parse_config(variant()).post_max_chars, 4096)
        threads = parse_config(variant(publisher={"type": "threads"}))
        self.assertEqual(threads.post_max_chars, 500)

    def test_custom_value(self):
        self.assertEqual(parse_config(variant(post_max_chars=280)).post_max_chars, 280)

    def test_bad_values_are_reported(self):
        for value in (0, -5, True, "500", 12.5):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError) as ctx:
                    parse_config(variant(post_max_chars=value))
                self.assertIn("post_max_chars", str(ctx.exception))


class LoadFileTests(unittest.TestCase):
    def test_valid_fixture(self):
        config = load_config(FIXTURES / "valid.yaml")
        self.assertEqual(len(config.sources), 2)
        self.assertEqual(config.publisher_type, "threads")
        self.assertEqual(config.max_per_run, 3)
        self.assertEqual(config.include, ("alpha",))
        self.assertEqual(config.exclude, ("beta",))

    def test_repository_config_is_valid(self):
        config = load_config(ROOT / "config.yaml")
        self.assertGreaterEqual(len(config.sources), 1)

    def test_missing_file(self):
        with self.assertRaises(ConfigError) as ctx:
            load_config(FIXTURES / "does_not_exist.yaml")
        self.assertIn("does_not_exist.yaml", str(ctx.exception))

    def test_broken_yaml_syntax(self):
        with self.assertRaises(ConfigError) as ctx:
            load_config(FIXTURES / "invalid_syntax.yaml")
        self.assertIn("not valid YAML", str(ctx.exception))

    def test_empty_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "empty.yaml"
            path.write_text("", encoding="utf-8")
            with self.assertRaises(ConfigError) as ctx:
                load_config(path)
        self.assertIn("empty", str(ctx.exception))

    def test_missing_terms_url(self):
        with self.assertRaises(ConfigError) as ctx:
            load_config(FIXTURES / "missing_terms.yaml")
        self.assertIn("terms_url", str(ctx.exception))


class ValidationTests(unittest.TestCase):
    def assertProblem(self, data, word):
        with self.assertRaises(ConfigError) as ctx:
            parse_config(data)
        self.assertIn(word, str(ctx.exception))

    def test_not_a_mapping(self):
        self.assertProblem(["a", "b"], "settings")

    def test_sources_missing_or_empty(self):
        self.assertProblem(variant(sources=None), "sources")
        self.assertProblem(variant(sources=[]), "sources")

    def test_source_missing_url(self):
        bad = [{"name": "S", "terms_url": "https://example.com/t"}]
        self.assertProblem(variant(sources=bad), "'url'")

    def test_source_url_not_http(self):
        bad = [
            {
                "name": "S",
                "url": "ftp://example.com/f.xml",
                "terms_url": "https://example.com/t",
            }
        ]
        self.assertProblem(variant(sources=bad), "'url'")

    def test_bad_publisher_type(self):
        self.assertProblem(variant(publisher={"type": "email"}), "publisher.type")
        self.assertProblem(variant(publisher=None), "publisher.type")

    def test_bad_max_per_run(self):
        for bad in (0, -1, "five", True, 2.5):
            with self.subTest(value=bad):
                self.assertProblem(variant(max_per_run=bad), "max_per_run")

    def test_bad_approval(self):
        self.assertProblem(variant(approval="sometimes"), "approval")

    def test_approval_defaults_to_manual(self):
        self.assertEqual(parse_config(variant()).approval, "manual")

    def test_missing_model_and_style(self):
        self.assertProblem(variant(model=None), "'model'")
        self.assertProblem(variant(style=None), "'style'")

    def test_rewrite_allowed_defaults_to_false(self):
        # No rewrite_allowed means: headline and link only.
        config = parse_config(variant())
        self.assertIs(config.sources[0].rewrite_allowed, False)

    def test_rewrite_allowed_true_is_kept(self):
        data = variant()
        data["sources"][0]["rewrite_allowed"] = True
        self.assertIs(parse_config(data).sources[0].rewrite_allowed, True)

    def test_rewrite_allowed_must_be_boolean(self):
        data = variant()
        data["sources"][0]["rewrite_allowed"] = "yes please"
        self.assertProblem(data, "rewrite_allowed")

    def test_all_problems_reported_together(self):
        with self.assertRaises(ConfigError) as ctx:
            parse_config(variant(max_per_run=0, model=None))
        text = str(ctx.exception)
        self.assertIn("max_per_run", text)
        self.assertIn("model", text)


class CommandLineTests(unittest.TestCase):
    def run_cli(self, config_path):
        # Remove every secret so the test proves no keys are needed.
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("TELEGRAM_", "ANTHROPIC_", "THREADS_"))
        }
        # A copy of the program in a temporary folder: its "project root" has
        # no .env, so the real one is never read.
        with tempfile.TemporaryDirectory() as folder:
            shutil.copytree(ROOT / "news_kit", Path(folder) / "news_kit")
            return subprocess.run(
                [sys.executable, "-m", "news_kit", "--config", str(config_path)],
                cwd=folder,
                env=env,
                capture_output=True,
                text=True,
            )

    def test_valid_config_prints_summary(self):
        result = self.run_cli(FIXTURES / "valid.yaml")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Sources: 2", result.stdout)
        self.assertIn("Publisher: threads", result.stdout)

    def test_broken_config_gives_clear_message(self):
        result = self.run_cli(FIXTURES / "missing_terms.yaml")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Config error", result.stderr)
        self.assertIn("terms_url", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
