# Running on GitHub Actions

The workflow "News run" (`.github/workflows/news-run.yml`) collects news, writes
drafts, reads your button presses, sends new drafts for approval and publishes at
most 3 approved posts. It starts only by hand until you
[turn on a schedule](#turn-on-a-schedule-in-your-private-copy).

The repository must be **private**. The run keeps draft texts on the `state`
branch and prints titles and links in its logs, and it refuses to start in a
public repository. That check does not hide what is already there: never make
your copy public.

To make the copy, press **Use this template** → **Create a new repository** on
the page of the public repository and choose **Private**. Do not fork it: a fork
of a public repository stays public.

## Set up

### 1. Secrets

On github.com open the repository, then **Settings → Secrets and variables →
Actions → New repository secret**. Add one secret at a time:

| Name | Value |
|---|---|
| `TELEGRAM_BOT_TOKEN` | the bot token |
| `TELEGRAM_APPROVAL_CHAT_ID` | the id of your chat with the bot |
| `TELEGRAM_CHANNEL_ID` | `@name` of the channel, or its number starting with `-100`. Start with a test channel |
| `ANTHROPIC_API_KEY` | a separate key for this run |

For the Anthropic key, create a separate workspace in the Claude Console, set a
spend limit on the workspace and create the key inside it.

### 2. First run: create the `state` branch

Open the **Actions** tab → **News run** → **Run workflow** → branch `main` → leave
both fields empty → **Run workflow**.

This first run is expected to fail at "Check the settings file". It creates the
`state` branch, and you get a failure notice in Telegram, which also shows that
the bot secrets work.

### 3. Add the settings file

1. Open the **Code** tab.
2. Press the branch button above the file list (it says `main`) and choose `state`.
3. Press **Add file → Create new file**.
4. Type the file name `config.yaml` (exactly this name).
5. Paste your real settings (for example, the text of your local
   `config.local.yaml`). The file must contain no keys or tokens.
6. Press **Commit changes…**, keep **Commit directly to the `state` branch**, and
   confirm.

The settings need real feeds (not `example.com`), `publisher.type: telegram` and
`approval: manual`. Each source needs `terms_url`. Before you publish to a real
audience, check what each source asks for: for example, a Creative Commons
license usually requires the author's name and a link to the license, which the
posts do not have yet.

To change the settings later, open `config.yaml` on the `state` branch and press
the pencil button. Do not edit `state.json`.

### 4. Second run

Start the workflow again. The first run that reads the feeds only remembers what
they list now and queues nothing, so the AI model is not paid for old news. Later
runs make drafts of newer items. News older than `max_age_days` (default 3) is
never queued.

A good run is green, and its steps show lines such as `Collected: 2 items`,
`Approval: … 2 sent for approval` and `Publish: 0 published`.

## Turn on a schedule in your private copy

The workflow has no schedule, so without this step it starts only by hand. Do it
after a manual run has succeeded.

1. In your private copy open `.github/workflows/news-run.yml` on the `main`
   branch and press the pencil button.
2. Find the line `on:` and paste these two lines right below it, above
   `workflow_dispatch:`. Keep the spaces at the start of each line.

```yaml
  schedule:
    - cron: "17 */4 * * *" # UTC, away from the busy start of the hour
```

3. Commit the change to `main`.

The result looks like this:

```yaml
on:
  schedule:
    - cron: "17 */4 * * *" # UTC, away from the busy start of the hour
  workflow_dispatch:
```

This starts a run at 00:17, 04:17, 08:17, 12:17, 16:17 and 20:17 UTC
(Coordinated Universal Time). The every-4-hours schedule has been running in the
author's private repository since December 16, 2026, and its scheduled runs
succeed. GitHub starts them 35 to 50 minutes late, which is normal. A fresh copy
made with **Use this template** has not been tested separately, so check the
**Actions** tab after you turn the schedule on.

- GitHub may start a scheduled run late when many workflows are running,
  especially at the start of an hour. If the load is high enough, some queued
  runs are dropped.
- The schedule works only from the workflow file on the default branch (`main`).
- A scheduled run has no input fields, so the two steps for stuck posts are
  skipped.
- Every run can make paid calls to the AI model.

To pause the runs, open the **Actions** tab, choose **News run** in the left
sidebar, press the **...** button and choose **Disable workflow**. **Enable
workflow** on the same page turns it back on. A disabled workflow cannot be
started by hand either.

To stop only the schedule and keep manual runs, remove the two lines again.

## Turning a source off

A source in `config.yaml` can have `enabled: false` (the default is `true`). Its
feed is then not downloaded, and the log says `Source 'X' is disabled, skipped.`
when it would have been. Entries it already queued stay: they are sent for
approval and published as usual. One that has no draft yet is drafted from the
short description saved in the queue, without the article text. If every source
is disabled, the collect step does nothing and succeeds, and `--check-config`
passes with a warning. After you turn a source on again, its news not older than
`max_age_days` that was never seen can be queued.

For the run on GitHub Actions, change `config.yaml` on the `state` branch.

## Model and effort

Two lines in `config.yaml` choose the AI model:

- `model`: `claude-sonnet-5-5` (the default in the example file) or
  `claude-haiku-5-5`, which is much cheaper.
- `effort`: `low` or `medium` (the default, also when the line is missing). It
  sets how much the model may think before it answers. Thinking is billed as
  output.

In a small comparison on 8 items of one source, one Sonnet draft cost about
$0.006 and one Haiku draft about $0.0004 to $0.0007. With the fact check, a
Sonnet post cost about $0.014, measured on three articles only. These samples
are very small: your costs can differ.

If the first answer cannot be used (cut off at the token limit, empty, too long
or with a link), the program asks once more and writes a line that starts with
`Retry for item` to the log. The second call is billed too.

The run on GitHub Actions reads `config.yaml` from the `state` branch, not from
`main`:
change the two lines there.

## Using it

- A button press in Telegram takes effect at the next run, not at once. With a
  schedule that can be hours. To apply it sooner, start a run by hand.
- Telegram keeps a press for 24 hours. If no run happens for longer, the drafts
  are sent again. A draft that nobody approves or rejects is removed from the
  queue after 7 days; the run log counts it, and no Telegram message is sent.
- Do not run `--approve` or `--publish` on your computer with the same bot: your
  computer would take the button presses away from the workflow, and it has
  its own state, so it could publish a post again.

## Feed downloads

A feed download that fails for a temporary reason (a timeout, a connection error,
an HTTP 5xx or 429 answer) is tried up to 3 times, with pauses of 3 and 8
seconds; other 4xx answers such as 403 or 404 are not retried. One attempt lasts
at most 25 seconds, so one source takes at most about 90 seconds. Each retry
writes a line that starts with `Retry for source` to the log. If all attempts
fail, the source is skipped with a warning, and if no source can be read the run
fails and the state is not changed.

## Do not cancel a running job

A post is published twice if Telegram receives it but the record of that is lost.

The run saves the state to the `state` branch after each stage. During publishing
the record ("sending", then "published") is first written on GitHub's temporary
machine and reaches the branch only when the step ends. **The window is the time
from the first post being sent until that save succeeds**: usually seconds,
longer if the save has to be retried.

A duplicate can happen if in that window the machine breaks, the job is
force-cancelled, or all tries to save the state fail. GitHub's documentation does
not say whether the state is still saved when the whole job reaches its time
limit (25 minutes), so treat that case as a risk too. So:

- Do not press **Cancel workflow** on a running job.
- If a notice says the state was **not saved**, do not start another run. Open
  the channel and see which posts are there, then open `state.json` on the
  `state` branch and ask for help before changing anything.

If a run stops while sending one post and the state is still saved, the next
run does not send that post again. You get a notice with its id. Look at the channel, start the workflow by
hand and put the id into `mark_published` (the post is there) or `retry_publish`
(it is not).

## When something fails

The run turns red and the bot sends a short message with a link to the run, if
the bot secrets work. No message comes if GitHub does not start the run at all,
or if it breaks before the code is downloaded.

Do not rely on GitHub emails: they depend on your notification settings, may go
to spam and, for scheduled runs, go to the user who last changed the `cron` line.
Open the **Actions** tab from
time to time and check that the latest run is recent and green.
