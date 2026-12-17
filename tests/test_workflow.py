"""The workflow file, the state branch and the failure notice.

The state branch tests use git with a repository in a temporary folder: no
network, no keys.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

import tests  # noqa: F401  (blocks the network)
from news_kit import notify, state_branch
from news_kit.messages import TEXTS
from news_kit.telegram import TelegramBot
from tests.fake_telegram import CHAT_ID, TOKEN, FakeTelegram

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "news-run.yml"


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        self.job = self.data["jobs"]["run"]
        self.steps = self.job["steps"]

    def step(self, name):
        return next(s for s in self.steps if s["name"] == name)

    def test_one_run_at_a_time_and_nothing_is_cancelled(self):
        self.assertEqual(self.data["concurrency"]["group"], "news-run")
        self.assertIs(self.data["concurrency"]["cancel-in-progress"], False)

    def test_only_the_needed_permission(self):
        self.assertEqual(self.data["permissions"], {"contents": "write"})

    def test_the_job_and_every_step_have_a_time_limit(self):
        self.assertEqual(self.job["timeout-minutes"], 25)
        for step in self.steps:
            self.assertIn("timeout-minutes", step, step["name"])

    def test_actions_are_pinned_to_a_full_commit_with_the_version(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        lines = [line for line in text.splitlines() if "uses:" in line]
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertRegex(line, r"@[0-9a-f]{40} # v\d+\.\d+\.\d+$")

    def test_private_repository_check(self):
        step = self.step("Refuse to run in a public repository")
        # The same check for every kind of run: no condition, no event data.
        self.assertNotIn("if", step)
        self.assertIn('gh api "repos/$GITHUB_REPOSITORY" --jq .private', step["run"])
        self.assertIn('[ "$private" != true ]', step["run"])
        self.assertIn("exit 1", step["run"])

    def triggers(self):
        # YAML 1.1 reads the key "on" as the boolean true.
        return self.data[True]

    def test_starts_by_hand_and_optionally_on_a_schedule(self):
        # The published workflow has no schedule. A private copy may add one
        # (docs/scheduled-run.md), so the test accepts both.
        self.assertIn("workflow_dispatch", self.triggers())
        self.assertLessEqual(set(self.triggers()), {"schedule", "workflow_dispatch"})

    def test_a_schedule_is_off_the_start_of_the_hour(self):
        for entry in self.triggers().get("schedule", []):
            minute, *rest = entry["cron"].split()
            self.assertEqual(len(rest), 4)
            self.assertTrue(0 < int(minute) < 60)

    def test_a_scheduled_run_skips_the_manual_steps(self):
        # A scheduled run has no inputs. A missing value is null, and GitHub
        # compares null and '' as equal, so "inputs.x != ''" is false.
        manual = {
            "Mark a stuck post as published": "mark_published",
            "Send a stuck post again": "retry_publish",
        }
        for name, field in manual.items():
            self.assertEqual(self.step(name)["if"], f"${{{{ inputs.{field} != '' }}}}")
            spec = self.triggers()["workflow_dispatch"]["inputs"][field]
            self.assertFalse(spec["required"])
            self.assertNotIn("default", spec)
        users = [s["name"] for s in self.steps if "inputs." in str(s)]
        self.assertEqual(users, list(manual))

    def test_nothing_else_depends_on_how_the_run_started(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotIn("github.event", text)

    def test_the_state_is_saved_after_every_stage(self):
        names = [s["name"] for s in self.steps]
        for stage in ("Collect news", "Write drafts", "Approval in Telegram", "Publish"):
            following = self.steps[names.index(stage) + 1]
            self.assertIn("state_branch save", following["run"], stage)
            self.assertIn("always()", following["if"])
            # The stage itself waits for the save before it.
            previous = self.steps[names.index(stage) - 1]["id"]
            self.assertIn(f"steps.{previous}.outcome == 'success'", self.step(stage)["if"])

    def test_at_most_three_posts(self):
        self.assertIn("--publish --max-posts 3", self.step("Publish")["run"])

    def test_secrets_only_where_needed(self):
        def holders(name):
            return [
                s["name"] for s in self.steps
                if f"${{{{ secrets.{name} }}}}" in str(s.get("env", ""))
            ]

        self.assertEqual(holders("ANTHROPIC_API_KEY"), ["Write drafts"])
        self.assertEqual(holders("TELEGRAM_CHANNEL_ID"), ["Publish"])
        self.assertNotIn("secrets.", str(self.job.get("env", "")))

    def test_no_input_is_pasted_into_a_script(self):
        for step in self.steps:
            self.assertNotIn("${{", step.get("run", ""), step["name"])

    def test_libraries_have_exact_versions(self):
        lines = (ROOT / "requirements.txt").read_text(encoding="utf-8").split()
        self.assertTrue(all(re.fullmatch(r"[A-Za-z]+==[0-9.]+", line) for line in lines))


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class StateBranchTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.remote = self.dir / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.remote)], check=True)
        silent = contextlib.redirect_stdout(io.StringIO())
        silent.__enter__()
        self.addCleanup(silent.__exit__, None, None, None)

    def open(self, name):
        folder = self.dir / name
        state_branch.open_branch(folder, str(self.remote))
        return folder

    def save(self, folder, text=None):
        if text is not None:
            (folder / "state.json").write_text(text, encoding="utf-8")
        state_branch.save_branch(folder, sleep=lambda seconds: None)

    def on_branch(self, name):
        return subprocess.run(
            ["git", "-C", str(self.remote), "show", f"state:{name}"],
            capture_output=True, text=True, check=True,
        ).stdout

    def test_the_branch_is_created_and_read_again(self):
        first = self.open("first")
        self.save(first, "one")
        second = self.open("second")
        self.assertEqual((second / "state.json").read_text(), "one")

    def test_saving_without_changes_or_without_a_file_is_fine(self):
        folder = self.open("a")
        self.save(folder)
        self.save(folder, "one")
        self.save(folder)
        self.assertEqual(self.on_branch("state.json"), "one")

    def test_a_commit_by_someone_else_is_kept(self):
        run = self.open("run")
        owner = self.open("owner")
        (owner / "config.yaml").write_text("settings", encoding="utf-8")
        state_branch._git(owner, "add", "config.yaml")
        state_branch._git(owner, "commit", "-q", "-m", "settings")
        self.save(owner)
        self.save(run, "from the run")
        self.assertEqual(self.on_branch("config.yaml"), "settings")
        self.assertEqual(self.on_branch("state.json"), "from the run")

    def test_the_run_wins_over_another_state(self):
        base = self.open("base")
        self.save(base, "old\n")
        run, other = self.open("run"), self.open("other")
        self.save(other, "other\n")
        self.save(run, "from the run\n")
        self.assertEqual(self.on_branch("state.json"), "from the run\n")

    def test_a_push_that_keeps_failing_is_an_error(self):
        folder = self.open("a")
        self.remote.rename(self.dir / "gone.git")  # nothing to push to
        waits = []
        (folder / "state.json").write_text("x", encoding="utf-8")
        with self.assertRaises(state_branch.BranchError):
            state_branch.save_branch(folder, sleep=waits.append)
        self.assertEqual(waits, [2, 4, 8, 16])

    def test_an_unreachable_repository_is_not_taken_for_a_missing_branch(self):
        with self.assertRaises(state_branch.BranchError):
            state_branch.open_branch(self.dir / "a", str(self.dir / "no-such.git"))

    def test_the_command_fails_with_status_1(self):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            code = state_branch.main(
                ["open", str(self.dir / "a"), "--remote", str(self.dir / "no-such.git")]
            )
        self.assertEqual(code, 1)
        self.assertIn("::error::", errors.getvalue())

    def test_the_token_goes_only_into_the_environment(self):
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "sentinel"}, clear=True):
            env = state_branch._environment()
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertNotIn("sentinel", " ".join(env.get(k, "") for k in env if k.startswith("GIT_")))
        self.assertTrue(env["GIT_CONFIG_VALUE_0"].startswith("AUTHORIZATION: basic "))


class MaskTests(unittest.TestCase):
    # base64 of "x-access-token:sentinel"
    VALUE = "eC1hY2Nlc3MtdG9rZW46c2VudGluZWw="

    def output(self, env, calls=1):
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(state_branch, "_masked", set()), \
                contextlib.redirect_stdout(out):
            for _ in range(calls):
                git_env = state_branch._environment()
        return out.getvalue(), git_env

    def test_github_is_told_to_hide_the_header_value_once(self):
        out, env = self.output(
            {"GITHUB_ACTIONS": "true", "GITHUB_TOKEN": "sentinel"}, calls=3
        )
        self.assertEqual(out, f"::add-mask::{self.VALUE}\n")
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], f"AUTHORIZATION: basic {self.VALUE}")

    def test_nothing_is_printed_outside_github_actions(self):
        out, _ = self.output({"GITHUB_TOKEN": "sentinel"})
        self.assertEqual(out, "")

    def test_nothing_is_printed_without_a_token(self):
        out, _ = self.output({"GITHUB_ACTIONS": "true"})
        self.assertEqual(out, "")


class NotifyTests(unittest.TestCase):
    URL = "https://github.test/o/r/actions/runs/1"

    def run_notify(self, *args, env=None):
        server = FakeTelegram()
        env = (
            {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_APPROVAL_CHAT_ID": str(CHAT_ID)}
            if env is None else env
        )
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(notify, "TelegramBot", lambda t: TelegramBot(t, opener=server)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = notify.main([self.URL, *args])
        self.assertNotIn("sentinel-token", out.getvalue())
        return code, server.sent("sendMessage")

    def test_without_a_settings_file_the_notice_is_sent_in_english(self):
        # The first run: there is no config.yaml on the state branch yet.
        code, sent = self.run_notify("--config", "no-such-file.yaml")
        self.assertEqual((code, len(sent)), (0, 1))
        expected = TEXTS["en"]["run_failed_notice"].format(url=self.URL)
        self.assertEqual(sent[0]["text"], expected)

    def test_a_broken_settings_file_gives_english_too(self):
        broken = str(ROOT / "tests" / "fixtures" / "invalid_syntax.yaml")
        code, sent = self.run_notify("--config", broken)
        self.assertEqual(code, 0)
        self.assertIn("The scheduled news run failed", sent[0]["text"])

    def test_the_language_of_the_settings_is_used(self):
        code, sent = self.run_notify(
            "--config", str(ROOT / "config.yaml"), "--state-not-saved"
        )
        self.assertEqual(sent[0]["text"].count(self.URL), 1)
        self.assertIn("NOT saved", sent[0]["text"])

    def test_without_secrets_nothing_is_sent(self):
        code, sent = self.run_notify(env={})
        self.assertEqual((code, sent), (1, []))


if __name__ == "__main__":
    unittest.main()
