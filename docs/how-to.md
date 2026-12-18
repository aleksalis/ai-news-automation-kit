# How to

Short instructions for a project that already runs on GitHub Actions. For the
first set up see [scheduled-run.md](scheduled-run.md).

## Edit the settings

The run on GitHub Actions reads `config.yaml` from the `state` branch, not from
`main`.

1. On github.com open the repository, on the **Code** tab.
2. Press the branch button above the file list (it says `main`) and choose `state`.
3. Open `config.yaml` and press the pencil button.
4. Make the change, press **Commit changes…** and commit directly to `state`.

The next run uses the new settings. If the file has a mistake, the step "Check
the settings file" fails and says what is wrong. Do not edit `state.json`, and
never put keys or tokens into `config.yaml`.

## Add a source

Add a block under `sources:`, with the same indentation as the others:

```yaml
  - name: Another Source
    url: https://example.com/other.xml
    terms_url: https://example.com/other-terms
    rewrite_allowed: false
```

Read the source's terms first. Set `rewrite_allowed: true` only if they clearly
allow rewriting. The next run can queue the new source's recent items (not older
than `max_age_days`, at most `max_per_run` items in a run for all sources
together), and drafts from the AI model are paid.

## Turn a source off or on

Add `enabled: false` to its block; remove the line or set `true` to turn it on.
Entries already in the queue stay. Reject the ones still waiting for a decision
if you do not want them; already approved ones will be published.

## Change the style, model or language

| Line in `config.yaml` | Example | Changes |
|---|---|---|
| `style:` | `"Short, neutral, factual."` | how the model writes |
| `model:` | `claude-haiku-5-5` | which model writes (cheaper in this example) |
| `effort:` | `low` | how much the model may think |
| `language:` | `ru` | the bot's buttons and notices, not the posts |

A change applies to drafts written after it. Existing drafts stay as they are.

## Read the fact check

The approval card of a post the model wrote has one or two extra lines:

| Line on the card | Meaning |
|---|---|
| `Fact check: passed, 4 of 4 claims found in the article` | each claim has a quote that is in the text from the feed or in the title |
| `Fact check: doubt, 1 of 4 claims not confirmed: ...` | compare the named claims with the original |
| `Fact check: unavailable` | the check failed; judge the post yourself |
| `Checked against the feed summary only.` | there was no full article text |

"Article" on the card means the text the feed provided, never the web page. The
check compares the post with the source, not with reality.

The check blocks nothing: whatever the card says, the post is published if you
approve it. "Passed" does not mean the post is right: a quote can be in the
article and still not support the claim. Read the original before you approve. The step "Write
drafts" logs one line with the counts, for example
`Fact check: 3 checked, 2 ok, 1 doubt, 0 unavailable`, followed by the tokens it
used.

The check is a second paid call for each such post. With Claude Sonnet 5.5, a
post cost about $0.014 with the check and about $0.0056 without it (measured on
three articles only, a small sample). To turn the check off, add
`fact_check: false` to `config.yaml`; to check with another model, add
`check_model:`. The model must support the `effort` setting. A draft that was
written earlier is not checked afterwards.

## Change how often it runs

The workflow has no schedule until you add one:
[Turn on a schedule](scheduled-run.md#turn-on-a-schedule-in-your-private-copy).
The schedule is in the code, not in `config.yaml`: the `cron:` line in
`.github/workflows/news-run.yml` on the `main` branch. `17 */4 * * *` means minute
17 of every 4th hour, in UTC (Coordinated Universal Time). For every 6 hours use
`17 */6 * * *`.

Telegram keeps a button press for 24 hours, so run more often than that.

## Pause the schedule

Open the **Actions** tab, choose **News run**, press the **…** button and choose
**Disable workflow**. **Enable workflow** turns it back on. While disabled it
cannot be started by hand either.

## Read the log of a run

1. Open the **Actions** tab, choose **News run** and open a run.
2. Open the job `run`, then a step: "Collect news", "Write drafts", "Approval in
   Telegram" or "Publish".

The step "Approval in Telegram" has a line like this:

```
Presses: 1 updates received, 1 button presses, 1 matched, 0 dropped (wrong chat 0, unreadable 0, unknown entry 0, already decided 0, other message 0, unknown button 0)
```

- `updates received`: what Telegram returned since the last run.
- `button presses`: how many of them were presses.
- `matched`: presses that fit an entry waiting for a decision.
- `dropped`: presses that did not count, with the reason.

If you pressed a button and the line shows 0 updates, check that nothing else
reads updates from the same bot, such as the program running on your computer.
A press older than 24 hours is gone.

## When a run is red

1. Do not cancel a running job or start several runs in a row.
2. If a notice says the state was **not saved**, do not start another run. Follow
   [Do not cancel a running job](scheduled-run.md#do-not-cancel-a-running-job).
3. Otherwise open the run and find the first step with a red mark. Read its last
   lines.

| Step or message | What to check |
|---|---|
| "Refuse to run in a public repository" | the repository must be private |
| "Check that the secrets are set" | add the secret it names |
| "Check the settings file" | fix `config.yaml` on the `state` branch |
| `no source could be read` | the feed address; if the site was only down, wait for the next run |
| "Write drafts": `Model API error` | the API key, the model name and your spend limit |
| "Approval in Telegram" or "Publish" | the bot token, the chat and channel ids, and the bot's right to post |

After the fix, start a run by hand: **Actions** → **News run** → **Run workflow**.

## Repeat or close a stuck post

If it is not known whether a post reached the channel, the program does not send
it again. This relies on the state having been saved. The bot sends you a notice with the entry id, and the "Publish" step
warns about it. **Look at the channel first.**

Then open **Actions** → **News run** → **Run workflow** and put the id into one
field:

| What you see in the channel | Field | What happens |
|---|---|---|
| the post is there | `mark_published` | it is recorded as published |
| the post is not there | `retry_publish` | it goes back in line for publishing |

`retry_publish` also works for a post that Telegram refused. Publishing still
follows the limit of posts per run, so older approved posts can go first.

If you run the program only on your computer, the same actions are commands (use
the same `--state` file as for publishing):

```powershell
.venv\Scripts\python.exe -m news_kit --config config.local.yaml --mark-published ID
```

```powershell
.venv\Scripts\python.exe -m news_kit --config config.local.yaml --retry-publish ID
```

These commands change only your local state file, not the one on the `state`
branch.
