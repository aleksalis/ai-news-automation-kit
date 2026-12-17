"""Tests for state.json. Saved sample feeds, temporary folders: no network, no keys."""

from __future__ import annotations

import contextlib
import io
import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import tests  # noqa: F401  (blocks the network)
from news_kit import __main__ as cli
from news_kit import collector
from news_kit import state as st
from news_kit.collector import FeedError, Item
from news_kit.state import (
    State,
    StateError,
    add_to_queue,
    fingerprint,
    format_time,
    is_seen,
    load_state,
    prune_queue,
    prune_seen,
    record_run,
    save_state,
)

FEEDS = Path(__file__).resolve().parent / "fixtures" / "feeds"
UTC = timezone.utc
T0 = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)


def make_item(n, date=None):
    return Item(f"Title {n}", f"https://example.com/news/{n}", date, "Src", f"Text {n}")


def queue_entry(key, status="pending", added=T0, updated=None):
    entry = {
        "id": key,
        "link": f"https://example.com/{key}",
        "status": status,
        "added_at": format_time(added),
    }
    if updated is not None:
        entry["updated_at"] = format_time(updated)
    return entry


class TempDirTestCase(unittest.TestCase):
    """A fresh folder for each test, and no network."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "state.json"
        for target in ("socket.socket.connect", "socket.getaddrinfo"):
            patcher = mock.patch(
                target, side_effect=AssertionError("network used in a test")
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def load(self, **kwargs):
        warnings: list[str] = []
        state = load_state(self.path, warn=warnings.append, **kwargs)
        return state, warnings


class FingerprintTests(unittest.TestCase):
    def test_known_value(self):
        # SHA-256 of the link text, first 16 characters. Checked with two
        # independent tools (Python hashlib and .NET), so it cannot drift.
        self.assertEqual(
            fingerprint("https://example.com/news/alpha"), "34ce3e4d8fb14cf0"
        )

    def test_format(self):
        self.assertRegex(fingerprint("https://example.com/x"), r"^[0-9a-f]{16}$")

    def test_same_page_same_fingerprint(self):
        base = fingerprint("https://example.com/news/alpha")
        self.assertEqual(base, fingerprint("https://EXAMPLE.com/news/alpha/"))
        self.assertEqual(
            base, fingerprint("https://example.com/news/alpha?utm_source=x#top")
        )

    def test_different_pages_differ(self):
        self.assertNotEqual(
            fingerprint("https://example.com/news/alpha"),
            fingerprint("https://example.com/news/beta"),
        )


class ReadWriteTests(TempDirTestCase):
    def test_missing_file_is_an_empty_state_without_warning(self):
        state, warnings = self.load()
        self.assertEqual(state, State())
        self.assertEqual(warnings, [])
        self.assertFalse(self.path.exists())  # reading never creates the file

    def test_round_trip_keeps_everything(self):
        original = State(
            seen={"a1": format_time(T0)},
            queue=[dict(queue_entry("a1"), draft="Later tasks add fields like this")],
            telegram_offset=42,
        )
        save_state(self.path, original)
        state, warnings = self.load()
        self.assertEqual(state, original)
        self.assertEqual(warnings, [])

    def test_file_has_a_version_and_a_readable_layout(self):
        save_state(self.path, State(telegram_offset=7))
        raw = self.path.read_bytes().decode("utf-8")
        self.assertEqual(json.loads(raw)["version"], st.STATE_VERSION)
        self.assertEqual(st.STATE_VERSION, 2)
        self.assertTrue(raw.endswith("\n"))
        self.assertIn("\n  ", raw)  # indented
        self.assertNotIn("\r", raw)  # same bytes on Windows and Linux

    def test_no_temporary_file_is_left(self):
        save_state(self.path, State())
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["state.json"])

    def test_failed_write_keeps_the_old_file(self):
        save_state(self.path, State(telegram_offset=1))
        before = self.path.read_bytes()
        with mock.patch.object(st.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(StateError) as ctx:
                save_state(self.path, State(telegram_offset=2))
        self.assertIn("disk full", str(ctx.exception))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["state.json"])

    def test_save_creates_the_folder(self):
        nested = self.dir / "a" / "b" / "state.json"
        save_state(nested, State())
        self.assertTrue(nested.exists())


def good_data():
    return {
        "version": 1,
        "seen": {"a1": "2025-06-01T12:00:00Z"},
        "queue": [
            {
                "id": "a1",
                "link": "https://example.com/a",
                "status": "pending",
                "added_at": "2025-06-01T12:00:00Z",
            }
        ],
        "telegram_offset": 5,
    }


def changed(**changes):
    data = good_data()
    for key, value in changes.items():
        if value is None:
            del data[key]
        else:
            data[key] = value
    return json.dumps(data)


def queue_changed(**changes):
    data = good_data()
    data["queue"][0].update(changes)
    return json.dumps(data)


DAMAGED = {
    "cut off in the middle": '{"version": 1, "seen": {',
    "empty file": "",
    "only spaces": "   ",
    "list on top": "[]",
    "not text at all": b"\xff\xfe\x00\x01",
    "no version": changed(version=None),
    "version is text": changed(version="1"),
    "version is zero": changed(version=0),
    "version is true": changed(version=True),
    "seen is a list": changed(seen=[]),
    "seen has a bad time": changed(seen={"a1": "yesterday"}),
    "seen value is a number": changed(seen={"a1": 5}),
    "seen missing": changed(seen=None),
    "queue is a dict": changed(queue={}),
    "queue missing": changed(queue=None),
    "queue entry is not a block": changed(queue=["x"]),
    "queue entry without link": queue_changed(link=""),
    "queue entry with unknown status": queue_changed(status="done"),
    "queue entry with bad added_at": queue_changed(added_at="x"),
    "queue entry with bad updated_at": queue_changed(updated_at="x"),
    "offset is negative": changed(telegram_offset=-1),
    "offset is text": changed(telegram_offset="5"),
    "offset is true": changed(telegram_offset=True),
    "offset missing": changed(telegram_offset=None),
}


class DamagedFileTests(TempDirTestCase):
    def write(self, content):
        self.path.write_bytes(
            content.encode("utf-8") if isinstance(content, str) else content
        )

    def test_the_good_sample_is_accepted(self):
        self.write(json.dumps(good_data()))
        state, warnings = self.load()
        self.assertEqual(warnings, [])
        self.assertEqual(state.telegram_offset, 5)

    def test_damaged_file_is_recovered(self):
        for name, content in DAMAGED.items():
            with self.subTest(name):
                self.write(content)
                original = self.path.read_bytes()
                state, warnings = self.load()
                # The run goes on with an empty state and one clear warning.
                self.assertEqual(state, State(reset_notice=True))
                self.assertEqual(len(warnings), 1)
                self.assertIn("damaged", warnings[0])
                # The damaged file is kept for inspection under another name.
                copy = self.dir / "state.json.corrupt"
                self.assertEqual(copy.read_bytes(), original)
                self.assertFalse(self.path.exists())
                # A new, healthy file can be written and read.
                save_state(self.path, state)
                again, again_warnings = self.load()
                self.assertEqual((again, again_warnings), (State(reset_notice=True), []))
                self.path.unlink()
                copy.unlink()

    def test_only_one_copy_is_kept(self):
        self.write("first damage")
        self.load()
        self.write("second damage")
        self.load()
        self.assertEqual(
            sorted(p.name for p in self.dir.iterdir()), ["state.json.corrupt"]
        )
        self.assertEqual((self.dir / "state.json.corrupt").read_text(), "second damage")

    def test_without_backup_the_file_is_not_touched(self):
        self.write("garbage")
        state, warnings = self.load(backup=False)
        self.assertEqual(state, State(reset_notice=True))
        self.assertEqual(len(warnings), 1)
        self.assertEqual(self.path.read_text(), "garbage")
        self.assertFalse((self.dir / "state.json.corrupt").exists())

    def test_newer_version_stops_the_run_and_keeps_the_file(self):
        self.write(changed(version=st.STATE_VERSION + 1))
        before = self.path.read_bytes()
        with self.assertRaises(StateError) as ctx:
            self.load()
        self.assertIn("version 3", str(ctx.exception))
        self.assertIn("Update the program", str(ctx.exception))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual([p.name for p in self.dir.iterdir()], ["state.json"])


class QueueAndSeenTests(TempDirTestCase):
    def test_is_seen_ignores_tracking_parts_of_the_link(self):
        state = State(seen={fingerprint("https://example.com/news/a"): format_time(T0)})
        self.assertTrue(is_seen(state, "https://example.com/news/a/?utm_source=x#t"))
        self.assertFalse(is_seen(state, "https://example.com/news/b"))

    def test_add_to_queue_makes_pending_entries(self):
        state = State()
        dated = make_item(1, datetime(2025, 6, 4, 9, 0, tzinfo=UTC))
        add_to_queue(state, [dated, make_item(2)], T0)
        self.assertEqual(len(state.queue), 2)
        first = state.queue[0]
        self.assertEqual(first["status"], "pending")
        self.assertEqual(first["id"], fingerprint(dated.link))
        self.assertEqual(first["title"], "Title 1")
        self.assertEqual(first["date"], "2025-06-04T09:00:00Z")
        self.assertEqual(first["added_at"], format_time(T0))
        self.assertIsNone(state.queue[1]["date"])

    def test_add_to_queue_never_duplicates(self):
        state = State()
        add_to_queue(state, [make_item(1), make_item(1)], T0)
        add_to_queue(state, [make_item(1)], T0 + DAY)
        self.assertEqual(len(state.queue), 1)

    def test_record_run_marks_new_items_seen_and_queues_them(self):
        state = State()
        items = [make_item(1), make_item(2)]
        record_run(state, [i.link for i in items], items, T0)
        self.assertTrue(all(is_seen(state, i.link) for i in items))
        self.assertEqual(len(state.queue), 2)
        self.assertEqual(state.seen[fingerprint(items[0].link)], format_time(T0))


class PruneSeenTests(unittest.TestCase):
    """Rule: a link is forgotten only after it has been absent from the feeds
    for 90 days. A link that a feed still lists is never forgotten."""

    def setUp(self):
        self.item = make_item("kept")
        self.key = fingerprint(self.item.link)

    def start(self):
        state = State()
        record_run(state, [self.item.link], [self.item], T0)
        # Take it out of the queue so only the "seen" rule is tested.
        state.queue.clear()
        return state

    def test_still_seen_after_100_days_while_the_feed_lists_it(self):
        state = self.start()
        for day in range(1, 101):
            now = T0 + day * DAY
            record_run(state, [self.item.link], [], now)
            self.assertTrue(is_seen(state, self.item.link), f"day {day}")
        # Its "last seen" time follows the feed, one update a day.
        self.assertEqual(state.seen[self.key], format_time(T0 + 100 * DAY))

    def test_forgotten_when_absent_from_the_feeds_for_100_days(self):
        state = self.start()
        for day in range(1, 101):
            record_run(state, [], [], T0 + day * DAY)
            if day == 90:
                self.assertTrue(is_seen(state, self.item.link), "exactly 90 days")
            if day == 91:
                self.assertFalse(is_seen(state, self.item.link), "91 days")
        self.assertFalse(is_seen(state, self.item.link))

    def test_a_long_gap_between_runs(self):
        # No run at all for 100 days. If the feed still lists the link, it is
        # refreshed before the cleanup, so it is kept. If not, it is dropped.
        listed = self.start()
        record_run(listed, [self.item.link], [], T0 + 100 * DAY)
        self.assertTrue(is_seen(listed, self.item.link))

        absent = self.start()
        record_run(absent, [], [], T0 + 100 * DAY)
        self.assertFalse(is_seen(absent, self.item.link))

    def test_last_seen_is_updated_at_most_once_a_day(self):
        state = self.start()
        record_run(state, [self.item.link], [], T0 + timedelta(hours=23))
        self.assertEqual(state.seen[self.key], format_time(T0))  # file unchanged
        record_run(state, [self.item.link], [], T0 + timedelta(hours=25))
        self.assertEqual(state.seen[self.key], format_time(T0 + timedelta(hours=25)))

    def test_a_link_not_in_the_feeds_is_not_refreshed(self):
        state = self.start()
        record_run(state, [], [], T0 + 10 * DAY)
        self.assertEqual(state.seen[self.key], format_time(T0))

    def test_at_most_2000_entries_the_most_recent_stay(self):
        now = T0 + 5 * DAY
        state = State(
            seen={f"k{i:04d}": format_time(T0 + timedelta(minutes=i)) for i in range(2500)}
        )
        prune_seen(state, now)
        self.assertEqual(len(state.seen), st.SEEN_MAX_ENTRIES)
        self.assertNotIn("k0000", state.seen)
        self.assertNotIn("k0499", state.seen)
        self.assertIn("k0500", state.seen)
        self.assertIn("k2499", state.seen)

    def test_entries_in_the_queue_are_never_forgotten(self):
        now = T0 + 5 * DAY
        state = State(
            seen={f"k{i:04d}": format_time(T0 + timedelta(minutes=i)) for i in range(2500)},
            queue=[queue_entry("k0000", added=now), queue_entry("k0001", added=now)],
        )
        prune_seen(state, now)
        self.assertIn("k0000", state.seen)
        self.assertIn("k0001", state.seen)
        self.assertEqual(len(state.seen), st.SEEN_MAX_ENTRIES)

    def test_old_entries_in_the_queue_are_kept_by_age_rule_too(self):
        now = T0 + 200 * DAY
        state = State(
            seen={"old": format_time(T0)}, queue=[queue_entry("old", added=now)]
        )
        prune_seen(state, now)
        self.assertIn("old", state.seen)

    def test_the_state_stays_bounded_over_a_long_time(self):
        state = State()
        counter = 0
        for day in range(100):
            items = [make_item(counter + n) for n in range(50)]
            counter += 50
            record_run(state, [i.link for i in items], items, T0 + day * DAY)
        # 5000 items were seen; far fewer are remembered.
        self.assertLessEqual(len(state.seen), st.SEEN_MAX_ENTRIES)
        # Pending entries older than a week were dropped from the queue.
        self.assertLessEqual(len(state.queue), 50 * (st.QUEUE_PENDING_MAX_AGE_DAYS + 1))


class PublishStatusTests(TempDirTestCase):
    def entry(self, status, **fields):
        return {
            "id": status,
            "link": "https://example.com/1",
            "status": status,
            "added_at": "2026-01-01T00:00:00Z",
            **fields,
        }

    def test_new_statuses_and_fields_round_trip(self):
        state = st.State(
            queue=[
                self.entry("publishing", unknown_notified=True),
                self.entry("published", published_at="2026-01-02T00:00:00Z"),
                self.entry("approved", publish_refused=True),
                self.entry("pending", card_refused=True),
            ]
        )
        st.save_state(self.path, state)
        self.assertEqual(st.load_state(self.path).queue, state.queue)

    def test_a_version_1_file_is_read(self):
        self.path.write_text(
            '{"version": 1, "seen": {}, "queue": [], "telegram_offset": 3}',
            encoding="utf-8",
        )
        self.assertEqual(st.load_state(self.path).telegram_offset, 3)

    def test_an_unknown_outcome_is_never_removed(self):
        state = st.State(queue=[self.entry("publishing"), self.entry("published")])
        st.prune_queue(state, st.parse_time("2027-01-01T00:00:00Z"))
        self.assertEqual([e["id"] for e in state.queue], ["publishing"])


class PruneQueueTests(unittest.TestCase):
    def kept(self, entries, now):
        state = State(queue=entries)
        prune_queue(state, now)
        return [entry["id"] for entry in state.queue]

    def test_pending_entries_expire_after_7_days(self):
        now = T0 + 20 * DAY
        entries = [
            queue_entry("six", added=now - 6 * DAY),
            queue_entry("seven", added=now - 7 * DAY),
            queue_entry("eight", added=now - 8 * DAY),
        ]
        self.assertEqual(self.kept(entries, now), ["six", "seven"])

    def test_decided_entries_expire_after_14_days(self):
        now = T0 + 40 * DAY
        entries = [
            queue_entry("a13", "approved", added=now - 13 * DAY),
            queue_entry("a15", "approved", added=now - 15 * DAY),
            queue_entry("r13", "rejected", added=now - 13 * DAY),
            queue_entry("r15", "rejected", added=now - 15 * DAY),
        ]
        self.assertEqual(self.kept(entries, now), ["a13", "r13"])

    def test_age_counts_from_the_last_change_when_there_is_one(self):
        now = T0 + 60 * DAY
        entries = [
            queue_entry("recent_decision", "approved", added=now - 30 * DAY, updated=now - 2 * DAY),
            queue_entry("old_decision", "approved", added=now - 30 * DAY, updated=now - 20 * DAY),
        ]
        self.assertEqual(self.kept(entries, now), ["recent_decision"])

    def test_the_numbers_are_constants(self):
        self.assertEqual(st.QUEUE_PENDING_MAX_AGE_DAYS, 7)
        self.assertEqual(st.QUEUE_DECIDED_MAX_AGE_DAYS, 14)
        self.assertEqual(st.SEEN_MAX_AGE_DAYS, 90)
        self.assertEqual(st.SEEN_MAX_ENTRIES, 2000)


# --------------------------------------------------------------------------
# Whole runs through the command line, with saved feeds
# --------------------------------------------------------------------------

EMPTY_FEED = b'<rss version="2.0"><channel><title>Empty</title></channel></rss>'


class RunTests(TempDirTestCase):
    CONFIG = """\
sources:
  - name: Sample One
    url: https://example.com/one.xml
    terms_url: https://example.com/one-terms
  - name: Sample Two
    url: https://example.com/two.xml
    terms_url: https://example.com/two-terms
  - name: Sample Three
    url: https://example.com/three.xml
    terms_url: https://example.com/three-terms
max_per_run: {limit}
max_age_days: 0
style: "Short."
model: claude-haiku-5-5
publisher:
  type: telegram
"""

    def setUp(self):
        super().setUp()
        self.feeds = {
            "https://example.com/one.xml": (FEEDS / "rss_basic.xml").read_bytes(),
            "https://example.com/two.xml": (FEEDS / "atom_basic.xml").read_bytes(),
            "https://example.com/three.xml": EMPTY_FEED,
        }

    def config(self, limit=10):
        path = self.dir / "config.yaml"
        path.write_text(self.CONFIG.format(limit=limit), encoding="utf-8")
        return path

    def fetch(self, url):
        value = self.feeds[url]
        if isinstance(value, Exception):
            raise value
        return value

    def run_cli(self, *extra, limit=10):
        real = collector.collect_all
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(
            cli,
            "collect_all",
            side_effect=lambda config, **kwargs: real(
                config, fetch=self.fetch, **kwargs
            ),
        ):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(
                    [
                        "--config", str(self.config(limit)),
                        "--state", str(self.path),
                        "--collect", *extra,
                    ]
                )
        return code, out.getvalue(), err.getvalue()

    def collected(self, out):
        return int(re.search(r"Collected: (\d+) items", out).group(1))

    def test_a_second_run_does_not_return_the_same_items(self):
        code, out, _ = self.run_cli()
        self.assertEqual((code, self.collected(out)), (0, 5))
        first_titles = re.findall(r"^- .* \| (.*)$", out, re.M)

        code, out, err = self.run_cli()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.collected(out), 0)
        for title in first_titles:
            self.assertNotIn(title, out)

    def test_a_new_item_is_returned_once(self):
        self.run_cli()
        # A third feed now lists three items that are really new
        # (the others in that file are copies of items already seen).
        self.feeds["https://example.com/three.xml"] = (
            FEEDS / "rss_overlap.xml"
        ).read_bytes()
        code, out, _ = self.run_cli()
        self.assertEqual(self.collected(out), 3)
        self.assertIn("Zeta report", out)
        self.assertIn("Beta notes, page two", out)
        self.assertIn("Sponsored post about alpha", out)
        self.assertNotIn("Alpha release announced", out)
        _, out, _ = self.run_cli()
        self.assertEqual(self.collected(out), 0)

    def test_items_cut_by_the_limit_come_back_in_the_next_run(self):
        counts = [self.collected(self.run_cli(limit=2)[1]) for _ in range(4)]
        self.assertEqual(counts, [2, 2, 1, 0])

    def test_the_run_fills_the_queue_and_the_state_file(self):
        self.run_cli()
        state, warnings = self.load()
        self.assertEqual(warnings, [])
        self.assertEqual(len(state.seen), 5)
        self.assertEqual(len(state.queue), 5)
        self.assertTrue(all(e["status"] == "pending" for e in state.queue))
        self.assertEqual(state.telegram_offset, 0)

    def test_state_file_holds_no_links_in_seen(self):
        self.run_cli()
        data = json.loads(self.path.read_text(encoding="utf-8"))
        for key in data["seen"]:
            self.assertRegex(key, r"^[0-9a-f]{16}$")

    def test_dry_run_does_not_touch_the_state(self):
        code, out, _ = self.run_cli("--dry-run")
        self.assertEqual((code, self.collected(out)), (0, 5))
        self.assertIn("dry run", out)
        self.assertFalse(self.path.exists())
        # So a real run afterwards still finds everything.
        self.assertEqual(self.collected(self.run_cli()[1]), 5)

    def test_dry_run_leaves_a_damaged_file_alone(self):
        self.path.write_text("garbage", encoding="utf-8")
        code, _, err = self.run_cli("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("damaged", err)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "garbage")
        self.assertFalse((self.dir / "state.json.corrupt").exists())

    def test_a_damaged_file_does_not_break_the_run(self):
        self.path.write_text('{"version": 1, "seen": {', encoding="utf-8")
        code, out, err = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual(self.collected(out), 5)
        self.assertIn("damaged", err)
        self.assertNotIn("Traceback", err)
        self.assertTrue((self.dir / "state.json.corrupt").exists())
        state, warnings = self.load()  # the recreated file is healthy
        self.assertEqual((len(state.seen), warnings), (5, []))

    def test_a_file_from_a_newer_version_stops_the_run(self):
        text = json.dumps({"version": 99, "seen": {}, "queue": [], "telegram_offset": 0})
        self.path.write_text(text, encoding="utf-8")
        code, out, err = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("State error", err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(self.path.read_text(encoding="utf-8"), text)

    def test_when_no_source_can_be_read_the_state_is_not_written(self):
        for url in self.feeds:
            self.feeds[url] = FeedError("Cannot download the feed: timed out")
        code, _, err = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("no source could be read", err)
        self.assertFalse(self.path.exists())

    def test_a_missing_file_is_a_normal_first_run(self):
        code, out, err = self.run_cli()
        self.assertIn("No state file yet", out)
        self.assertNotIn("Warning", err)


class DraftFieldTests(TempDirTestCase):
    """Fields added by --draft are optional but checked when present."""

    def write_entry(self, **extra):
        entry = {
            "id": "abc",
            "link": "https://example.com/a",
            "status": "pending",
            "added_at": "2026-01-05T10:00:00Z",
        }
        entry.update(extra)
        data = {
            "version": 1,
            "seen": {},
            "queue": [entry],
            "telegram_offset": 0,
        }
        self.path.write_text(json.dumps(data), encoding="utf-8")

    def test_entry_without_draft_fields_is_fine(self):
        self.write_entry()
        state, warnings = self.load()
        self.assertEqual(warnings, [])
        self.assertEqual(len(state.queue), 1)

    def test_entry_with_draft_fields_round_trips(self):
        self.write_entry(
            draft="Text", draft_mode="ai", drafted_at="2026-01-05T11:00:00Z"
        )
        state, warnings = self.load()
        self.assertEqual(warnings, [])
        save_state(self.path, state)
        again, _ = self.load()
        self.assertEqual(again.queue[0]["draft_mode"], "ai")

    def test_bad_draft_fields_count_as_damage(self):
        for extra in (
            {"draft": 5},
            {"draft_mode": "robot"},
            {"drafted_at": "yesterday"},
        ):
            with self.subTest(extra):
                self.write_entry(**extra)
                state, warnings = self.load()
                self.assertEqual(state, State(reset_notice=True))
                self.assertEqual(len(warnings), 1)
                self.assertIn("damaged", warnings[0])
                (self.dir / "state.json.corrupt").unlink()


if __name__ == "__main__":
    unittest.main()
