"""Tests for collecting news. Saved sample feeds only: no network, no keys."""

from __future__ import annotations

import contextlib
import io
import socket
import ssl
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from http.client import IncompleteRead
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError, URLError
from urllib.request import Request

import yaml

import tests  # noqa: F401  (blocks the network)
from news_kit import __main__ as cli
from news_kit import collector
from news_kit.collector import (
    CollectResult,
    FeedError,
    Item,
    apply_filters,
    clean_text,
    collect,
    collect_all,
    dedupe,
    fetch_feed,
    fetch_with_retries,
    format_items,
    full_texts,
    normalize_link,
    parse_feed,
)
from news_kit.config import ConfigError, load_config, parse_config

FEEDS = Path(__file__).resolve().parent / "fixtures" / "feeds"
FIXTURE_CONFIG = Path(__file__).resolve().parent / "fixtures" / "valid.yaml"

UTC = timezone.utc


def feed_bytes(name: str) -> bytes:
    return (FEEDS / name).read_bytes()


def make_config(urls, *, include=(), exclude=(), max_per_run=50):
    sources = [
        {
            "name": f"Feed {i}",
            "url": url,
            "terms_url": "https://example.com/terms",
        }
        for i, url in enumerate(urls, start=1)
    ]
    return parse_config(
        {
            "sources": sources,
            "filters": {"include": list(include), "exclude": list(exclude)},
            "max_per_run": max_per_run,
            "style": "Short.",
            "model": "claude-haiku-5-5",
            "publisher": {"type": "telegram"},
        }
    )


def fake_fetch(files: dict):
    """A stand-in for fetch_feed: url -> saved file name, or an exception."""

    def fetch(url):
        value = files[url]
        if isinstance(value, Exception):
            raise value
        return feed_bytes(value)

    return fetch


class NoNetworkTestCase(unittest.TestCase):
    """Every test in a subclass fails loudly if it tries to use the network."""

    def setUp(self):
        for target in ("socket.socket.connect", "socket.getaddrinfo"):
            patcher = mock.patch(
                target, side_effect=AssertionError("network used in a test")
            )
            patcher.start()
            self.addCleanup(patcher.stop)


class NetworkBlockTests(NoNetworkTestCase):
    def test_network_is_really_blocked(self):
        with self.assertRaises(AssertionError):
            socket.getaddrinfo("example.com", 80)


class ParseTests(NoNetworkTestCase):
    def test_rss_fields(self):
        items = parse_feed(feed_bytes("rss_basic.xml"), "Feed One")
        by_title = {i.title: i for i in items}
        self.assertEqual(len(items), 3)
        alpha = by_title["Alpha release announced"]
        self.assertEqual(alpha.link, "https://example.com/news/alpha")
        self.assertEqual(alpha.source, "Feed One")
        self.assertEqual(alpha.date, datetime(2025, 6, 2, 10, 0, tzinfo=UTC))
        self.assertEqual(alpha.summary, "First & best release.")

    def test_rss_date_with_offset_is_converted_to_utc(self):
        items = parse_feed(feed_bytes("rss_basic.xml"), "Feed One")
        beta = next(i for i in items if i.title == "Beta notes")
        self.assertEqual(beta.date, datetime(2025, 6, 1, 6, 30, tzinfo=UTC))

    def test_script_content_is_removed_from_summary(self):
        items = parse_feed(feed_bytes("rss_basic.xml"), "Feed One")
        beta = next(i for i in items if i.title == "Beta notes")
        self.assertEqual(beta.summary, "Notes for beta.")

    def test_item_without_summary_is_kept(self):
        items = parse_feed(feed_bytes("rss_basic.xml"), "Feed One")
        gamma = next(i for i in items if i.title == "Gamma update")
        self.assertEqual(gamma.summary, "")

    def test_atom_fields(self):
        items = parse_feed(feed_bytes("atom_basic.xml"), "Feed Two")
        by_title = {i.title: i for i in items}
        self.assertEqual(len(items), 2)
        delta = by_title["Delta feature"]
        # The page link, not the 'self' link of the feed entry.
        self.assertEqual(delta.link, "https://example.com/news/delta")
        self.assertEqual(delta.date, datetime(2025, 6, 4, 9, 0, tzinfo=UTC))
        self.assertEqual(delta.summary, "A new feature for everyone.")
        epsilon = by_title["Epsilon fix"]
        self.assertEqual(epsilon.date, datetime(2025, 6, 2, 15, 0, tzinfo=UTC))
        self.assertEqual(epsilon.summary, "Plain text content of the entry.")

    def test_incomplete_items(self):
        items = parse_feed(feed_bytes("rss_incomplete.xml"), "Feed")
        # Dropped: no link, empty title, non-web link.
        self.assertEqual(
            [i.title for i in items],
            ["Undated item", "Odd date item", "Complete item"],
        )
        self.assertIsNone(items[0].date)
        self.assertIsNone(items[1].date)  # unreadable date is not an error
        self.assertIsNotNone(items[2].date)

    def test_summary_is_cut_to_500_characters(self):
        words = " ".join(["word"] * 300)
        xml = (
            "<rss version='2.0'><channel><item><title>T</title>"
            "<link>https://example.com/a</link>"
            f"<description>&lt;p&gt;{words}&lt;/p&gt;</description>"
            "</item></channel></rss>"
        ).encode()
        summary = parse_feed(xml, "Feed")[0].summary
        self.assertLessEqual(len(summary), 500)
        self.assertTrue(summary.endswith("…"))
        self.assertNotIn("<", summary)

    def test_summary_of_exactly_500_characters_is_not_cut(self):
        self.assertEqual(clean_text("x" * 500, 500), "x" * 500)
        self.assertEqual(len(clean_text("x" * 501, 500)), 500)

    def test_clean_text_removes_tags_and_entities(self):
        self.assertEqual(
            clean_text("<p>One</p><p>Two &amp; <b>three</b></p>"), "One Two & three"
        )

    def test_not_a_feed(self):
        with self.assertRaises(FeedError) as ctx:
            parse_feed(b"<html><body>Hello</body></html>", "Feed")
        self.assertIn("not an RSS or Atom feed", str(ctx.exception))

    def test_malformed_xml(self):
        with self.assertRaises(FeedError) as ctx:
            parse_feed(feed_bytes("malformed.xml"), "Feed")
        self.assertIn("not valid XML", str(ctx.exception))

    def test_doctype_is_rejected(self):
        with self.assertRaises(FeedError) as ctx:
            parse_feed(feed_bytes("doctype_bomb.xml"), "Feed")
        self.assertIn("DOCTYPE", str(ctx.exception))


class DuplicateTests(NoNetworkTestCase):
    def test_same_page_looks_the_same(self):
        variants = [
            "https://example.com/news/alpha",
            "https://EXAMPLE.com/news/alpha/",
            "https://example.com/news/alpha?utm_source=feed&utm_medium=rss#top",
        ]
        self.assertEqual(len({normalize_link(v) for v in variants}), 1)

    def test_different_query_is_a_different_page(self):
        self.assertNotEqual(
            normalize_link("https://example.com/news/beta"),
            normalize_link("https://example.com/news/beta?page=2"),
        )

    def test_duplicates_across_and_inside_feeds(self):
        items = parse_feed(feed_bytes("rss_basic.xml"), "A") + parse_feed(
            feed_bytes("rss_overlap.xml"), "B"
        )
        titles = [i.title for i in dedupe(items)]
        # Alpha appears in both feeds, Zeta twice in one feed.
        self.assertEqual(titles.count("Alpha release announced"), 1)
        self.assertEqual(titles.count("Zeta report"), 1)
        self.assertNotIn("Zeta report (repeated in the same feed)", titles)
        # The first copy wins, so Alpha keeps source A.
        alpha = next(i for i in dedupe(items) if i.title.startswith("Alpha"))
        self.assertEqual(alpha.source, "A")
        # The page with a different query stays.
        self.assertIn("Beta notes, page two", titles)


class FilterTests(NoNetworkTestCase):
    def setUp(self):
        super().setUp()
        # As in a real run, duplicates are removed before the filters.
        self.items = dedupe(
            parse_feed(feed_bytes("rss_basic.xml"), "A")
            + parse_feed(feed_bytes("rss_overlap.xml"), "B")
        )

    def titles(self, include=(), exclude=()):
        return [i.title for i in apply_filters(self.items, include, exclude)]

    def test_no_filters_keep_everything(self):
        self.assertEqual(len(self.titles()), len(self.items))

    def test_include_ignores_letter_case(self):
        self.assertIn("Gamma update", self.titles(include=("GAMMA",)))
        self.assertEqual(len(self.titles(include=("GAMMA",))), 1)

    def test_include_searches_the_summary(self):
        # "best" is only in the summary of the Alpha item.
        self.assertEqual(self.titles(include=("best",)), ["Alpha release announced"])

    def test_exclude_beats_include(self):
        titles = self.titles(include=("alpha",), exclude=("sponsored",))
        self.assertNotIn("Sponsored post about alpha", titles)
        self.assertIn("Alpha release announced", titles)

    def test_exclude_searches_the_summary(self):
        self.assertNotIn("Alpha release announced", self.titles(exclude=("best",)))

    def test_item_without_summary_stays_when_no_word_matches_exclude(self):
        self.assertIn("Gamma update", self.titles(exclude=("best",)))


class CollectTests(NoNetworkTestCase):
    URLS = [
        "https://example.com/feeds/one",
        "https://example.com/feeds/two",
        "https://example.com/feeds/three",
    ]
    FILES = {
        URLS[0]: "rss_basic.xml",
        URLS[1]: "atom_basic.xml",
        URLS[2]: "rss_overlap.xml",
    }

    def run_collect(self, files=None, **config_args):
        warnings: list[str] = []
        config = make_config(self.URLS, **config_args)
        items = collect(
            config, fetch=fake_fetch(files or self.FILES), warn=warnings.append
        )
        return items, warnings

    def test_newest_first_across_all_feeds_and_limit(self):
        items, warnings = self.run_collect(max_per_run=3)
        self.assertEqual(warnings, [])
        self.assertEqual(
            [i.title for i in items],
            ["Delta feature", "Zeta report", "Gamma update"],
        )

    def test_limit_is_never_exceeded(self):
        for limit in (1, 2, 5):
            with self.subTest(limit=limit):
                items, _ = self.run_collect(max_per_run=limit)
                self.assertEqual(len(items), limit)

    def test_fewer_items_than_the_limit(self):
        items, _ = self.run_collect(max_per_run=100)
        # 3 + 2 + 5 items, minus Alpha repeated and the second Zeta.
        self.assertEqual(len(items), 8)

    def test_filters_are_applied(self):
        items, _ = self.run_collect(include=("alpha",), exclude=("sponsored",))
        self.assertEqual([i.title for i in items], ["Alpha release announced"])

    def test_items_without_date_go_last(self):
        files = {self.URLS[0]: "rss_basic.xml", self.URLS[1]: "rss_incomplete.xml"}
        config = make_config(self.URLS[:2])
        items = collect(config, fetch=fake_fetch(files), warn=lambda m: None)
        self.assertEqual(items[0].title, "Complete item")
        self.assertEqual(
            [i.title for i in items[-2:]], ["Undated item", "Odd date item"]
        )

    def test_one_broken_feed_does_not_stop_the_others(self):
        files = dict(self.FILES)
        files[self.URLS[1]] = "malformed.xml"
        files[self.URLS[2]] = FeedError("Cannot download the feed: timed out")
        items, warnings = self.run_collect(files=files)
        self.assertEqual(len(items), 3)  # only the first feed survived
        self.assertEqual(len(warnings), 2)
        self.assertIn("Feed 2", warnings[0])
        self.assertIn("Feed 3", warnings[1])
        self.assertIn("timed out", warnings[1])

    def test_seen_items_are_skipped_before_the_limit(self):
        config = make_config(self.URLS, max_per_run=3)
        result = collect_all(
            config,
            fetch=fake_fetch(self.FILES),
            warn=lambda m: None,
            is_seen=lambda link: link.endswith(("/delta", "/zeta")),
        )
        # The two newest items are known, so the limit is filled with older ones.
        self.assertEqual(
            [i.title for i in result.items],
            ["Gamma update", "Epsilon fix", "Alpha release announced"],
        )

    def test_feed_links_list_everything_in_the_feeds(self):
        config = make_config(self.URLS, max_per_run=1)
        result = collect_all(
            config, fetch=fake_fetch(self.FILES), warn=lambda m: None
        )
        self.assertEqual(len(result.items), 1)
        # 8 different pages, however small the limit is.
        self.assertEqual(len(result.feed_links), 8)


class FetchTests(NoNetworkTestCase):
    def test_only_http_and_https_are_accepted(self):
        with mock.patch.object(collector, "_opener") as opener:
            for url in ("file:///etc/passwd", "ftp://example.com/feed", "feed.xml"):
                with self.subTest(url=url):
                    with self.assertRaises(FeedError) as ctx:
                        fetch_feed(url)
                    self.assertIn("http", str(ctx.exception))
            opener.open.assert_not_called()

    def test_returns_the_bytes(self):
        with mock.patch.object(collector, "_opener") as opener:
            response = opener.open.return_value.__enter__.return_value
            response.read.return_value = b"<rss/>"
            self.assertEqual(fetch_feed("https://example.com/f"), b"<rss/>")

    def test_too_large_feed_is_refused(self):
        with mock.patch.object(collector, "_opener") as opener:
            response = opener.open.return_value.__enter__.return_value
            response.read.return_value = b"x" * (collector.MAX_FEED_BYTES + 1)
            with self.assertRaises(FeedError) as ctx:
                fetch_feed("https://example.com/f")
        self.assertIn("larger", str(ctx.exception))

    def test_network_error_becomes_a_clear_message(self):
        with mock.patch.object(collector, "_opener") as opener:
            opener.open.side_effect = URLError("name not resolved")
            with self.assertRaises(FeedError) as ctx:
                fetch_feed("https://example.com/f")
        self.assertIn("name not resolved", str(ctx.exception))

    def test_redirect_to_a_non_web_link_is_refused(self):
        handler = collector._HttpOnlyRedirects()
        request = Request("https://example.com/f")
        with self.assertRaises(FeedError):
            handler.redirect_request(
                request, None, 302, "Found", {}, "file:///etc/passwd"
            )


def http_error(code):
    return HTTPError("https://example.com/f", code, "server text", {}, None)


class RetryTests(NoNetworkTestCase):
    """The pauses and the clock are fake, so no test really waits."""

    def setUp(self):
        super().setUp()
        self.now = 0.0
        self.pauses: list[float] = []
        self.log: list[str] = []
        patcher = mock.patch.object(collector, "_opener")
        self.opener = patcher.start()
        self.addCleanup(patcher.stop)

    def answers(self, *values):
        """What each attempt gets: bytes of a feed, or an exception."""
        effects = []
        for value in values:
            if isinstance(value, bytes):
                response = mock.MagicMock()
                response.__enter__.return_value.read.return_value = value
                effects.append(response)
            else:
                effects.append(value)
        self.opener.open.side_effect = effects

    def sleep(self, seconds):
        self.pauses.append(seconds)
        self.now += seconds

    def run_fetch(self, fetch=fetch_feed):
        return fetch_with_retries(
            "https://example.com/f",
            "Feed One",
            fetch,
            log=self.log.append,
            sleep=self.sleep,
            clock=lambda: self.now,
        )

    def test_success_on_the_second_attempt(self):
        self.answers(URLError(TimeoutError("timed out")), b"<rss/>")
        self.assertEqual(self.run_fetch(), b"<rss/>")
        self.assertEqual(self.pauses, [3])
        self.assertEqual(len(self.log), 1)
        self.assertIn("Feed One", self.log[0])
        self.assertIn("timed out", self.log[0])

    def test_success_on_the_third_attempt(self):
        self.answers(TimeoutError("timed out"), ConnectionResetError("reset"), b"ok")
        self.assertEqual(self.run_fetch(), b"ok")
        self.assertEqual(self.pauses, [3, 8])
        self.assertEqual(len(self.log), 2)

    def test_gives_up_after_three_attempts(self):
        self.answers(*[http_error(503)] * 3)
        with self.assertRaises(FeedError) as ctx:
            self.run_fetch()
        self.assertIn("HTTP 503", str(ctx.exception))
        self.assertEqual(self.opener.open.call_count, 3)
        self.assertEqual(self.pauses, [3, 8])

    def test_client_errors_are_not_retried(self):
        for code in (403, 404):
            with self.subTest(code=code):
                self.opener.open.reset_mock()
                self.answers(http_error(code))
                with self.assertRaises(FeedError):
                    self.run_fetch()
                self.assertEqual(self.opener.open.call_count, 1)
        self.assertEqual((self.pauses, self.log), ([], []))

    def test_too_many_requests_is_retried(self):
        self.answers(http_error(429), b"ok")
        self.assertEqual(self.run_fetch(), b"ok")
        self.assertEqual(self.pauses, [3])
        self.assertNotIn("server text", self.log[0])

    def test_which_other_failures_are_retried(self):
        cases = [
            (URLError(ConnectionRefusedError("refused")), True),
            (URLError(socket.gaierror(11001, "getaddrinfo failed")), True),
            (IncompleteRead(b"server text"), True),
            (URLError(ssl.SSLCertVerificationError("bad certificate")), False),
            (URLError("unknown url type"), False),
            (ValueError("bad value"), False),
        ]
        for error, transient in cases:
            with self.subTest(error=error):
                self.answers(error)
                with self.assertRaises(FeedError) as ctx:
                    fetch_feed("https://example.com/f")
                self.assertEqual(ctx.exception.transient, transient)
                self.assertNotIn("server text", str(ctx.exception))

    def test_total_time_limit_stops_the_retries(self):
        def slow_fetch(url):
            self.now += 40
            raise FeedError("timed out", transient=True)

        with self.assertRaises(FeedError):
            self.run_fetch(slow_fetch)
        # A third attempt could end after 90 seconds, so there is none.
        self.assertEqual(self.pauses, [3])

    def test_worst_case_fits_the_limit(self):
        worst = collector.ATTEMPT_LIMIT_SECONDS * 3 + sum(
            collector.RETRY_PAUSES_SECONDS
        )
        self.assertLessEqual(worst, collector.SOURCE_LIMIT_SECONDS)

    def test_one_attempt_has_a_hard_time_limit(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def hang(*args, **kwargs):
            release.wait(5)
            raise TimeoutError("late")

        self.opener.open.side_effect = hang
        with mock.patch.object(collector, "ATTEMPT_LIMIT_SECONDS", 0.05):
            with self.assertRaises(FeedError) as ctx:
                fetch_feed("https://example.com/f")
        self.assertTrue(ctx.exception.transient)
        self.assertIn("timed out", str(ctx.exception))

    def test_retries_are_not_counted_as_failed_sources(self):
        config = make_config(["https://example.com/f"])
        self.answers(http_error(500), feed_bytes("rss_basic.xml"))
        warnings: list[str] = []
        with contextlib.redirect_stderr(io.StringIO()) as err:
            result = collect_all(config, warn=warnings.append, sleep=self.sleep)
        self.assertEqual(warnings, [])
        self.assertEqual(len(result.items), 3)
        self.assertEqual(len(err.getvalue().splitlines()), 1)

    def test_failed_source_is_skipped_with_a_warning(self):
        config = make_config(["https://example.com/f"])
        self.answers(*[TimeoutError("timed out")] * 3)
        warnings: list[str] = []
        with contextlib.redirect_stderr(io.StringIO()):
            result = collect_all(config, warn=warnings.append, sleep=self.sleep)
        self.assertEqual(result.items, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("skipped source 'Feed 1'", warnings[0])

    def test_article_texts_are_retried_too(self):
        config = parse_config(
            {
                "sources": [
                    {
                        "name": "Feed 1",
                        "url": "https://example.com/f",
                        "terms_url": "https://example.com/terms",
                        "rewrite_allowed": True,
                    }
                ],
                "max_per_run": 3,
                "style": "Short.",
                "model": "claude-haiku-5-5",
                "publisher": {"type": "telegram"},
            }
        )
        self.answers(http_error(502), feed_bytes("rss_basic.xml"))
        with contextlib.redirect_stderr(io.StringIO()):
            _, failed = full_texts(config, {("Feed 1", "x")}, sleep=self.sleep)
        self.assertEqual(failed, set())
        self.assertEqual(self.pauses, [3])


def switched(*flags, rewrite=False):
    """A config with one source per flag; None leaves the `enabled` line out."""
    sources = []
    for i, flag in enumerate(flags, start=1):
        source = {
            "name": f"Feed {i}",
            "url": f"https://news{i}.test/feed",
            "terms_url": "https://example.com/terms",
            "rewrite_allowed": rewrite,
        }
        if flag is not None:
            source["enabled"] = flag
        sources.append(source)
    return {
        "sources": sources,
        "max_per_run": 50,
        "style": "Short.",
        "model": "claude-haiku-5-5",
        "publisher": {"type": "telegram"},
    }


class EnabledTests(NoNetworkTestCase):
    def test_default_is_enabled(self):
        self.assertTrue(parse_config(switched(None)).sources[0].enabled)

    def test_false_is_kept(self):
        self.assertFalse(parse_config(switched(False)).sources[0].enabled)

    def test_other_types_are_reported(self):
        for value in ("yes", "false", 0, 1, []):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError) as ctx:
                    parse_config(switched(value))
                self.assertIn(
                    "sources[1] (Feed 1): 'enabled' must be true or false.",
                    str(ctx.exception),
                )

    def test_disabled_source_is_not_downloaded(self):
        fetch = mock.Mock(return_value=feed_bytes("rss_basic.xml"))
        lines: list[str] = []
        result = collect_all(
            parse_config(switched(False, True)), fetch=fetch, notice=lines.append
        )
        fetch.assert_called_once_with("https://news2.test/feed")
        self.assertEqual(lines, ["Source 'Feed 1' is disabled, skipped."])
        self.assertEqual({i.source for i in result.items}, {"Feed 2"})

    def test_article_texts_skip_a_disabled_source(self):
        fetch = mock.Mock(return_value=feed_bytes("rss_basic.xml"))
        lines: list[str] = []
        texts, failed = full_texts(
            parse_config(switched(False, True, rewrite=True)),
            {("Feed 1", "a"), ("Feed 2", "b")},
            fetch=fetch,
            notice=lines.append,
        )
        fetch.assert_called_once_with("https://news2.test/feed")
        self.assertEqual(lines, ["Source 'Feed 1' is disabled, skipped."])
        self.assertEqual(failed, set())

    def run_cli(self, data, *args, state_text=None):
        """Run the command line on a temporary config. Returns what happened."""
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "config.yaml"
            config.write_text(yaml.safe_dump(data), encoding="utf-8")
            state = Path(folder) / "state.json"
            if state_text is not None:
                state.write_text(state_text, encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["--config", str(config), "--state", str(state), *args])
            after = state.read_text(encoding="utf-8") if state.exists() else None
            files = sorted(p.name for p in Path(folder).iterdir())
        return code, out.getvalue(), err.getvalue(), after, files

    def test_all_disabled_collects_nothing_and_keeps_the_state(self):
        # Also a damaged state file is left exactly as it is.
        for text in (None, "not json"):
            with self.subTest(state=text):
                code, out, err, after, files = self.run_cli(
                    switched(False, False), "--collect", state_text=text
                )
                self.assertEqual(code, 0)
                self.assertIn("All sources are disabled; nothing to collect.", out)
                self.assertEqual(out.count("is disabled, skipped."), 2)
                self.assertEqual(err, "")
                self.assertEqual(after, text)
                self.assertEqual(len(files), 1 if text is None else 2)

    def test_check_config_passes_with_a_warning_when_all_are_disabled(self):
        code, out, err, _, _ = self.run_cli(switched(False), "--check-config")
        self.assertEqual(code, 0)
        self.assertIn("fit for the scheduled run", out)
        self.assertIn("all sources are disabled", err)

    def test_check_config_reports_a_wrong_type(self):
        code, _, err, _, _ = self.run_cli(switched("yes"), "--check-config")
        self.assertEqual(code, 1)
        self.assertIn("'enabled' must be true or false.", err)

    def test_fails_when_every_enabled_source_fails(self):
        def all_fail(config, warn, **kwargs):
            warn("skipped source 'Feed 2': timed out")
            return CollectResult([], [])

        with mock.patch.object(cli, "collect_all", side_effect=all_fail):
            code, _, err, after, _ = self.run_cli(switched(False, True), "--collect")
        self.assertEqual(code, 1)
        self.assertIn("no source could be read", err)
        self.assertIsNone(after)


class OutputTests(NoNetworkTestCase):
    def test_format_items(self):
        items = [
            Item("With date", "https://example.com/a", datetime(2025, 6, 2, 10, 0, tzinfo=UTC), "S"),
            Item("No date", "https://example.com/b", None, "S"),
        ]
        text = format_items(items)
        self.assertIn("Collected: 2 items", text)
        self.assertIn("2025-06-02 10:00 | S | With date", text)
        self.assertIn("no date | S | No date", text)
        self.assertIn("https://example.com/b", text)

    def run_cli(self, collect_side_effect):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "collect_all", side_effect=collect_side_effect):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                # --dry-run: these tests must never write a state file.
                code = cli.main(
                    ["--config", str(FIXTURE_CONFIG), "--collect", "--dry-run"]
                )
        return code, out.getvalue(), err.getvalue()

    def test_cli_collect_prints_items(self):
        items = [Item("Hello", "https://example.com/h", None, "S")]
        code, out, _ = self.run_cli(
            lambda config, **kwargs: CollectResult(items, [i.link for i in items])
        )
        self.assertEqual(code, 0)
        self.assertIn("Collected: 1 items", out)
        self.assertIn("https://example.com/h", out)

    def test_cli_fails_when_no_source_can_be_read(self):
        def all_fail(config, warn, **kwargs):
            for source in config.sources:
                warn(f"skipped source '{source.name}': timed out")
            return CollectResult([], [])

        code, out, err = self.run_cli(all_fail)
        self.assertEqual(code, 1)
        self.assertIn("no source could be read", err)
        self.assertNotIn("Traceback", err)

    def test_cli_without_flag_does_not_collect(self):
        out = io.StringIO()
        with mock.patch.object(cli, "collect_all") as fake:
            with contextlib.redirect_stdout(out):
                code = cli.main(["--config", str(FIXTURE_CONFIG)])
        self.assertEqual(code, 0)
        fake.assert_not_called()
        self.assertIn("Sources: 2", out.getvalue())


class ConfigStillWorksTests(NoNetworkTestCase):
    def test_fixture_config_loads(self):
        self.assertEqual(len(load_config(FIXTURE_CONFIG).sources), 2)


if __name__ == "__main__":
    unittest.main()
