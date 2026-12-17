"""Read and write state.json: seen items, approval queue, Telegram offset.

The file is written through a temporary file and renamed, so a crash in the
middle of a write never leaves a half-written state.json.

The file never holds secrets. Links in "seen" are stored as short hashes, so
the file does not reveal which feeds are read.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from .collector import Item, normalize_link

STATE_VERSION = 2  # 2 added the publishing statuses; 1 is still read

# How long things are remembered. Changing these numbers is safe.
SEEN_MAX_AGE_DAYS = 90  # forget a link only after it was absent from the feeds this long
SEEN_MAX_ENTRIES = 2000  # keep at most this many (the most recently seen)
SEEN_REFRESH_INTERVAL = timedelta(days=1)  # update "last seen" at most this often
QUEUE_PENDING_MAX_AGE_DAYS = 7  # a draft nobody approved or rejected expires
QUEUE_DECIDED_MAX_AGE_DAYS = 14  # approved and rejected entries are kept a bit longer

# "publishing" is saved before a post is sent. An entry that stays so has an
# unknown outcome: it is never sent again or removed by the program itself.
STATUSES = ("pending", "approved", "rejected", "publishing", "published")
_FLAGS = ("draft_from_full_text", "publish_refused", "unknown_notified", "card_refused")
DRAFT_MODES = ("ai", "headline")  # who wrote the text of a draft
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


class StateError(Exception):
    """The state cannot be used or saved. The message is meant for a human."""


@dataclass
class State:
    seen: dict[str, str] = field(default_factory=dict)  # fingerprint -> last seen (UTC)
    queue: list[dict] = field(default_factory=list)
    telegram_offset: int = 0
    reset_notice: bool = False  # the state was recreated; the owner is not told yet
    updates_read_at: str | None = None  # last successful read of button presses
    last_update_at: str | None = None  # last time Telegram had anything new
    # Approved posts that expired unpublished; the owner is not told yet.
    lost_approved: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        data = {
            "version": STATE_VERSION,
            "seen": self.seen,
            "queue": self.queue,
            "telegram_offset": self.telegram_offset,
        }
        # Written only when set.
        for name in ("reset_notice", "updates_read_at", "last_update_at", "lost_approved"):
            if getattr(self, name):
                data[name] = getattr(self, name)
        return data


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def fingerprint(link: str) -> str:
    """Stable short id of a page: first 16 hex characters of SHA-256.

    hashlib is used on purpose: Python's built-in hash() changes between runs.
    """
    return hashlib.sha256(normalize_link(link).encode("utf-8")).hexdigest()[:16]


def format_time(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime(_TIME_FORMAT)


def parse_time(text: str) -> datetime:
    """Parse a time written by format_time. Raises ValueError otherwise."""
    return datetime.strptime(text, _TIME_FORMAT).replace(tzinfo=timezone.utc)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------


def _check_time(value: object, where: str) -> None:
    if not isinstance(value, str):
        raise ValueError(f"{where} must be a time")
    try:
        parse_time(value)
    except ValueError:
        raise ValueError(f"{where} is not a valid time") from None


def _validate(data: object) -> State:
    """Turn loaded JSON into State. Raises ValueError if the content is wrong."""
    if not isinstance(data, dict):
        raise ValueError("the file does not hold a set of settings")
    version = data.get("version")
    if not _is_int(version) or version < 1:
        raise ValueError("'version' is missing or is not a positive number")
    if version > STATE_VERSION:
        raise StateError(
            f"The state file has format version {version}, but this program "
            f"understands up to {STATE_VERSION}. Update the program. "
            "The file was not changed."
        )

    seen = data.get("seen")
    if not isinstance(seen, dict):
        raise ValueError("'seen' is missing or is not a list of links")
    for key, value in seen.items():
        if not isinstance(key, str) or not key:
            raise ValueError("'seen' has an empty key")
        _check_time(value, "a 'seen' entry")

    queue = data.get("queue")
    if not isinstance(queue, list):
        raise ValueError("'queue' is missing or is not a list")
    for entry in queue:
        if not isinstance(entry, dict):
            raise ValueError("a 'queue' entry is not a block of fields")
        for key in ("id", "link"):
            if not isinstance(entry.get(key), str) or not entry[key]:
                raise ValueError(f"a 'queue' entry has no '{key}'")
        if entry.get("status") not in STATUSES:
            raise ValueError("a 'queue' entry has an unknown status")
        _check_time(entry.get("added_at"), "'added_at' of a queue entry")
        if "updated_at" in entry:
            _check_time(entry["updated_at"], "'updated_at' of a queue entry")
        # Draft fields are optional: an entry has them after --draft.
        if "draft" in entry and not isinstance(entry["draft"], str):
            raise ValueError("'draft' of a queue entry is not text")
        if "draft_mode" in entry and entry["draft_mode"] not in DRAFT_MODES:
            raise ValueError("'draft_mode' of a queue entry is unknown")
        if "drafted_at" in entry:
            _check_time(entry["drafted_at"], "'drafted_at' of a queue entry")
        for name in _FLAGS:
            if not isinstance(entry.get(name, False), bool):
                raise ValueError(f"'{name}' of a queue entry is unknown")
        if "published_at" in entry:
            _check_time(entry["published_at"], "'published_at' of a queue entry")
        # Approval fields: set while a message with buttons is out.
        if "message_id" in entry and not _is_int(entry["message_id"]):
            raise ValueError("'message_id' of a queue entry is not a number")
        if "sent_at" in entry:
            _check_time(entry["sent_at"], "'sent_at' of a queue entry")

    reset_notice = data.get("reset_notice", False)
    if not isinstance(reset_notice, bool):
        raise ValueError("'reset_notice' must be true or false")
    for name in ("updates_read_at", "last_update_at"):
        if name in data:
            _check_time(data[name], f"'{name}'")

    lost = data.get("lost_approved", [])
    if not isinstance(lost, list) or not all(
        isinstance(e, dict)
        and isinstance(e.get("title"), str)
        and isinstance(e.get("link"), str)
        for e in lost
    ):
        raise ValueError("'lost_approved' is not a list of posts")

    offset = data.get("telegram_offset")
    if not _is_int(offset) or offset < 0:
        raise ValueError("'telegram_offset' must be a whole number, 0 or more")

    return State(
        seen=dict(seen),
        queue=list(queue),
        telegram_offset=offset,
        reset_notice=reset_notice,
        updates_read_at=data.get("updates_read_at"),
        last_update_at=data.get("last_update_at"),
        lost_approved=list(lost),
    )


def _default_warn(message: str) -> None:
    print(f"Warning: {message}", file=sys.stderr)


def load_state(
    path: str | Path,
    warn: Callable[[str], None] = _default_warn,
    backup: bool = True,
) -> State:
    """Read the state file.

    - No file: an empty state (normal on the first run).
    - Damaged file: a warning, a copy saved as <name>.corrupt (if backup is
      true), and an empty state. The run is not stopped.
    - File from a newer program version: StateError, the file is not touched.
    """
    path = Path(path)
    if not path.exists():
        return State()

    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise StateError(f"Cannot read the state file {path}: {exc}") from None
    except ValueError:
        reason = "it is not valid text"
    else:
        try:
            return _validate(json.loads(text))
        except json.JSONDecodeError:
            reason = "it is not valid JSON"
        except ValueError as exc:
            reason = str(exc)

    message = f"The state file {path} is damaged ({reason})."
    if backup:
        copy = path.with_name(path.name + ".corrupt")
        try:
            os.replace(path, copy)
            message += f" A copy was saved as {copy.name}."
        except OSError:
            message += " A copy could not be saved."
    message += " Starting with an empty state."
    warn(message)
    return State(reset_notice=True)


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------


def save_state(path: str | Path, state: State) -> None:
    """Write the state through a temporary file, then rename it into place."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    payload = (
        json.dumps(state.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except OSError as exc:
        with suppress(OSError):
            tmp.unlink()
        raise StateError(f"Cannot save the state file {path}: {exc}") from None


# --------------------------------------------------------------------------
# Using the state
# --------------------------------------------------------------------------


def is_seen(state: State, link: str) -> bool:
    return fingerprint(link) in state.seen


def add_to_queue(state: State, items: list[Item], now: datetime) -> None:
    """Add items as 'pending'. An item already in the queue is not added twice."""
    queued = {entry["id"] for entry in state.queue}
    for item in items:
        key = fingerprint(item.link)
        if key in queued:
            continue
        queued.add(key)
        state.queue.append(
            {
                "id": key,
                "title": item.title,
                "link": item.link,
                "date": format_time(item.date) if item.date else None,
                "source": item.source,
                "summary": item.summary,
                "status": "pending",
                "added_at": format_time(now),
            }
        )


def prune_queue(state: State, now: datetime) -> list[dict]:
    """Drop old entries: pending after 7 days, the others after 14.
    "publishing" entries are never dropped. Returns the dropped entries.

    A dropped approved post is also noted in state.lost_approved, so that the
    owner can be told about it.

    Age counts from 'updated_at' (set when the status changes), else 'added_at'.
    """

    def keep(entry: dict) -> bool:
        if entry["status"] == "publishing":
            return True
        changed = parse_time(entry.get("updated_at") or entry["added_at"])
        if entry["status"] == "pending":
            limit = timedelta(days=QUEUE_PENDING_MAX_AGE_DAYS)
        else:
            limit = timedelta(days=QUEUE_DECIDED_MAX_AGE_DAYS)
        return now - changed <= limit

    kept, dropped = [], []
    for entry in state.queue:
        (kept if keep(entry) else dropped).append(entry)
    state.queue = kept
    state.lost_approved += [
        {"title": entry.get("title", ""), "link": entry["link"]}
        for entry in dropped
        if entry["status"] == "approved"
    ]
    return dropped


def prune_seen(state: State, now: datetime) -> None:
    """Forget links that have been absent from the feeds for 90 days, and keep
    at most 2000. Links that are still in the queue are never forgotten."""
    protected = {entry["id"] for entry in state.queue}
    max_age = timedelta(days=SEEN_MAX_AGE_DAYS)

    kept = {
        key: last
        for key, last in state.seen.items()
        if key in protected or now - parse_time(last) <= max_age
    }
    removable = sorted(
        (key for key in kept if key not in protected),
        key=lambda key: (kept[key], key),  # oldest first; the key makes ties stable
    )
    excess = len(kept) - SEEN_MAX_ENTRIES
    for key in removable[: max(excess, 0)]:
        del kept[key]
    state.seen = kept


def prune(state: State, now: datetime) -> list[dict]:
    """Queue first: a pruned queue entry no longer protects its 'seen' record."""
    dropped = prune_queue(state, now)
    prune_seen(state, now)
    return dropped


def record_run(
    state: State,
    feed_links: list[str],
    new_items: list[Item],
    now: datetime,
    remember_links: list[str] | tuple[str, ...] = (),
) -> list[dict]:
    """Update the state after a collection run.

    - Known links that are in the feeds now get a fresh "last seen" time, at
      most once a day, so they are not forgotten while a feed still lists them.
    - New items are marked as seen and put into the queue.
    - `remember_links` are marked as seen without going into the queue.
    - Old records are removed. Returns the dropped queue entries.
    """
    for link in feed_links:
        key = fingerprint(link)
        last = state.seen.get(key)
        if last is not None and now - parse_time(last) >= SEEN_REFRESH_INTERVAL:
            state.seen[key] = format_time(now)
    for link in [*remember_links, *(item.link for item in new_items)]:
        state.seen[fingerprint(link)] = format_time(now)
    add_to_queue(state, new_items, now)
    return prune(state, now)
