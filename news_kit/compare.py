"""Compare AI models and effort levels on fresh feed items.

    python -m news_kit.compare --config FILE           shows calls and cost only
    python -m news_kit.compare --config FILE --run     calls the models (paid)

The results go to the folder compare/, which git ignores. Nothing is sent to
Telegram. The working state.json is never read or written: the compared items
are saved to compare/state.json. Spending never goes past --max-cost: a draft is
not started if its worst case no longer fits.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .collector import Item, collect_all, fetch_feed
from .config import Config, ConfigError, load_config
from .drafter import (
    MODE_AI,
    NO_DRAFT,
    build_system_prompt,
    build_user_prompt,
    draft_post,
    model_material,
)
from .envfile import load_env_file
from .model import MAX_TOKENS, AnthropicModel, ModelError, Reply, TextModel, read_api_key
from .state import State, StateError, record_run, save_state

ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT / "compare"

HAIKU = "claude-haiku-5-5"
SONNET = "claude-sonnet-5-5"
# (model, effort). Each is one column of the comparison.
VARIANTS = ((HAIKU, "low"), (HAIKU, "medium"), (SONNET, "low"), (SONNET, "medium"))
DEFAULT_MAX_COST = 0.5  # US dollars for one whole comparison
# US dollars per million tokens (input, output), from the official models page,
# https://platform.claude.com/docs/en/about-claude/models/overview
# Haiku's price is higher for prompts over 100,000 tokens; ours are far smaller.
PRICES = {HAIKU: (0.10, 0.50), SONNET: (2.00, 10.00)}

DEFAULT_ITEMS = 8
MAX_ITEMS = 10
# For the estimate only. Both are on the high side.
CHARS_PER_TOKEN = 3
TYPICAL_OUTPUT_TOKENS = 400

_SENTENCE_RE = re.compile(r"""(?<=[.!?…])["'”’»)]*\s+""")
_TELLING_RE = re.compile(
    r"""\d|["“”«»]|\b(said|says|according|told|wrote|stated|claims?)\b""",
    re.IGNORECASE,
)


def cost(model_name: str, input_tokens: int, output_tokens: int) -> float:
    input_price, output_price = PRICES[model_name]
    return (input_tokens * input_price + output_tokens * output_price) / 1_000_000


def key_phrases(text: str, limit: int = 6) -> list[str]:
    """The first two sentences, then those with numbers, quotes or speakers.
    Picked by simple rules, not by AI, so nothing in them is rewritten."""
    sentences = [s.strip() for s in _SENTENCE_RE.split(text) if s.strip()]
    picked = sentences[:2]
    picked += [s for s in sentences[2:] if _TELLING_RE.search(s)]
    return picked[:limit]


def label(name: str, effort: str) -> str:
    return f"{name}, effort {effort}"


def input_estimate(config: Config, item: Item) -> int:
    """Input tokens of one call, on the high side."""
    material = model_material(item.summary, item.full_text, config.min_summary_chars)
    prompt = build_system_prompt(config.style, config.post_max_chars)
    prompt += build_user_prompt(item.title, material or "")
    return len(prompt) // CHARS_PER_TOKEN + 1


def worst_draft_cost(name: str, input_tokens: int) -> float:
    """One draft with a rejected first answer, both at the token limit."""
    return cost(name, input_tokens * 2, MAX_TOKENS * 2)


def pick_items(
    config: Config,
    count: int,
    fetch: Callable[[str], bytes],
    warn: Callable[[str], None],
) -> tuple[list[Item], list[str]]:
    """The newest items the model would really be asked about."""
    allowed = tuple(s for s in config.sources if s.rewrite_allowed)
    everything = replace(config, sources=allowed, max_per_run=10_000)
    result = collect_all(everything, fetch=fetch, warn=warn)
    items = [
        item
        for item in result.items
        if model_material(item.summary, item.full_text, config.min_summary_chars)
        is not None
    ]
    return items[:count], result.feed_links


def estimate(config: Config, items: list[Item]) -> tuple[str, float]:
    """The text to show, and the usual total in dollars."""
    inputs = [input_estimate(config, item) for item in items]
    calls = len(items)
    total_calls = calls * len(VARIANTS)
    lines = [
        f"Items: {calls}",
        f"API calls: {total_calls} ({calls} per variant); at most "
        f"{total_calls * 2} if every first answer is rejected",
    ]
    usual_total = worst_total = 0.0
    for name, effort in VARIANTS:
        usual = cost(name, sum(inputs), calls * TYPICAL_OUTPUT_TOKENS)
        worst = sum(worst_draft_cost(name, tokens) for tokens in inputs)
        usual_total += usual
        worst_total += worst
        lines.append(
            f"  {label(name, effort)}: about ${usual:.4f}, at most about ${worst:.4f}"
        )
    lines.append(f"Total: about ${usual_total:.3f}, at most about ${worst_total:.3f}")
    return "\n".join(lines), usual_total


class _Recorder:
    """Passes calls on and keeps every answer."""

    def __init__(self, model: TextModel) -> None:
        self._model = model
        self.replies: list[Reply] = []

    def complete(self, system: str, user: str) -> Reply:
        reply = self._model.complete(system, user)
        self.replies.append(reply)
        return reply


@dataclass
class Result:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    cost: float = 0.0
    no_draft: bool = False  # the model said the meaning is unclear


def draft_one(config: Config, item: Item, name: str, model: TextModel) -> Result:
    """One draft, built exactly as in the real run. Raises ModelError."""
    recorder = _Recorder(model)
    draft = draft_post(
        title=item.title,
        summary=item.summary,
        link=item.link,
        source_name=item.source,
        style=config.style,
        source_label=config.source_label,
        ai_label=config.ai_label,
        limit=config.post_max_chars,
        model=recorder,
        rewrite_allowed=True,
        min_summary_chars=config.min_summary_chars,
        full_text=item.full_text,
    )
    text = draft.text
    if draft.mode != MODE_AI:
        answers = " | ".join(r.text or f"({r.outcome})" for r in recorder.replies)
        text = f"(headline + link; model answered: {answers})\n\n{text}"
    result = Result(
        text,
        sum(r.input_tokens for r in recorder.replies),
        sum(r.output_tokens for r in recorder.replies),
        sum(r.thinking_tokens for r in recorder.replies),
    )
    result.cost = cost(name, result.input_tokens, result.output_tokens)
    result.no_draft = any(NO_DRAFT in r.text.upper() for r in recorder.replies)
    return result


def _quoted(text: str) -> str:
    return "\n".join(f"> {line}" for line in text.splitlines())


def format_item(number: int, config: Config, item: Item, results: dict[str, Result]) -> str:
    material = model_material(item.summary, item.full_text, config.min_summary_chars) or ""
    parts = [f"## {number}. {item.title}", item.link, "Key phrases of the original:"]
    parts.append("\n".join(f"- {phrase}" for phrase in key_phrases(material)))
    for name, result in results.items():
        parts.append(f"### {name}")
        parts.append(f"NO_DRAFT: {'yes' if result.no_draft else 'no'}")
        parts.append(_quoted(result.text))
        parts.append(
            f"Tokens: {result.input_tokens} input, {result.output_tokens} output "
            f"(of them thinking: {result.thinking_tokens}), ${result.cost:.5f}"
        )
    parts.append("Full text the models were given:")
    parts.append(_quoted(material))
    return "\n\n".join(parts) + "\n"


def run_comparison(
    config: Config,
    items: list[Item],
    models: dict[tuple[str, str], TextModel],
    report: Path,
    max_cost: float,
) -> tuple[str | None, float]:
    """Write the report item by item, so paid answers are not lost.
    Returns (the error that stopped it or None, dollars spent)."""
    totals = {label(*variant): 0.0 for variant in models}
    spent = 0.0
    error = None
    text = "# Model comparison\n"
    for number, item in enumerate(items, 1):
        results: dict[str, Result] = {}
        for (name, effort), model in models.items():
            column = label(name, effort)
            worst = worst_draft_cost(name, input_estimate(config, item))
            if spent + worst > max_cost:
                error = f"stopped to stay under the cost limit of ${max_cost:.2f}."
                break
            try:
                results[column] = draft_one(config, item, name, model)
            except ModelError as exc:
                error = f"{column}: {exc}"
                break
            totals[column] += results[column].cost
            spent += results[column].cost
        text += "\n" + format_item(number, config, item, results)
        report.write_text(text, encoding="utf-8")
        if error:
            break
    text += "\n## Total cost\n\n" + "".join(
        f"- {column}: ${value:.5f}\n" for column, value in totals.items()
    )
    text += f"- all together: ${spent:.5f}\n"
    report.write_text(text, encoding="utf-8")
    return error, spent


def main(
    argv: list[str] | None = None,
    fetch: Callable[[str], bytes] = fetch_feed,
    make_model: Callable[..., TextModel] = AnthropicModel,
    output_dir: Path = OUTPUT_DIR,
) -> int:
    parser = argparse.ArgumentParser(prog="news_kit.compare")
    parser.add_argument("--config", default="config.yaml", help="settings file")
    parser.add_argument(
        "--items", type=int, default=DEFAULT_ITEMS, help=f"1 to {MAX_ITEMS}"
    )
    parser.add_argument(
        "--run", action="store_true", help="call the models (this costs money)"
    )
    parser.add_argument(
        "--max-cost",
        type=float,
        default=DEFAULT_MAX_COST,
        metavar="DOLLARS",
        help="never spend more than this",
    )
    args = parser.parse_args(argv)
    if not 1 <= args.items <= MAX_ITEMS:
        parser.error(f"--items is a number from 1 to {MAX_ITEMS}")

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 1

    def warn(message: str) -> None:
        print(f"Warning: {message}", file=sys.stderr)

    items, feed_links = pick_items(config, args.items, fetch, warn)
    if not items:
        print(
            "Error: no items to compare (no readable source with "
            "rewrite_allowed: true, or their texts are too short).",
            file=sys.stderr,
        )
        return 1
    for item in items:
        print(f"- {item.title}\n  {item.link}")
    shown, usual = estimate(config, items)
    print(shown)
    if not args.run:
        print("No model was called. Add --run to call them (this costs money).")
        return 0

    if usual > args.max_cost:
        print(
            f"Error: the estimate is above the cost limit of ${args.max_cost:.2f}. "
            "No model was called.",
            file=sys.stderr,
        )
        return 1

    api_key = read_api_key()
    if api_key is None:
        print("Error: ANTHROPIC_API_KEY is not set. Put it into .env.", file=sys.stderr)
        return 1

    now = datetime.now(timezone.utc)
    report = output_dir / f"comparison-{now:%Y%m%d-%H%M%S}.md"
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        state = State()
        record_run(state, feed_links, items, now=now)
        save_state(output_dir / "state.json", state)
        models = {
            (name, effort): make_model(name, api_key, effort=effort)
            for name, effort in VARIANTS
        }
        error, spent = run_comparison(config, items, models, report, args.max_cost)
    except (OSError, StateError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Total cost: ${spent:.5f}")
    if error:
        print(f"Error: {error} Partial results: {report}", file=sys.stderr)
        return 1
    print(f"Results: {report}")
    return 0


if __name__ == "__main__":
    load_env_file(
        ROOT / ".env",
        warn=lambda message: print(f"Warning: {message}", file=sys.stderr),
    )
    sys.exit(main())
