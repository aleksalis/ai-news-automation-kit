"""Tests for news_kit/compare.py: fake feed, fake models, no network, no key."""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401  (blocks the network)
from news_kit import compare
from news_kit.model import OK, ModelError, Reply

CONFIG = """
sources:
  - name: Allowed
    url: https://example.com/a.xml
    terms_url: https://example.com/terms
    rewrite_allowed: true
  - name: Headline Only
    url: https://example.com/b.xml
    terms_url: https://example.com/terms
max_per_run: 1
style: "Short."
model: claude-haiku-5-5
publisher:
  type: telegram
"""

DETAILS = "The town library said it will open on Sundays. Visits rose by 12 percent."


def feed(url):
    items = "".join(
        f"<item><title>Title {n}</title><link>https://example.com/n/{n}</link>"
        f"<description>{DETAILS if n < 4 else 'Short.'}</description></item>"
        for n in range(1, 5)
    )
    return f'<rss version="2.0"><channel>{items}</channel></rss>'.encode()


class Fake:
    def __init__(self, name, script=None):
        self.name, self.script, self.calls = name, script, 0

    def complete(self, system, user):
        self.calls += 1
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, BaseException):
                raise item
            return Reply(item, OK)
        return Reply(f"Draft by {self.name}.", OK, 1000, 100, 40)


class CompareTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.config = self.root / "config.yaml"
        self.config.write_text(CONFIG, encoding="utf-8")
        self.output = self.root / "compare"
        self.models = []

    def run_main(self, *extra, script=None, key="sentinel-key-for-tests"):
        def make_model(name, api_key, effort):
            self.models.append(Fake(f"{name} {effort}", list(script) if script else None))
            return self.models[-1]

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": key}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = compare.main(
                ["--config", str(self.config), *extra],
                fetch=feed, make_model=make_model, output_dir=self.output,
            )
        return code, out.getvalue(), err.getvalue()

    def report(self):
        (path,) = self.output.glob("comparison-*.md")
        return path.read_text("utf-8")

    def test_without_run_only_the_estimate_is_shown(self):
        code, out, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("API calls: 12 (3 per variant); at most 24", out)
        self.assertIn("Total: about $", out)
        self.assertEqual(self.models, [])
        self.assertFalse(self.output.exists())

    def test_run_writes_both_drafts_tokens_and_a_separate_state(self):
        code, _, _ = self.run_main("--run", "--items", "2")
        self.assertEqual(code, 0)
        self.assertEqual([m.calls for m in self.models], [2, 2, 2, 2])
        text = self.report()
        for part in (
            "https://example.com/n/1",
            "Title 2",
            "Visits rose by 12 percent.",
            f"Draft by {compare.HAIKU} low.",
            f"Draft by {compare.HAIKU} medium.",
            f"Draft by {compare.SONNET} low.",
            f"Draft by {compare.SONNET} medium.",
            "NO_DRAFT: no",
            "1000 input, 100 output (of them thinking: 40)",
            "## Total cost",
        ):
            self.assertIn(part, text)
        self.assertNotIn("sentinel-key", text)
        self.assertEqual(
            sorted(p.name for p in self.root.iterdir()), ["compare", "config.yaml"]
        )
        self.assertTrue((self.output / "state.json").exists())

    def test_an_unclear_text_is_shown_as_headline_and_link(self):
        code, _, _ = self.run_main("--run", "--items", "1", script=["NO_DRAFT"])
        self.assertEqual(code, 0)
        self.assertIn("headline + link; model answered: NO_DRAFT", self.report())
        self.assertIn("NO_DRAFT: yes", self.report())

    def test_an_estimate_above_the_limit_calls_nothing(self):
        code, _, err = self.run_main("--run", "--max-cost", "0.001")
        self.assertEqual(code, 1)
        self.assertIn("above the cost limit", err)
        self.assertEqual(self.models, [])

    def test_no_draft_is_started_past_the_limit(self):
        # The estimate passes; the answers then turn out to cost more than it said.
        with mock.patch.object(compare, "TYPICAL_OUTPUT_TOKENS", 0):
            code, out, err = self.run_main("--run", "--max-cost", "0.03")
        self.assertEqual(code, 1)
        self.assertIn("stay under the cost limit", err)
        self.assertLess(sum(m.calls for m in self.models), 12)
        self.assertIn("Total cost: $", out)

    def test_an_api_error_stops_and_keeps_the_report(self):
        error = ModelError("Model API error: status 401.", retryable=False)
        code, _, err = self.run_main("--run", script=[error])
        self.assertEqual(code, 1)
        self.assertIn("status 401", err)
        self.assertIn("## 1.", self.report())

    def test_run_without_a_key_calls_nothing(self):
        code, _, err = self.run_main("--run", key="")
        self.assertEqual(code, 1)
        self.assertIn("ANTHROPIC_API_KEY", err)
        self.assertEqual(self.models, [])


if __name__ == "__main__":
    unittest.main()
