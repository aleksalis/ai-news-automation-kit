"""One approval pass: read button presses, then send drafts that need a decision.

Safe to run again at any moment:

- Decisions and the new Telegram offset are saved together, in one write.
  Telegram forgets an update only when a later run asks from the saved offset,
  so if saving fails, the same presses arrive again.
- Presses are answered and buttons are changed only after the save.
- A press counts only on the message that the entry remembers.
- Within one batch the last press wins (by update_id). A saved decision stays.

Only the approval chat may press: both the chat and the user must match it.
Nothing about other people is stored or printed.
"""

from __future__ import annotations

import html
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable

from .drafter import shorten, text_length
from .messages import TEXTS
from .state import State, format_time, parse_time
from .telegram import (
    CHAT_PROBLEM,
    MAX_UNKNOWN_REFUSALS,
    POST_PROBLEM,
    TelegramBot,
    TelegramError,
)

# Telegram keeps a press for 24 hours. After a longer break in reading, presses
# may be lost, so drafts still waiting for a decision are sent again.
PRESS_LIFETIME = timedelta(hours=24)
# After a week without updates Telegram picks the next update_id at random, so
# an old offset could skip it. Earlier than that, the offset is not used.
OFFSET_LIFETIME = timedelta(days=6)
MESSAGE_MAX_CHARS = 4096  # sendMessage limit, counted before HTML escaping

APPROVE, REJECT, DECIDED = "a", "r", "x"  # the first part of the button data
_STATUS = {APPROVE: "approved", REJECT: "rejected"}
# Why a button press did not count, in the order the log line shows them.
DROP_REASONS = (
    "wrong chat",  # the user or the chat is not the approval chat
    "unreadable",  # a needed field is missing or has a wrong type
    "unknown entry",  # not in the queue
    "already decided",  # the entry is no longer pending
    "other message",  # not the message that the entry remembers
    "unknown button",
)


@dataclass
class ApprovalSummary:
    approved: int = 0
    rejected: int = 0
    sent: int = 0
    resent: int = 0  # drafts marked to be sent again
    error: str | None = None  # a failed request that ended the sending
    # Counts for the log; they never hold anything about a press or a post.
    updates: int = 0  # received from Telegram
    presses: int = 0  # of them button presses
    matched: int = 0  # presses that fit a pending entry, repeated ones included
    dropped: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(DROP_REASONS, 0)
    )

    def press_line(self) -> str:
        reasons = ", ".join(f"{name} {count}" for name, count in self.dropped.items())
        return (
            f"Presses: {self.updates} updates received, {self.presses} button "
            f"presses, {self.matched} matched, {sum(self.dropped.values())} "
            f"dropped ({reasons})"
        )


@dataclass(frozen=True)
class _Press:
    callback_id: str
    action: str
    entry_id: str
    message_id: int


def fact_lines(entry: dict, texts: dict[str, str]) -> str:
    """The result of the fact check, one or two lines; empty if there is none.

    Anything unexpected in the saved record gives no line, never an error.
    """
    record = entry.get("fact_check")
    if not isinstance(record, dict):
        return ""
    summary_only = record.get("summary_only") is True
    verdict = record.get("verdict")
    total, unconfirmed = record.get("claims"), record.get("unconfirmed")
    problems = record.get("problems")
    if verdict == "unavailable":
        return texts["fact_unavailable"]
    if not isinstance(total, int):
        return ""
    if verdict == "ok":
        where = texts["fact_in_text" if summary_only else "fact_in_article"]
        line = texts["fact_ok"].format(total=total, where=where)
    elif verdict == "doubt" and isinstance(problems, list):
        line = texts["fact_doubt"].format(
            total=total,
            unconfirmed=unconfirmed,
            problems="; ".join(str(p) for p in problems),
        )
    else:
        return ""
    if summary_only:
        line += "\n" + texts["fact_summary_only"]
    return line


def build_card(entry: dict, texts: dict[str, str]) -> str | None:
    """The approval message as plain text, or None if the draft alone is too long.

    The draft (which holds the link) is never cut and the message is never
    split: only the description from the feed is shortened. The fact check and
    the note are left out if they do not fit.
    """
    draft = entry["draft"]
    if text_length(draft) > MESSAGE_MAX_CHARS:
        return None
    check = fact_lines(entry, texts)
    if check and text_length(draft + "\n\n" + check) <= MESSAGE_MAX_CHARS:
        draft += "\n\n" + check
    note = ""
    if entry.get("draft_from_full_text"):
        note = "\n\n" + texts["full_text_note"]
        if text_length(draft + note) > MESSAGE_MAX_CHARS:
            note = ""
    description = entry.get("summary", "")
    if description:
        header = "\n\n" + texts["description_header"] + "\n"
        room = MESSAGE_MAX_CHARS - text_length(draft + header + note)
        description = shorten(description, room) if room > 0 else ""
        if description:
            return draft + header + description + note
    return draft + note


def _escape(text: str) -> str:
    """For parse_mode HTML: only &, < and > are special. No tags are used."""
    return html.escape(text, quote=False)


def _read_press(update: dict, chat_id: int) -> _Press | str:
    """A button press by the approval chat's owner, or why it is not one."""
    try:
        query = update["callback_query"]
        message = query["message"]
        if query["from"]["id"] != chat_id or message["chat"]["id"] != chat_id:
            return "wrong chat"
        action, _, entry_id = str(query.get("data", "")).partition(":")
        return _Press(str(query["id"]), action, entry_id, int(message["message_id"]))
    except (KeyError, TypeError, ValueError):
        return "unreadable"


def _quietly(call: Callable[[], None]) -> None:
    """For cosmetic requests. An answer to an old press can be refused; the
    decision is already saved, so nothing is lost."""
    try:
        call()
    except TelegramError:
        pass


def run_approval(
    state: State,
    language: str,
    bot: TelegramBot,
    chat_id: int,
    now: datetime,
    save: Callable[[], None],
    warn: Callable[[str], None],
) -> ApprovalSummary:
    """Change `state` and call `save` after every step that must not repeat.

    Raises TelegramError if the presses cannot be read (nothing was changed) and
    whatever `save` raises.
    """
    texts = TEXTS[language]
    summary = ApprovalSummary()

    offset = state.telegram_offset
    last = state.last_update_at
    if last is None or now - parse_time(last) > OFFSET_LIFETIME:
        offset = 0
    received = bot.get_updates(offset)
    summary.updates = len(received)
    updates = sorted(
        (
            u
            for u in received
            if isinstance(u, dict) and isinstance(u.get("update_id"), int)
        ),
        key=lambda u: u["update_id"],
    )
    presses = []
    for update in updates:
        if "callback_query" not in update:
            continue
        summary.presses += 1
        press = _read_press(update, chat_id)
        if isinstance(press, str):
            summary.dropped[press] += 1
        else:
            presses.append(press)

    # Decide. `answers` and `buttons` are carried out only after saving.
    entries = {entry["id"]: entry for entry in state.queue}

    def drop_reason(press: _Press) -> str | None:
        entry = entries.get(press.entry_id)
        if entry is None:
            return "unknown entry"
        if entry["status"] != "pending":
            return "already decided"
        if entry.get("message_id") != press.message_id:
            return "other message"
        if press.action not in _STATUS:
            return "unknown button"
        return None

    winners = {}  # entry id -> the last press that counts
    for press in presses:
        reason = drop_reason(press)
        if reason is None:
            summary.matched += 1
            winners[press.entry_id] = press
        else:
            summary.dropped[reason] += 1
    for entry_id, press in winners.items():
        entry = entries[entry_id]
        entry["status"] = _STATUS[press.action]
        entry["updated_at"] = format_time(now)
        if entry["status"] == "approved":
            summary.approved += 1
        else:
            summary.rejected += 1

    answers: list[tuple[str, str]] = []
    buttons: dict[int, list[tuple[str, str]]] = {}  # message id -> new buttons
    for press in presses:
        entry = entries.get(press.entry_id)
        text = ""  # nothing is said about an unknown entry
        if entry is None:
            if press.action in _STATUS:  # live buttons that can do nothing
                buttons[press.message_id] = []
        elif entry["status"] != "pending":
            # A post that is being or was published was approved.
            status = "rejected" if entry["status"] == "rejected" else "approved"
            if press.entry_id in winners:
                text = texts[f"{status}_answer"]
            else:
                text = texts["decided_answer"]
            if entry.get("message_id") == press.message_id:
                buttons[press.message_id] = [
                    (texts[f"{status}_button"], f"{DECIDED}:{entry['id']}")
                ]
        elif entry.get("message_id") != press.message_id:
            text = texts["outdated_answer"]
            buttons[press.message_id] = []
        answers.append((press.callback_id, text))

    read_before = state.updates_read_at
    if read_before and now - parse_time(read_before) > PRESS_LIFETIME:
        for entry in state.queue:
            if entry["status"] == "pending" and "message_id" in entry:
                buttons[entry.pop("message_id")] = []
                entry.pop("sent_at", None)
                summary.resent += 1

    state.updates_read_at = format_time(now)
    if updates:
        state.telegram_offset = updates[-1]["update_id"] + 1
        state.last_update_at = format_time(now)
    save()

    for callback_id, text in answers:
        _quietly(lambda: bot.answer_callback(callback_id, text))
    for message_id, row in buttons.items():
        _quietly(lambda: bot.set_buttons(chat_id, message_id, row))

    try:
        _send(state, texts, bot, chat_id, now, save, warn, summary)
    except TelegramError as exc:
        summary.error = str(exc)
    return summary


def _send(state, texts, bot, chat_id, now, save, warn, summary) -> None:
    if state.reset_notice:
        bot.send_message(chat_id, _escape(texts["state_reset_notice"]))
        state.reset_notice = False
        save()

    if state.lost_approved:
        bot.send_message(chat_id, _escape(_lost_notice(state.lost_approved, texts)))
        state.lost_approved = []
        save()

    unknown_refusals = 0
    for entry in state.queue:
        if not needs_card(entry):
            continue
        card = build_card(entry, texts)
        if card is None:
            warn(f"Draft {entry['id']} is too long for a Telegram message; not sent.")
            continue
        try:
            message_id = bot.send_message(
                chat_id,
                _escape(card),
                [
                    (texts["approve_button"], f"{APPROVE}:{entry['id']}"),
                    (texts["reject_button"], f"{REJECT}:{entry['id']}"),
                ],
            )
        except TelegramError as exc:
            # Only a 400 can be about this one message.
            if exc.status != 400 or exc.problem == CHAT_PROBLEM:
                raise
            if exc.problem == POST_PROBLEM:
                entry["card_refused"] = True  # it would fail every time
                unknown_refusals = 0
                save()
                warn(f"Draft {entry['id']} was refused, it is not sent again. {exc}")
                continue
            warn(f"Draft {entry['id']} was not sent. {exc}")
            unknown_refusals += 1
            if unknown_refusals >= MAX_UNKNOWN_REFUSALS:
                raise TelegramError(
                    "Two refusals in a row. Check TELEGRAM_APPROVAL_CHAT_ID.", 400
                )
            continue
        unknown_refusals = 0
        entry["message_id"] = message_id
        entry["sent_at"] = format_time(now)
        summary.sent += 1
        save()


def _lost_notice(lost: list[dict], texts: dict[str, str]) -> str:
    """One message for all lost posts; a very long list ends with a count."""
    lines = [texts["lost_approved_notice"]]
    for post in lost[:10]:
        lines.append(f"- {shorten(post['title'], 100)}\n  {post['link']}")
    if len(lost) > 10:
        lines.append(f"+ {len(lost) - 10}")
    return shorten("\n".join(lines), MESSAGE_MAX_CHARS)


def needs_card(entry: dict) -> bool:
    """Waiting for a decision, has a draft, and no message was sent for it."""
    return (
        entry["status"] == "pending"
        and bool(entry.get("draft"))
        and "message_id" not in entry
        and not entry.get("card_refused")
    )
