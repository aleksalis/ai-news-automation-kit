"""Entry point:
python -m news_kit [--config config.yaml] [--collect | --draft | --approve |
--publish | --retry-publish ID | --mark-published ID | --save-chat-id |
--check-config]

Run from the command line, it first loads the .env file in the project root.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .approval import build_card, needs_card, run_approval
from .chat_setup import save_chat_id
from .collector import (
    collect_all,
    disabled_message,
    fetch_feed,
    format_items,
    full_texts,
    normalize_link,
)
from .config import ConfigError, load_config, scheduled_run_problems
from .drafter import MAX_CONSECUTIVE_TEMPORARY_ERRORS, draft_queue, needs_draft
from .envfile import EnvFileError, load_env_file, parse_env, read_env_text
from .factcheck import CHECK_EFFORT, CHECK_MAX_RETRIES, SCHEMA, FactChecker
from .messages import TEXTS
from .model import MAX_RETRIES, MAX_TOKENS, AnthropicModel, TextModel, read_api_key
from .publisher import (
    is_channel_id,
    mark_published,
    ready_to_publish,
    retry_publish,
    run_publish,
    unknown_outcome_warning,
)
from .state import StateError, is_seen, load_state, record_run, save_state
from .telegram import (
    CHANNEL_ID_ENV,
    CHAT_ID_ENV,
    TOKEN_ENV,
    TelegramBot,
    TelegramError,
    read_token,
)

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


def main(argv: list[str] | None = None, env_file: Path | None = None) -> int:
    """`env_file` is the file --save-chat-id writes to. Only the command line
    entry point passes the real one."""
    parser = argparse.ArgumentParser(prog="news_kit")
    parser.add_argument(
        "--config", default="config.yaml", help="path to the settings file"
    )
    parser.add_argument(
        "--collect",
        action="store_true",
        help="download the feeds, take only new items, save them to the state",
    )
    parser.add_argument(
        "--draft",
        action="store_true",
        help="write drafts for queue entries that have none (uses the AI model if "
        "ANTHROPIC_API_KEY is set, otherwise headline + link)",
    )
    parser.add_argument(
        "--approve",
        action="store_true",
        help="read the button presses from Telegram, then send new drafts for approval",
    )
    parser.add_argument(
        "--publish",
        action="store_true",
        help="send approved posts to the Telegram channel",
    )
    parser.add_argument(
        "--retry-publish",
        metavar="ID",
        help="send this post again with the next --publish (after you checked that "
        "it is not in the channel)",
    )
    parser.add_argument(
        "--mark-published",
        metavar="ID",
        help="record that a post with an unknown outcome is in the channel",
    )
    parser.add_argument(
        "--save-chat-id",
        action="store_true",
        help="save the id of the chat that sent /start to the bot into .env",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="check that the settings file is fit for the scheduled run",
    )
    parser.add_argument(
        "--first-run-remember",
        action="store_true",
        help="with --collect: if nothing was ever seen, only remember what the "
        "feeds list now and queue nothing",
    )
    parser.add_argument(
        "--max-posts",
        type=int,
        metavar="N",
        help="with --publish: at most N posts, even if the config allows more",
    )
    parser.add_argument(
        "--state", default="state.json", help="path to the state file"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="with --collect, --draft, --approve or --publish: show what would "
        "happen, do not touch the state file (--approve and --publish then make "
        "no request)",
    )
    parser.add_argument(
        "--no-retry",
        action="store_true",
        help="with --draft: no automatic retries, stop at the first API error",
    )
    args = parser.parse_args(argv)
    retry = args.retry_publish is not None
    mark = args.mark_published is not None
    commands = (args.collect, args.draft, args.approve, args.publish, retry, mark)
    if sum((*commands, args.save_chat_id, args.check_config)) > 1:
        parser.error(
            "use --collect, --draft, --approve, --publish, --retry-publish, "
            "--mark-published, --save-chat-id and --check-config as separate commands"
        )
    if args.dry_run and not (args.collect or args.draft or args.approve or args.publish):
        parser.error(
            "--dry-run only makes sense together with --collect, --draft, "
            "--approve or --publish"
        )

    if args.first_run_remember and not args.collect:
        parser.error("--first-run-remember only makes sense together with --collect")
    if args.max_posts is not None and (not args.publish or args.max_posts < 1):
        parser.error("--max-posts is a number, 1 or more, used with --publish")

    if args.no_retry and not args.draft:
        parser.error("--no-retry only makes sense together with --draft")

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 1

    print(f"Sources: {len(config.sources)}")
    print(f"Publisher: {config.publisher_type}")
    if config.approval != "manual":
        print(
            "Warning: approval is not 'manual'. Posts may be published "
            "without human review.",
            file=sys.stderr,
        )

    if args.check_config:
        return run_check_config(config)
    if args.collect:
        return run_collect(
            config,
            Path(args.state),
            dry_run=args.dry_run,
            first_run_remember=args.first_run_remember,
        )
    if args.draft:
        return run_draft(
            config, Path(args.state), dry_run=args.dry_run, no_retry=args.no_retry
        )
    if args.approve:
        return run_approve(config, Path(args.state), dry_run=args.dry_run)
    if args.publish:
        return run_publish_command(
            config, Path(args.state), dry_run=args.dry_run, max_posts=args.max_posts
        )
    if retry:
        return run_resolve(
            Path(args.state),
            args.retry_publish,
            retry_publish,
            "no post with this id is stuck or refused",
        )
    if mark:
        return run_resolve(
            Path(args.state),
            args.mark_published,
            mark_published,
            "no post with this id has an unknown outcome",
        )
    if args.save_chat_id:
        return run_save_chat_id(config, env_file)
    return 0


def _warn(message: str) -> None:
    print(f"Warning: {message}", file=sys.stderr)


def _load(state_path: Path, dry_run: bool, warn=_warn):
    """Load the state. A recreated state is saved at once, so that the notice
    about it is not lost if the command stops early."""
    state = load_state(state_path, warn=warn, backup=not dry_run)
    if state.reset_notice and not dry_run:
        save_state(state_path, state)
    return state


def run_check_config(config) -> int:
    problems = scheduled_run_problems(config)
    for problem in problems:
        print(f"Config error: {problem}", file=sys.stderr)
    if problems:
        return 1
    if not any(source.enabled for source in config.sources):
        print(
            "Warning: all sources are disabled; no new news will be collected.",
            file=sys.stderr,
        )
    print("The settings file is fit for the scheduled run.")
    return 0


def run_save_chat_id(config, env_file: Path | None) -> int:
    token = read_token()
    if token is None or env_file is None:
        print(f"Error: {TOKEN_ENV} is not set. Put it into .env.", file=sys.stderr)
        return 1
    try:
        # Checked before any request: a value in the file is never overwritten.
        if CHAT_ID_ENV in parse_env(read_env_text(env_file)):
            print(
                f"{CHAT_ID_ENV} already has a value in .env. To replace it, delete "
                "that line and run again."
            )
            return 0
        print(save_chat_id(TelegramBot(token), env_file, config.language))
    except (TelegramError, EnvFileError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


def run_approve(config, state_path: Path, dry_run: bool) -> int:
    """Read presses and send drafts. The token and chat id are never printed."""
    try:
        state = _load(state_path, dry_run)
    except StateError as exc:
        print(f"State error: {exc}", file=sys.stderr)
        return 1

    if dry_run:
        # No token needed and no request made.
        cards = [e for e in state.queue if needs_card(e)]
        for entry in cards:
            print("---")
            print(build_card(entry, TEXTS[config.language]) or "(too long to send)")
        print(f"Approval: {len(cards)} drafts would be sent (dry run, nothing done)")
        return 0

    token = read_token()
    chat_id = os.environ.get(CHAT_ID_ENV, "").strip()
    if token is None or not re.fullmatch(r"[1-9][0-9]*", chat_id):
        print(
            f"Error: set {TOKEN_ENV} and {CHAT_ID_ENV} in .env "
            "(the chat id is saved by --save-chat-id).",
            file=sys.stderr,
        )
        return 1

    try:
        result = run_approval(
            state,
            config.language,
            TelegramBot(token),
            int(chat_id),
            now=datetime.now(timezone.utc),
            save=lambda: save_state(state_path, state),
            warn=_warn,
        )
    except (TelegramError, StateError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(result.press_line())
    print(
        f"Approval: {result.approved} approved, {result.rejected} rejected, "
        f"{result.sent} sent for approval, {result.resent} to send again"
    )
    if result.error:
        print(f"Error: {result.error} The rest is sent in the next run.", file=sys.stderr)
        return 1
    return 0


def run_publish_command(
    config, state_path: Path, dry_run: bool, max_posts: int | None = None
) -> int:
    """Send approved posts. The token and channel id are never printed."""
    if config.publisher_type != "telegram":
        print("Error: only the telegram publisher can publish so far.", file=sys.stderr)
        return 1
    try:
        state = _load(state_path, dry_run)
    except StateError as exc:
        print(f"State error: {exc}", file=sys.stderr)
        return 1

    limit = config.publish_max_per_run
    if max_posts is not None:
        limit = min(limit, max_posts)

    if dry_run:
        # No token needed and no request made.
        posts = ready_to_publish(state)[:limit]
        for entry in posts:
            print(f"--- {entry['id']}")
            print(entry["draft"])
        for entry in state.queue:
            if entry["status"] == "publishing":
                _warn(unknown_outcome_warning(entry))
        print(f"Publish: {len(posts)} posts would be published (dry run, nothing done)")
        return 0

    token = read_token()
    channel = os.environ.get(CHANNEL_ID_ENV, "").strip()
    if token is None or not is_channel_id(channel):
        print(
            f"Error: set {TOKEN_ENV} and {CHANNEL_ID_ENV} in .env (the channel is "
            "@name, or a number that starts with -100).",
            file=sys.stderr,
        )
        return 1
    chat_id = os.environ.get(CHAT_ID_ENV, "").strip()

    try:
        result = run_publish(
            state,
            config.language,
            TelegramBot(token),
            channel,
            int(chat_id) if re.fullmatch(r"[1-9][0-9]*", chat_id) else None,
            limit,
            now=datetime.now(timezone.utc),
            save=lambda: save_state(state_path, state),
            warn=_warn,
            sleep=time.sleep,
        )
    except (TelegramError, StateError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(
        f"Publish: {result.published} published, {result.refused} refused by "
        f"Telegram, {result.unknown} unknown, {result.waiting} waiting"
    )
    if result.error:
        print(f"Error: {result.error}", file=sys.stderr)
        return 1
    return 0


def run_resolve(state_path: Path, entry_id: str, resolve, not_found: str) -> int:
    """--retry-publish and --mark-published: change one entry, no request."""
    try:
        state = _load(state_path, dry_run=False)
        message = resolve(state, entry_id, now=datetime.now(timezone.utc))
        if message is None:
            print(f"Error: {not_found}. Nothing changed.", file=sys.stderr)
            return 1
        save_state(state_path, state)
    except StateError as exc:
        print(f"State error: {exc}", file=sys.stderr)
        return 1
    print(message)
    return 0


def run_draft(
    config,
    state_path: Path,
    dry_run: bool,
    model: TextModel | None = None,
    no_retry: bool = False,
    check_model: TextModel | None = None,
) -> int:
    """Write drafts for pending queue entries that have none.

    `model` and `check_model` (the fact check) are for tests. Normally both are
    built from ANTHROPIC_API_KEY; without a key the drafts are headline + link.
    The key is never printed.
    """

    def warn(message: str) -> None:
        print(f"Warning: {message}", file=sys.stderr)

    try:
        state = _load(state_path, dry_run, warn)
    except StateError as exc:
        print(f"State error: {exc}", file=sys.stderr)
        return 1

    if model is None:
        api_key = read_api_key()
        if api_key is not None:
            model = AnthropicModel(
                config.model,
                api_key,
                effort=config.effort,
                max_retries=0 if no_retry else MAX_RETRIES,
            )
            if config.fact_check:
                check_model = AnthropicModel(
                    config.check_model or config.model,
                    api_key,
                    effort=CHECK_EFFORT,
                    max_retries=0 if no_retry else CHECK_MAX_RETRIES,
                    schema=SCHEMA,
                )

    pending = sum(1 for entry in state.queue if needs_draft(entry))
    if pending == 0:
        print("Drafts: nothing to do.")
        return 0

    # Article texts are downloaded now and kept only in memory.
    rewrite = {s.name for s in config.sources if s.rewrite_allowed}
    wanted = {
        (entry["source"], normalize_link(entry["link"]))
        for entry in state.queue
        if needs_draft(entry) and entry.get("source") in rewrite
    }
    texts, unavailable = {}, set()
    if model is not None and wanted:
        texts, unavailable = full_texts(config, wanted, fetch=fetch_feed, warn=warn)
        print(f"Article text from the feed: {len(texts)} of {len(wanted)} items")

    def save_each() -> None:
        # So that a run that is stopped keeps the drafts it has paid for.
        if not dry_run:
            save_state(state_path, state)

    checker = None
    if config.fact_check and check_model is not None:
        checker = FactChecker(
            check_model, notice=lambda message: print(message, file=sys.stderr)
        )

    try:
        result = draft_queue(
            state,
            config,
            model,
            now=datetime.now(timezone.utc),
            notice=lambda message: print(message, file=sys.stderr),
            max_temporary_errors=1 if no_retry else MAX_CONSECUTIVE_TEMPORARY_ERRORS,
            full_texts=texts,
            unavailable=unavailable,
            after_draft=save_each,
            checker=checker,
        )
    except StateError as exc:
        print(f"State error: {exc}", file=sys.stderr)
        return 1
    summary = (
        f"Drafts: {result.ai} written by AI, {result.headline} headline + link, "
        f"{result.deferred} postponed"
    )
    if dry_run:
        print(summary + " (dry run, nothing saved)")
    else:
        try:
            save_state(state_path, state)
        except StateError as exc:
            print(f"State error: {exc}", file=sys.stderr)
            return 1
        print(summary)

    if model is not None:
        usage = result.usage
        print(
            f"Model usage: {usage.answers} answers, "
            f"{usage.input_tokens} input tokens, "
            f"{usage.output_tokens} output tokens "
            f"(largest answer {usage.largest_output} of max_tokens {MAX_TOKENS}, "
            f"{usage.cut_off} cut off)"
        )
    if checker is not None:
        print(checker.log_line(MAX_TOKENS))

    if result.stopped:
        print(f"Error: {result.stopped} The rest of the items were not processed.", file=sys.stderr)
        return 1
    if result.gave_up:
        reason = "the first API error" if no_retry else "repeated temporary API errors"
        print(
            f"Stopped after {reason}. "
            "The remaining items are tried next run.",
            file=sys.stderr,
        )
    return 0


def run_collect(
    config, state_path: Path, dry_run: bool, first_run_remember: bool = False
) -> int:
    problems: list[str] = []

    def warn(message: str) -> None:
        problems.append(message)
        print(f"Warning: {message}", file=sys.stderr)

    enabled = sum(1 for source in config.sources if source.enabled)
    if not enabled:
        # Stop before the state is even read, so that nothing can change it.
        for source in config.sources:
            print(disabled_message(source.name))
        print("All sources are disabled; nothing to collect.")
        return 0

    if not state_path.exists():
        print("No state file yet: starting with an empty state.")
    try:
        # A dry run must not touch anything, not even a damaged file.
        state = _load(state_path, dry_run, warn)
    except StateError as exc:
        print(f"State error: {exc}", file=sys.stderr)
        return 1
    # The warning about a damaged file is not a feed problem.
    problems.clear()

    now = datetime.now(timezone.utc)
    oldest = now - timedelta(days=config.max_age_days) if config.max_age_days else None
    # Also true after a damaged state file was recreated.
    first_run = first_run_remember and not state.seen
    result = collect_all(
        config,
        warn=warn,
        is_seen=lambda link: is_seen(state, link),
        oldest=oldest,
    )
    items = [] if first_run else result.items
    print(format_items(items))

    if len(problems) == enabled:
        print("Error: no source could be read. The state was not changed.", file=sys.stderr)
        return 1

    dropped = record_run(
        state,
        result.feed_links,
        items,
        now=now,
        remember_links=result.feed_links if first_run else result.stale_links,
    )
    if first_run:
        print(
            f"First run: {len(result.feed_links)} items in the feeds were "
            "remembered, none queued. Only newer items will become drafts."
        )
    elif result.stale_links:
        print(
            f"Too old: {len(result.stale_links)} items older than "
            f"{config.max_age_days} days were remembered, not queued."
        )
    expired = sum(1 for entry in dropped if entry["status"] == "pending")
    if expired:
        print(f"Expired without a decision: {expired} removed from the queue.")
    for entry in dropped:
        if entry["status"] == "approved":
            warn(
                "An approved post was never published and is removed from the "
                f"queue: {entry['link']}"
            )
    summary = f"State: {len(state.seen)} seen, {len(state.queue)} in the queue"
    if dry_run:
        print(summary + " (dry run, nothing saved)")
        return 0
    try:
        save_state(state_path, state)
    except StateError as exc:
        print(f"State error: {exc}", file=sys.stderr)
        return 1
    print(summary)
    return 0


def run_from_command_line(
    argv: list[str] | None = None, env_file: Path = ENV_FILE
) -> int:
    """Load .env, then run. Tests call main() so they never read the real file."""
    load_env_file(
        env_file, warn=lambda message: print(f"Warning: {message}", file=sys.stderr)
    )
    return main(argv, env_file=env_file)


if __name__ == "__main__":
    sys.exit(run_from_command_line())
