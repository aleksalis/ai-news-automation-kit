"""--save-chat-id: put the owner's chat id into .env without showing it.

The id is taken from the /start message that the owner sent to the bot. Only a
private chat counts, and only if exactly one chat sent /start.
"""

from __future__ import annotations

from pathlib import Path

from .envfile import EnvFileError, set_env_value
from .messages import TEXTS
from .telegram import CHAT_ID_ENV, TelegramBot, TelegramError


def find_private_start_chats(updates: list) -> set[int]:
    """Ids of private chats that sent /start."""
    chats = set()
    for update in updates:
        try:
            message = update["message"]
            chat = message["chat"]
            command = message["text"].split()[0].partition("@")[0]
            if (
                command == "/start"
                and chat["type"] == "private"
                and message["from"]["id"] == chat["id"]
                and isinstance(chat["id"], int)
            ):
                chats.add(chat["id"])
        except (KeyError, TypeError, AttributeError, IndexError):
            continue
    return chats


def save_chat_id(bot: TelegramBot, env_file: Path, language: str) -> str:
    """Return a message for the console. It never holds the chat id.

    Raises TelegramError or EnvFileError.
    """
    # Without an offset, so no update is marked as read.
    chats = find_private_start_chats(bot.get_updates())
    if not chats:
        raise EnvFileError(
            "No /start from a private chat was found. Telegram keeps messages "
            "for 24 hours: send /start to the bot again and repeat."
        )
    if len(chats) > 1:
        raise EnvFileError(
            "More than one chat sent /start, so it is not clear which one is "
            "yours. Nothing was saved."
        )
    chat_id = chats.pop()
    set_env_value(env_file, CHAT_ID_ENV, str(chat_id))
    try:
        bot.send_message(chat_id, TEXTS[language]["connected_notice"])
    except TelegramError as exc:
        return f"{CHAT_ID_ENV} was saved to .env, but the test message failed. {exc}"
    return (
        f"{CHAT_ID_ENV} was saved to .env. A test message was sent: check that it "
        "arrived in your chat. If it did not, delete that line from .env."
    )
