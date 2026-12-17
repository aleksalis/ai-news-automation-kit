"""Keep state.json on the "state" branch. Used by the scheduled workflow.

python -m news_kit.state_branch open DIR    put the branch into the folder DIR
python -m news_kit.state_branch save DIR    commit state.json and push it

The branch is created if the repository does not have it. A failed request never
counts as "there is no branch". Nothing is ever force-pushed.

GITHUB_TOKEN, if set, is handed to git through environment variables, so it is
not written into any file or command line. It is printed only inside GitHub
Actions, as an "::add-mask::" command, which makes GitHub hide the value in the
log.
"""

from __future__ import annotations

import argparse
import base64
import os
import subprocess
import sys
import time
from pathlib import Path

BRANCH = "state"
STATE_FILE = "state.json"
TRIES = 5
GIT_TIMEOUT_SECONDS = 30
_BOT_NAME = "github-actions[bot]"
_BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
_README = (
    "# State of the scheduled run\n\n"
    "`state.json` is written by the workflow. `config.yaml` holds the settings "
    "and is added by the owner. Keep this branch private.\n"
)


_masked: set[str] = set()  # values GitHub was already told to hide


def _mask(value: str) -> None:
    """GitHub hides the token itself, but not its encoded form. Outside GitHub
    Actions nothing is printed: there the line would show the value."""
    if os.environ.get("GITHUB_ACTIONS") == "true" and value not in _masked:
        print(f"::add-mask::{value}", flush=True)
        _masked.add(value)


class BranchError(Exception):
    """The branch could not be read or written. The message is for a human."""


def _environment() -> dict[str, str]:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    token = env.pop("GITHUB_TOKEN", "").strip()
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        _mask(basic)  # before anything gets the value
        env.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
            GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {basic}",
        )
    return env


def _git(folder: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    try:
        done = subprocess.run(
            ["git", "-C", str(folder), *args],
            env=_environment(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        if check:
            raise BranchError(f"git {args[0]} took too long.") from None
        return subprocess.CompletedProcess(args, 1, "", "timed out")
    if check and done.returncode != 0:
        raise BranchError(f"git {args[0]} failed: {done.stderr.strip()}")
    return done


def open_branch(folder: Path, remote: str) -> None:
    if folder.exists() and any(folder.iterdir()):
        raise BranchError(f"The folder {folder} is not empty.")
    folder.mkdir(parents=True, exist_ok=True)
    _git(folder, "init", "-q")
    for key, value in (
        ("user.name", _BOT_NAME),
        ("user.email", _BOT_EMAIL),
        ("core.autocrlf", "false"),
        ("commit.gpgsign", "false"),
    ):
        _git(folder, "config", key, value)
    _git(folder, "remote", "add", "origin", remote)

    # An error here stops the run: only an empty answer means "no such branch".
    if _git(folder, "ls-remote", "--heads", "origin", f"refs/heads/{BRANCH}").stdout.strip():
        _git(folder, "fetch", "-q", "origin", BRANCH)
        _git(folder, "checkout", "-q", "-b", BRANCH, "FETCH_HEAD")
        print(f"The '{BRANCH}' branch was read.")
        return
    _git(folder, "symbolic-ref", "HEAD", f"refs/heads/{BRANCH}")
    (folder / "README.md").write_text(_README, encoding="utf-8", newline="\n")
    _git(folder, "add", "README.md")
    _git(folder, "commit", "-q", "-m", "Create the state branch")
    _git(folder, "push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}")
    print(f"The '{BRANCH}' branch did not exist and was created.")


def save_branch(folder: Path, sleep=time.sleep) -> None:
    """Commit state.json if it changed, then push. A rejected push (someone else
    added a commit, such as the settings file) is retried on top of theirs. If
    both changed state.json, this run's version wins: it knows what was sent."""
    if (folder / STATE_FILE).exists():
        _git(folder, "add", STATE_FILE)
        if _git(folder, "diff", "--cached", "--quiet", check=False).returncode != 0:
            _git(folder, "commit", "-q", "-m", "Update state")

    problem = ""
    for attempt in range(1, TRIES + 1):
        pushed = _git(folder, "push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}", check=False)
        if pushed.returncode == 0:
            print("The state is saved.")
            return
        problem = pushed.stderr.strip()
        if attempt == TRIES:
            break
        print(f"Saving the state failed (try {attempt} of {TRIES}), trying again.")
        sleep(2**attempt)
        if _git(folder, "fetch", "-q", "origin", BRANCH, check=False).returncode == 0:
            if _git(folder, "rebase", "-q", "-X", "theirs", "FETCH_HEAD", check=False).returncode != 0:
                _git(folder, "rebase", "--abort", check=False)
                raise BranchError(
                    "The state branch was changed in a way that cannot be merged."
                )
    raise BranchError(f"The state could not be saved after {TRIES} tries: {problem}")


def _default_remote() -> str:
    server = os.environ.get("GITHUB_SERVER_URL", "").strip()
    repository = os.environ.get("GITHUB_REPOSITORY", "").strip()
    return f"{server}/{repository}.git" if server and repository else ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="news_kit.state_branch")
    parser.add_argument("command", choices=("open", "save"))
    parser.add_argument("folder")
    parser.add_argument("--remote", help="address of the repository (default: from GitHub)")
    args = parser.parse_args(argv)
    try:
        if args.command == "open":
            remote = args.remote or _default_remote()
            if not remote:
                raise BranchError("The address of the repository is not known.")
            open_branch(Path(args.folder), remote)
        else:
            save_branch(Path(args.folder))
    except (BranchError, OSError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
