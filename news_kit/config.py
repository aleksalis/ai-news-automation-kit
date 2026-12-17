"""Read and validate config.yaml.

Secrets are never read from this file. They come from environment variables.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import yaml

PUBLISHER_TYPES = ("telegram", "threads")
APPROVAL_MODES = ("manual", "auto")
LANGUAGES = ("en", "ru")  # of the bot messages, see messages.py
# How much the model may think before it answers. More costs more.
EFFORT_LEVELS = ("low", "medium")
DEFAULT_EFFORT = "medium"

# Post length limits, counted in UTF-16 code units (see drafter.py).
# Threads: 500 characters per text post. Telegram: sendMessage accepts
# "1-4096 characters after entities parsing" (official Bot API).
DEFAULT_POST_MAX_CHARS = {"threads": 500, "telegram": 4096}

# A shorter feed description is not sent to the model: headline + link instead.
# is headline + link. Kept low, so that normal short descriptions still pass.
DEFAULT_MIN_SUMMARY_CHARS = 50

DEFAULT_PUBLISH_MAX_PER_RUN = 5  # posts sent to the channel in one run
DEFAULT_MAX_AGE_DAYS = 3  # older news is remembered but not queued

# Domains reserved for examples: a feed there is a placeholder.
_EXAMPLE_DOMAINS = ("example.com", "example.org", "example.net")

DEFAULT_SOURCE_LABEL = "Source:"
DEFAULT_AI_LABEL = "Prepared with AI"
_LABEL_KEYS = {"source": "source_label", "prepared_with_ai": "ai_label"}


class ConfigError(Exception):
    """The config file is missing or wrong. The message is meant for a human."""


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    terms_url: str
    # If a source does not clearly allow rewriting, publish headline + link only.
    rewrite_allowed: bool = False
    # A disabled source is not downloaded. What it already queued stays.
    enabled: bool = True


@dataclass(frozen=True)
class Config:
    sources: tuple[Source, ...]
    publisher_type: str
    max_per_run: int
    style: str
    model: str
    effort: str = DEFAULT_EFFORT
    fact_check: bool = True  # check what the model wrote, see factcheck.py
    check_model: str = ""  # empty = the same as `model`
    approval: str = "manual"
    language: str = "en"  # of the bot messages; the posts follow the feeds
    include: tuple[str, ...] = field(default_factory=tuple)
    exclude: tuple[str, ...] = field(default_factory=tuple)
    # Parts of a post that code adds (never the model). They count toward the limit.
    source_label: str = DEFAULT_SOURCE_LABEL
    ai_label: str = DEFAULT_AI_LABEL  # only on posts whose text the model wrote
    post_max_chars: int = DEFAULT_POST_MAX_CHARS["telegram"]
    min_summary_chars: int = DEFAULT_MIN_SUMMARY_CHARS  # 0 = no minimum
    publish_max_per_run: int = DEFAULT_PUBLISH_MAX_PER_RUN
    max_age_days: int = DEFAULT_MAX_AGE_DAYS  # 0 = no age limit


def _is_http_url(value: object) -> bool:
    if not isinstance(value, str):
        return False
    parsed = urlparse(value)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _non_empty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _check_sources(raw: object, problems: list[str]) -> list[Source]:
    sources: list[Source] = []
    if not isinstance(raw, list) or not raw:
        problems.append("'sources' must be a non-empty list of feeds.")
        return sources
    for i, item in enumerate(raw, start=1):
        where = f"sources[{i}]"
        if not isinstance(item, dict):
            problems.append(f"{where} must be a block with name, url and terms_url.")
            continue
        name = item.get("name")
        url = item.get("url")
        terms_url = item.get("terms_url")
        # A missing rewrite_allowed means "no": headline and link only.
        rewrite_allowed = item.get("rewrite_allowed", False)
        enabled = item.get("enabled", True)
        ok = True
        if not _non_empty_str(name):
            problems.append(f"{where}: 'name' is missing or empty.")
            ok = False
        else:
            where = f"sources[{i}] ({name})"
        if not _is_http_url(url):
            problems.append(f"{where}: 'url' is missing or is not an http(s) link.")
            ok = False
        if not _is_http_url(terms_url):
            problems.append(
                f"{where}: 'terms_url' is missing or is not an http(s) link."
            )
            ok = False
        if not isinstance(rewrite_allowed, bool):
            problems.append(f"{where}: 'rewrite_allowed' must be true or false.")
            ok = False
        if not isinstance(enabled, bool):
            problems.append(f"{where}: 'enabled' must be true or false.")
            ok = False
        if ok:
            sources.append(
                Source(name.strip(), url, terms_url, rewrite_allowed, enabled)
            )
    return sources


def _check_word_list(raw: object, key: str, problems: list[str]) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(_non_empty_str(w) for w in raw):
        problems.append(f"'filters.{key}' must be a list of words.")
        return ()
    return tuple(w.strip() for w in raw)


def _check_labels(raw: object, problems: list[str]) -> dict[str, str]:
    """Return the labels as Config field names. Missing ones keep their defaults."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        problems.append("'labels' must contain 'source' and/or 'prepared_with_ai'.")
        return {}
    result: dict[str, str] = {}
    for key, value in raw.items():
        if key not in _LABEL_KEYS:
            problems.append(
                f"'labels.{key}' is not a known label. Known: "
                + ", ".join(_LABEL_KEYS)
                + "."
            )
        elif not _non_empty_str(value):
            problems.append(f"'labels.{key}' must be a non-empty text.")
        else:
            result[_LABEL_KEYS[key]] = value.strip()
    return result


def parse_config(data: object) -> Config:
    """Validate already-loaded YAML data. Report all problems at once."""
    if not isinstance(data, dict):
        raise ConfigError("The config must be a set of 'key: value' settings.")

    problems: list[str] = []
    sources = _check_sources(data.get("sources"), problems)

    publisher = data.get("publisher")
    publisher_type = publisher.get("type") if isinstance(publisher, dict) else None
    if publisher_type not in PUBLISHER_TYPES:
        problems.append(
            "'publisher.type' must be one of: " + ", ".join(PUBLISHER_TYPES) + "."
        )

    max_per_run = data.get("max_per_run")
    if (
        not isinstance(max_per_run, int)
        or isinstance(max_per_run, bool)
        or max_per_run < 1
    ):
        problems.append("'max_per_run' must be a whole number, 1 or more.")

    style = data.get("style")
    if not _non_empty_str(style):
        problems.append("'style' is missing or empty.")

    model = data.get("model")
    if not _non_empty_str(model):
        problems.append("'model' is missing or empty.")

    effort = data.get("effort", DEFAULT_EFFORT)
    if effort not in EFFORT_LEVELS:
        problems.append("'effort' must be one of: " + ", ".join(EFFORT_LEVELS) + ".")

    fact_check = data.get("fact_check", True)
    if not isinstance(fact_check, bool):
        problems.append("'fact_check' must be true or false.")

    check_model = data.get("check_model", model)
    if "check_model" in data and not _non_empty_str(check_model):
        problems.append(
            "'check_model' must be a model name. Remove the line to use 'model'."
        )

    approval = data.get("approval", "manual")
    if approval not in APPROVAL_MODES:
        problems.append("'approval' must be one of: " + ", ".join(APPROVAL_MODES) + ".")

    language = data.get("language", "en")
    if language not in LANGUAGES:
        problems.append("'language' must be one of: " + ", ".join(LANGUAGES) + ".")

    filters = data.get("filters")
    if filters is None:
        filters = {}
    if not isinstance(filters, dict):
        problems.append("'filters' must contain 'include' and/or 'exclude' lists.")
        filters = {}
    include = _check_word_list(filters.get("include"), "include", problems)
    exclude = _check_word_list(filters.get("exclude"), "exclude", problems)

    labels = _check_labels(data.get("labels"), problems)

    post_max_chars = data.get("post_max_chars")
    if post_max_chars is None:
        post_max_chars = DEFAULT_POST_MAX_CHARS.get(publisher_type)
    elif (
        not isinstance(post_max_chars, int)
        or isinstance(post_max_chars, bool)
        or post_max_chars < 1
    ):
        problems.append("'post_max_chars' must be a whole number, 1 or more.")

    min_summary_chars = data.get("min_summary_chars", DEFAULT_MIN_SUMMARY_CHARS)
    if (
        not isinstance(min_summary_chars, int)
        or isinstance(min_summary_chars, bool)
        or min_summary_chars < 0
    ):
        problems.append("'min_summary_chars' must be a whole number, 0 or more.")

    publish_max_per_run = data.get("publish_max_per_run", DEFAULT_PUBLISH_MAX_PER_RUN)
    if (
        not isinstance(publish_max_per_run, int)
        or isinstance(publish_max_per_run, bool)
        or publish_max_per_run < 1
    ):
        problems.append("'publish_max_per_run' must be a whole number, 1 or more.")

    max_age_days = data.get("max_age_days", DEFAULT_MAX_AGE_DAYS)
    if (
        not isinstance(max_age_days, int)
        or isinstance(max_age_days, bool)
        or not 0 <= max_age_days <= 365
    ):
        problems.append("'max_age_days' must be a whole number from 0 to 365.")

    if problems:
        raise ConfigError("\n".join(f"- {p}" for p in problems))

    return Config(
        sources=tuple(sources),
        publisher_type=publisher_type,
        max_per_run=max_per_run,
        style=style.strip(),
        model=model.strip(),
        effort=effort,
        fact_check=fact_check,
        check_model=check_model.strip(),
        approval=approval,
        language=language,
        include=include,
        exclude=exclude,
        post_max_chars=post_max_chars,
        min_summary_chars=min_summary_chars,
        publish_max_per_run=publish_max_per_run,
        max_age_days=max_age_days,
        **labels,
    )


def load_config(path: str | Path) -> Config:
    """Read a YAML file and return validated settings."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"Config file not found: {path}") from None
    except OSError as exc:
        raise ConfigError(f"Cannot read config file {path}: {exc}") from None
    except UnicodeError:
        raise ConfigError(f"{path} is not UTF-8 text. Save it as UTF-8.") from None

    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" (line {mark.line + 1})" if mark is not None else ""
        raise ConfigError(f"{path} is not valid YAML{where}.") from None

    if data is None:
        raise ConfigError(f"Config file is empty: {path}")
    try:
        return parse_config(data)
    except ConfigError as exc:
        raise ConfigError(f"Problems in {path}:\n{exc}") from None


def scheduled_run_problems(config: Config) -> list[str]:
    """What makes a valid config unusable for the scheduled run."""
    problems = []
    for source in config.sources:
        if not source.enabled:
            continue  # never downloaded, so a placeholder does no harm
        host = (urlparse(source.url).hostname or "").lower()
        if any(host == d or host.endswith("." + d) for d in _EXAMPLE_DOMAINS):
            problems.append(
                f"source '{source.name}' is still an example placeholder "
                f"({host}). Put your real feeds into the file."
            )
    if config.publisher_type != "telegram":
        problems.append("'publisher.type' must be telegram: nothing else can publish yet.")
    if config.approval != "manual":
        problems.append("'approval' must be manual.")
    return problems
