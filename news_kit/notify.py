"""Tell the approval chat that the scheduled run failed.

python -m news_kit.notify RUN_URL [--config FILE] [--state-not-saved]

It must work when the run is broken, so a missing or wrong settings file (or a
missing library) only means that the message is sent in English.
The token and chat id are never printed.
"""

from __future__ import annotations

import argparse
import html
import os
import re
import sys

from .messages import TEXTS
from .telegram import CHAT_ID_ENV, TOKEN_ENV, TelegramBot, TelegramError, read_token


def _language(config_path: str | None) -> str:
    """The language of the settings, or English if they cannot be read."""
    if config_path:
        try:
            from .config import load_config

            return load_config(config_path).language
        except Exception:  # anything wrong with the settings or the libraries
            pass
    return "en"


def build_notice(run_url: str, language: str, state_not_saved: bool) -> str:
    text = TEXTS[language]["run_failed_notice"].format(url=run_url)
    if state_not_saved:
        text += "\n\n" + TEXTS[language]["state_not_saved_notice"]
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="news_kit.notify")
    parser.add_argument("run_url")
    parser.add_argument("--config")
    parser.add_argument("--state-not-saved", action="store_true")
    args = parser.parse_args(argv)

    token = read_token()
    chat_id = os.environ.get(CHAT_ID_ENV, "").strip()
    if token is None or not re.fullmatch(r"[1-9][0-9]*", chat_id):
        print(f"Cannot send a notice: {TOKEN_ENV} or {CHAT_ID_ENV} is not set.", file=sys.stderr)
        return 1
    notice = build_notice(args.run_url, _language(args.config), args.state_not_saved)
    try:
        TelegramBot(token).send_message(int(chat_id), html.escape(notice, quote=False))
    except TelegramError as exc:
        print(f"Cannot send a notice: {exc}", file=sys.stderr)
        return 1
    print("The approval chat was told about the failure.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
