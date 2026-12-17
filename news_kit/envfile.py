"""Load the local .env file into environment variables, and set one value in it.

Only the command line entry point uses this, and only for the .env file in the
project root. Only the known names are loaded. Variables that are already set
(and not empty) win over the file.

Values are secrets: nothing here prints them or puts them into an error.
"""

from __future__ import annotations

import codecs
import os
import re
from contextlib import suppress
from pathlib import Path
from typing import Callable, MutableMapping

_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# The names in .env.example (a test checks that the two lists match).
KNOWN_NAMES = (
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_APPROVAL_CHAT_ID",
    "TELEGRAM_CHANNEL_ID",
    "ANTHROPIC_API_KEY",
    "THREADS_ACCESS_TOKEN",
)

_BOMS = (
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)


def _split_bom(data: bytes) -> tuple[bytes, str]:
    """The byte order mark (may be empty) and the encoding of the rest."""
    for bom, encoding in _BOMS:
        if data.startswith(bom):
            return bom, encoding
    return b"", "utf-8"


def _decode(data: bytes) -> str:
    """UTF-8 with or without BOM, or UTF-16 with BOM (Windows PowerShell)."""
    bom, encoding = _split_bom(data)
    return data[len(bom):].decode(encoding)


def parse_env(text: str) -> dict[str, str]:
    """KEY=VALUE lines. Empty lines, # comments and unusable lines are skipped."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        name, value = name.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        # An empty value (as in .env.example) sets nothing.
        if _NAME_RE.fullmatch(name) and value and "\0" not in value:
            values[name] = value
    return values


def load_env_file(
    path: str | Path,
    warn: Callable[[str], None],
    env: MutableMapping[str, str] | None = None,
) -> None:
    """Add the variables from the file to `env` (default: os.environ).

    A missing file is normal (GitHub Actions has none). A file that cannot be
    read gives a warning without any of its content.
    """
    target = os.environ if env is None else env
    try:
        values = parse_env(_decode(Path(path).read_bytes()))
    except FileNotFoundError:
        return
    except (OSError, UnicodeError) as exc:
        # Only the error class: the message may quote bytes of the file.
        warn(f"Cannot read the .env file ({type(exc).__name__}). It was ignored.")
        return
    unknown = 0
    for name, value in values.items():
        if name not in KNOWN_NAMES:
            unknown += 1
            continue
        # A variable that is set but empty counts as not set.
        if target.get(name, "").strip():
            continue
        try:
            target[name] = value
        except (OSError, ValueError):
            warn(f"Cannot set the variable {name} from the .env file.")
    if unknown:
        # The names are not shown: a mistyped line could hold a secret.
        warn(f"Ignored {unknown} unknown variable name(s) in the .env file.")


class EnvFileError(Exception):
    """The .env file was not changed. The message holds no values."""


def read_env_text(path: str | Path) -> str:
    """The text of the file, "" if there is none."""
    try:
        return _decode(Path(path).read_bytes())
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError) as exc:
        raise EnvFileError(f"Cannot read the .env file ({type(exc).__name__}).") from None


def set_env_value(path: str | Path, name: str, value: str) -> None:
    """Write NAME=value into the file, keeping every other line byte for byte.

    The line with an empty value is replaced; without such a line one is added.
    A value that is already there is never overwritten. The file is replaced in
    one step (through a temporary file), so it is never left half written.
    """
    path = Path(path)
    try:
        data = path.read_bytes() if path.exists() else b""
        bom, encoding = _split_bom(data)
        lines = data[len(bom):].decode(encoding).splitlines(keepends=True)
    except (OSError, UnicodeError) as exc:
        raise EnvFileError(f"Cannot read the .env file ({type(exc).__name__}).") from None

    if name in parse_env("".join(lines)):
        raise EnvFileError(f"{name} already has a value in the .env file.")

    new_line = f"{name}={value}"
    replaced = False
    for index, line in enumerate(lines):
        body = line.splitlines()[0]
        if body.partition("=")[0].strip() == name and "=" in body:
            lines[index] = new_line + line[len(body):]
            replaced = True
    if not replaced:
        ending = "\r\n" if any(line.endswith("\r\n") for line in lines) else "\n"
        if lines and lines[-1] == lines[-1].splitlines()[0]:
            lines[-1] += ending  # the last line had no line end
        lines.append(new_line + ending)

    # ".env.tmp" is covered by the ".env.*" rule in .gitignore.
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "wb") as handle:
            handle.write(bom + "".join(lines).encode(encoding))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except OSError as exc:
        with suppress(OSError):
            tmp.unlink()
        raise EnvFileError(f"Cannot write the .env file ({type(exc).__name__}).") from None
