"""Collect news items from RSS and Atom feeds.

Pipeline: download -> parse -> remove duplicates -> filter by words ->
newest first -> keep at most max_per_run.

Only fetch_feed touches the network. Everything else works on bytes and
plain objects, so tests run with saved sample feeds and no internet.
"""

from __future__ import annotations

import re
import socket
import ssl
import sys
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from http.client import HTTPException, InvalidURL
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.parsers import expat

from .article import article_text
from .config import Config

FETCH_TIMEOUT_SECONDS = 20  # longest silence while connecting or reading
ATTEMPT_LIMIT_SECONDS = 25  # longest one download attempt, start to end
RETRY_PAUSES_SECONDS = (3, 8)  # so at most 3 attempts
SOURCE_LIMIT_SECONDS = 90  # no retry that could end later than this
MAX_FEED_BYTES = 5 * 1024 * 1024
SUMMARY_MAX_CHARS = 500
USER_AGENT = "ai-news-automation-kit/0.1"
ALLOWED_SCHEMES = ("http", "https")


class FeedError(Exception):
    """One feed could not be downloaded or read. The message is for a human.

    `transient` is true when trying again soon may help.
    """

    def __init__(self, message: str, *, transient: bool = False):
        super().__init__(message)
        self.transient = transient


@dataclass(frozen=True)
class Item:
    title: str
    link: str
    date: datetime | None  # timezone-aware, UTC; None if the feed gave no date
    source: str
    summary: str = ""  # plain text, at most SUMMARY_MAX_CHARS characters
    full_text: str = ""  # article text from the feed; never saved to the state


# --------------------------------------------------------------------------
# Download
# --------------------------------------------------------------------------


class _HttpOnlyRedirects(HTTPRedirectHandler):
    """Refuse redirects to anything except http and https."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme not in ALLOWED_SCHEMES:
            raise FeedError("The feed redirects to a link that is not http or https.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = build_opener(_HttpOnlyRedirects)


def _is_connection_problem(reason: object) -> bool:
    """A timeout or a broken connection. A bad certificate will not fix itself."""
    return isinstance(reason, OSError) and not isinstance(
        reason, ssl.SSLCertVerificationError
    )


def _download(request: Request) -> bytes:
    """One attempt. Every failure becomes a FeedError."""
    try:
        with _opener.open(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
            return response.read(MAX_FEED_BYTES + 1)
    except FeedError:
        raise
    except HTTPError as exc:
        raise FeedError(
            f"Cannot download the feed: HTTP {exc.code}",
            transient=exc.code == 429 or 500 <= exc.code <= 599,
        ) from None
    except URLError as exc:
        reason = exc.reason
        if isinstance(reason, socket.gaierror):
            reason = f"the server name was not found ({reason.strerror})"
        raise FeedError(
            f"Cannot download the feed: {reason}",
            transient=_is_connection_problem(exc.reason),
        ) from None
    except InvalidURL as exc:
        raise FeedError(f"Cannot download the feed: {exc}") from None
    except HTTPException as exc:
        # The text of these errors can repeat what the server sent.
        raise FeedError(
            f"Cannot download the feed: the connection broke ({type(exc).__name__})",
            transient=True,
        ) from None
    except (OSError, ValueError) as exc:
        raise FeedError(
            f"Cannot download the feed: {exc}",
            transient=_is_connection_problem(exc),
        ) from None


def fetch_feed(url: str) -> bytes:
    """Download one feed, one attempt. Accepts only http and https links."""
    if urlsplit(url).scheme not in ALLOWED_SCHEMES:
        raise FeedError("Only http and https links are allowed for feeds.")
    request = Request(url, headers={"User-Agent": USER_AGENT})

    # The socket timeout restarts with every piece of data, so a slow server
    # could hold the run for a long time. A separate thread gives a hard limit.
    outcome: list = []

    def work() -> None:
        try:
            outcome.append((_download(request), None))
        except BaseException as exc:  # handed over to the caller
            outcome.append((None, exc))

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(ATTEMPT_LIMIT_SECONDS)
    if not outcome:
        raise FeedError("Cannot download the feed: timed out", transient=True)
    data, error = outcome[0]
    if error is not None:
        raise error
    if len(data) > MAX_FEED_BYTES:
        raise FeedError(
            f"The feed is larger than {MAX_FEED_BYTES // (1024 * 1024)} MB; skipped."
        )
    return data


def disabled_message(source_name: str) -> str:
    return f"Source '{source_name}' is disabled, skipped."


def _log_to_stderr(message: str) -> None:
    print(message, file=sys.stderr)


def fetch_with_retries(
    url: str,
    source_name: str,
    fetch: Callable[[str], bytes] = fetch_feed,
    log: Callable[[str], None] = _log_to_stderr,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> bytes:
    """Download a feed, trying again after a temporary failure.

    Raises the FeedError of the last attempt.
    """
    started = clock()
    attempts = len(RETRY_PAUSES_SECONDS) + 1
    for attempt, pause in enumerate(RETRY_PAUSES_SECONDS, start=1):
        try:
            return fetch(url)
        except FeedError as exc:
            ends_by = clock() - started + pause + ATTEMPT_LIMIT_SECONDS
            if not exc.transient or ends_by > SOURCE_LIMIT_SECONDS:
                raise
            log(
                f"Retry for source '{source_name}': attempt {attempt} of "
                f"{attempts} failed ({exc}); waiting {pause} s."
            )
        sleep(pause)
    return fetch(url)


# --------------------------------------------------------------------------
# Parse
# --------------------------------------------------------------------------


def _reject_doctype(data: bytes) -> None:
    """Refuse documents with a DOCTYPE (a way to build huge hidden text).

    Real news feeds do not need one. The check uses the XML parser itself,
    so it works for every text encoding.
    """
    parser = expat.ParserCreate()

    def refuse(*_args):
        raise FeedError("The feed contains a DOCTYPE declaration, which is not allowed.")

    parser.StartDoctypeDeclHandler = refuse
    try:
        parser.Parse(data, True)
    except expat.ExpatError as exc:
        raise FeedError(f"The feed is not valid XML: {exc}") from None


def _local(tag: str) -> str:
    """Tag name without its namespace: '{ns}title' -> 'title'."""
    return tag.rsplit("}", 1)[-1]


def _child(element: ET.Element, *names: str) -> ET.Element | None:
    """First direct child whose local name is one of names (in order of names)."""
    for name in names:
        for child in element:
            if _local(child.tag) == name:
                return child
    return None


def _text(element: ET.Element | None) -> str:
    return "".join(element.itertext()) if element is not None else ""


_SCRIPT_RE = re.compile(r"(?is)<(script|style)\b.*?</\1\s*>")
_BLOCK_TAG_RE = re.compile(
    r"(?is)</?(p|br|div|li|ul|ol|h[1-6]|tr|td|table|blockquote)\b[^>]*>"
)
_TAG_RE = re.compile(r"(?s)<[^>]*>")
_SPACE_RE = re.compile(r"\s+")


def clean_text(value: str, max_chars: int | None = None) -> str:
    """Remove HTML tags and entities, collapse spaces, optionally cut the length."""
    text = _SCRIPT_RE.sub(" ", value)
    text = _BLOCK_TAG_RE.sub(" ", text)  # paragraphs and line breaks separate words
    text = _TAG_RE.sub("", text)  # inline tags (b, a, em) just disappear
    text = unescape(text)
    text = _SPACE_RE.sub(" ", text).strip()
    if max_chars is not None and len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text


def parse_date(value: str) -> datetime | None:
    """Parse an RSS (RFC 822) or Atom (ISO 8601) date into UTC. None if unreadable."""
    value = value.strip()
    if not value:
        return None
    parsed: datetime | None = None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _is_web_link(link: str) -> bool:
    parts = urlsplit(link)
    return parts.scheme in ALLOWED_SCHEMES and bool(parts.netloc)


def _atom_link(entry: ET.Element) -> str:
    """The page link of an Atom entry (rel missing or 'alternate')."""
    for child in entry:
        if _local(child.tag) != "link":
            continue
        if child.get("rel", "alternate") == "alternate":
            return (child.get("href") or "").strip()
    return ""


def _make_item(
    entry: ET.Element, source: str, *, atom: bool
) -> Item | None:
    title = clean_text(_text(_child(entry, "title")))
    if atom:
        link = _atom_link(entry)
        date_el = _child(entry, "published", "updated")
        summary_el = _child(entry, "summary", "content")
        full_el = None
    else:
        link = _text(_child(entry, "link")).strip()
        date_el = _child(entry, "pubDate", "date")
        summary_el = _child(entry, "description")
        full_el = _child(entry, "encoded")  # content:encoded
    # A post must have a title and a link to the original.
    if not title or not _is_web_link(link):
        return None
    return Item(
        title=title,
        link=link,
        date=parse_date(_text(date_el)),
        source=source,
        summary=clean_text(_text(summary_el), SUMMARY_MAX_CHARS),
        full_text=article_text(_text(full_el)),
    )


def parse_feed(data: bytes, source_name: str) -> list[Item]:
    """Turn the bytes of an RSS 2.0, RSS 1.0 or Atom feed into items."""
    _reject_doctype(data)
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise FeedError(f"The feed is not valid XML: {exc}") from None

    kind = _local(root.tag)
    if kind in ("rss", "RDF"):
        atom, entry_name = False, "item"
    elif kind == "feed":
        atom, entry_name = True, "entry"
    else:
        raise FeedError("The file is not an RSS or Atom feed.")

    items = []
    for element in root.iter():
        if _local(element.tag) == entry_name:
            item = _make_item(element, source_name, atom=atom)
            if item is not None:
                items.append(item)
    return items


# --------------------------------------------------------------------------
# Duplicates, filters, limit
# --------------------------------------------------------------------------

_TRACKING_PARAMS = ("utm_", "fbclid", "gclid")


def normalize_link(link: str) -> str:
    """A form of the link in which the same page always looks the same."""
    parts = urlsplit(link.strip())
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith(_TRACKING_PARAMS)
    ]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), path, urlencode(query), "")
    )


def dedupe(items: list[Item]) -> list[Item]:
    """Keep the first item for each page."""
    seen: set[str] = set()
    result = []
    for item in items:
        key = normalize_link(item.link)
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def apply_filters(
    items: list[Item], include: tuple[str, ...], exclude: tuple[str, ...]
) -> list[Item]:
    """Words are searched in the title and the summary, ignoring letter case.

    Empty include keeps everything. A word in exclude always wins.
    """
    include_words = [w.casefold() for w in include]
    exclude_words = [w.casefold() for w in exclude]
    result = []
    for item in items:
        text = f"{item.title} {item.summary}".casefold()
        if any(w in text for w in exclude_words):
            continue
        if include_words and not any(w in text for w in include_words):
            continue
        result.append(item)
    return result


def newest_first(items: list[Item]) -> list[Item]:
    """Newest first; items without a date go last. Equal dates keep their order."""
    return sorted(
        items,
        key=lambda i: (i.date is None, -i.date.timestamp() if i.date else 0.0),
    )


# --------------------------------------------------------------------------
# Whole run
# --------------------------------------------------------------------------


def _warn_to_stderr(message: str) -> None:
    print(f"Warning: {message}", file=sys.stderr)


@dataclass(frozen=True)
class CollectResult:
    items: list[Item]  # new items to work on: after skip, filters and the limit
    feed_links: list[str]  # links of everything the feeds list right now
    stale_links: tuple[str, ...] = ()  # unseen, but older than the age limit


def collect_all(
    config: Config,
    fetch: Callable[[str], bytes] = fetch_feed,
    warn: Callable[[str], None] = _warn_to_stderr,
    is_seen: Callable[[str], bool] | None = None,
    oldest: datetime | None = None,
    sleep: Callable[[float], None] = time.sleep,
    notice: Callable[[str], None] = print,
) -> CollectResult:
    """Collect items from every source in the config.

    A feed that fails is reported through warn and skipped; the others go on.
    Items for which is_seen(link) is true are dropped before the limit is
    applied, so old items never use up the places of new ones. Items dated
    before `oldest` are set aside too; items without a date are kept.
    """
    found: list[Item] = []
    for source in config.sources:
        if not source.enabled:
            notice(disabled_message(source.name))
            continue
        try:
            data = fetch_with_retries(source.url, source.name, fetch, sleep=sleep)
            found.extend(parse_feed(data, source.name))
        except FeedError as exc:
            warn(f"skipped source '{source.name}': {exc}")
    found = dedupe(found)
    feed_links = [item.link for item in found]

    items = found
    if is_seen is not None:
        items = [item for item in items if not is_seen(item.link)]
    stale: tuple[str, ...] = ()
    if oldest is not None:
        stale = tuple(i.link for i in items if i.date is not None and i.date < oldest)
        items = [i for i in items if i.date is None or i.date >= oldest]
    items = apply_filters(items, config.include, config.exclude)
    return CollectResult(
        newest_first(items)[: config.max_per_run], feed_links, stale
    )


def collect(
    config: Config,
    fetch: Callable[[str], bytes] = fetch_feed,
    warn: Callable[[str], None] = _warn_to_stderr,
) -> list[Item]:
    """Like collect_all, but returns only the items (no memory of the past)."""
    return collect_all(config, fetch, warn).items


def full_texts(
    config: Config,
    wanted: set[tuple[str, str]],
    fetch: Callable[[str], bytes] = fetch_feed,
    warn: Callable[[str], None] = _warn_to_stderr,
    sleep: Callable[[float], None] = time.sleep,
    notice: Callable[[str], None] = print,
) -> tuple[dict[tuple[str, str], str], set[str]]:
    """Download article texts again, for entries that are about to be drafted.

    `wanted` holds (source name, normalized link). Only sources with
    rewrite_allowed are read. Returns the texts and the names of the sources
    that could not be downloaded.
    """
    texts: dict[tuple[str, str], str] = {}
    failed: set[str] = set()
    names = {name for name, _ in wanted}
    for source in config.sources:
        if not source.rewrite_allowed or source.name not in names:
            continue
        if not source.enabled:
            notice(disabled_message(source.name))
            continue
        try:
            data = fetch_with_retries(source.url, source.name, fetch, sleep=sleep)
            items = parse_feed(data, source.name)
        except FeedError as exc:
            warn(f"no article text from '{source.name}': {exc}")
            failed.add(source.name)
            continue
        for item in items:
            key = (source.name, normalize_link(item.link))
            if key in wanted and item.full_text:
                texts[key] = item.full_text
    return texts, failed


def format_items(items: list[Item]) -> str:
    """Plain-text list for the command line."""
    lines = [f"Collected: {len(items)} items"]
    for item in items:
        when = item.date.strftime("%Y-%m-%d %H:%M") if item.date else "no date"
        lines.append(f"- {when} | {item.source} | {item.title}")
        lines.append(f"  {item.link}")
    return "\n".join(lines)
