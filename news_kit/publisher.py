"""Publish approved posts to the Telegram channel, each one at most once.

Telegram cannot tell whether a message was already sent, so this module does:

- The entry is saved as "publishing" before the request and as "published" after
  a success.
- A refusal (status 4xx) means nothing was sent: the entry is "approved" again.
- Anything else (timeout, broken connection, server error, a crash, a failed
  save) leaves it "publishing". It is never sent again or removed by itself:
  the owner looks at the channel and runs --mark-published (the post is there)
  or --retry-publish (it is not).
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from .messages import TEXTS
from .state import State, format_time
from .telegram import (
    CHAT_PROBLEM,
    MAX_UNKNOWN_REFUSALS,
    POST_PROBLEM,
    TelegramBot,
    TelegramError,
)

PAUSE_SECONDS = 3.0  # between two posts

# "@name" of a public channel, or the numeric id of a channel (-100...).
_CHANNEL_RE = re.compile(r"@[A-Za-z][A-Za-z0-9_]{3,31}|-100[0-9]{1,20}")
_CHECK_CHANNEL = (
    "Check TELEGRAM_CHANNEL_ID and that the bot is an administrator of the "
    "channel with the right to post messages."
)


@dataclass
class PublishSummary:
    published: int = 0
    refused: int = 0  # posts marked as refused by Telegram
    unknown: int = 0  # sends of this run with an unknown outcome
    waiting: int = 0  # approved posts left for a later run
    error: str | None = None  # why the run stopped early


def is_channel_id(value: str) -> bool:
    return _CHANNEL_RE.fullmatch(value) is not None


def ready_to_publish(state: State) -> list[dict]:
    """Approved posts that Telegram has not refused, the oldest approval first."""
    ready = [
        e
        for e in state.queue
        if e["status"] == "approved" and e.get("draft") and not e.get("publish_refused")
    ]
    return sorted(ready, key=lambda e: e.get("updated_at") or e["added_at"])


def unknown_outcome_warning(entry: dict) -> str:
    return (
        f"Entry {entry['id']}: it is not known whether this post reached the "
        f"channel ({entry['link']}). Look at the channel and run one command "
        f"(with the same --state). The post is there: "
        f"python -m news_kit --mark-published {entry['id']} "
        f"It is not: python -m news_kit --retry-publish {entry['id']}"
    )


def retry_publish(state: State, entry_id: str, now: datetime) -> str | None:
    """Put a stuck or refused post back in line. Returns None if it is neither."""
    for entry in state.queue:
        if entry["id"] != entry_id:
            continue
        stuck = entry["status"] == "publishing"
        refused = entry["status"] == "approved" and entry.get("publish_refused")
        if not stuck and not refused:
            return None
        entry["status"] = "approved"
        entry["updated_at"] = format_time(now)  # so that it does not expire at once
        entry.pop("unknown_notified", None)
        entry.pop("publish_refused", None)
        return f"Entry {entry_id} will be sent by the next --publish."
    return None


def mark_published(state: State, entry_id: str, now: datetime) -> str | None:
    """The owner saw the stuck post in the channel. Returns None if the entry is
    not "publishing"."""
    for entry in state.queue:
        if entry["id"] != entry_id or entry["status"] != "publishing":
            continue
        entry["status"] = "published"
        entry["published_at"] = entry["updated_at"] = format_time(now)
        entry.pop("unknown_notified", None)
        return f"Entry {entry_id} is marked as published."
    return None


def run_publish(
    state: State,
    language: str,
    bot: TelegramBot,
    channel: str,
    approval_chat_id: int | None,
    limit: int,
    now: datetime,
    save: Callable[[], None],
    warn: Callable[[str], None],
    sleep: Callable[[float], None],
) -> PublishSummary:
    """Change `state` and call `save` before and after every send.

    Raises whatever `save` raises; nothing more is sent after that.
    """
    summary = PublishSummary()

    def report_unknown() -> None:
        """Warn about every stuck entry; tell the approval chat once."""
        for entry in state.queue:
            if entry["status"] != "publishing":
                continue
            warn(unknown_outcome_warning(entry))
            if entry.get("unknown_notified") or approval_chat_id is None:
                continue
            notice = TEXTS[language]["publish_unknown_notice"].format(
                id=entry["id"], link=entry["link"]
            )
            try:
                bot.send_message(approval_chat_id, html.escape(notice, quote=False))
            except TelegramError:
                continue  # tried again in the next run
            entry["unknown_notified"] = True
            save()

    ready = ready_to_publish(state)
    if ready:
        summary.error = _check_channel(bot, channel)
    if ready and summary.error is None:
        _send(ready[:limit], bot, channel, now, save, warn, sleep, summary)
    report_unknown()
    summary.waiting = len(ready_to_publish(state))
    return summary


def _describe(exc: TelegramError) -> str:
    """The general hint for 403 is about private chats, so it is left out."""
    return "Telegram refused with status 403." if exc.status == 403 else str(exc)


def _check_channel(bot: TelegramBot, channel: str) -> str | None:
    """Why nothing can be published, or None. No entry is touched."""
    try:
        if bot.get_chat(channel).get("type") != "channel":
            return "TELEGRAM_CHANNEL_ID is not a channel."
        member = bot.get_chat_member(channel, bot.get_me().get("id"))
    except TelegramError as exc:
        return f"The channel cannot be checked. {_describe(exc)} {_CHECK_CHANNEL}"
    status = member.get("status")
    if status == "creator" or (
        status == "administrator" and member.get("can_post_messages") is True
    ):
        return None
    return f"The bot may not post in the channel. {_CHECK_CHANNEL}"


def _send(entries, bot, channel, now, save, warn, sleep, summary) -> None:
    unknown_refusals = 0
    for index, entry in enumerate(entries):
        if index:
            sleep(PAUSE_SECONDS)
        approved_at = entry.get("updated_at")
        entry["status"] = "publishing"
        entry["updated_at"] = format_time(now)
        save()  # if this fails, nothing is sent
        try:
            bot.publish_message(channel, entry["draft"])
        except TelegramError as exc:
            if not exc.refused:
                summary.unknown += 1
                summary.error = str(exc)
                return
            entry["status"] = "approved"  # nothing was sent
            if approved_at:
                entry["updated_at"] = approved_at
            else:
                del entry["updated_at"]
            if exc.status == 400 and exc.problem == POST_PROBLEM:
                entry["publish_refused"] = True
                summary.refused += 1
                unknown_refusals = 0
                save()
                warn(
                    f"Entry {entry['id']}: Telegram refused this post (too long or "
                    f"unreadable), it is not sent again. {exc}"
                )
                continue
            save()
            if exc.status == 400 and exc.problem != CHAT_PROBLEM:
                unknown_refusals += 1
                warn(f"Entry {entry['id']} was not published. {exc}")
                if unknown_refusals < MAX_UNKNOWN_REFUSALS:
                    continue
                summary.error = f"Two refusals in a row. {_CHECK_CHANNEL}"
            elif exc.status == 429:
                wait = f" Wait {exc.retry_after} seconds." if exc.retry_after else ""
                summary.error = f"{exc}{wait}"
            else:
                summary.error = f"{_describe(exc)} {_CHECK_CHANNEL}"
            return
        unknown_refusals = 0
        entry["status"] = "published"
        entry["published_at"] = entry["updated_at"] = format_time(now)
        summary.published += 1
        try:
            save()
        except Exception:
            warn(
                f"Entry {entry['id']} WAS published, but this could not be saved. "
                "Do not run --retry-publish for it."
            )
            raise
