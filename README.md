# ai-news-automation-kit

A small, configurable news-to-post automation. It reads RSS and Atom feeds,
drafts a post for each new item (with an AI model where the source allows it,
otherwise headline and link), asks a person to approve the draft in Telegram and
publishes the approved posts to a Telegram channel. It
runs on GitHub Actions, started by hand or on a schedule that you turn on, with
no server and no database, and one
`config.yaml` file adapts it to a different topic.

It is written in Python, with two direct dependencies (PyYAML and the Anthropic SDK).

## How it works

```
started by hand, or on a schedule (GitHub Actions)
        |
   collect   read the feeds, drop seen and duplicate items,
        |    apply word filters and limits
    draft    the AI model writes a short text; code adds the source,
        |    the link and the AI label
   approve   read the button presses, send new drafts to a private
        |    Telegram chat with Approve and Reject buttons
   publish   send approved posts to the channel (at most 3 per run
             in the workflow)
```

- A button press takes effect at the next run, not at once.
- A draft that nobody approves or rejects is removed from the queue after 7 days,
  by the next collection run. The run log counts it; no Telegram message is sent.
- The state (seen items, approval queue, Telegram offset) is a `state.json` file
  on a separate branch named `state`.
- The first run on GitHub Actions only remembers what the feeds list, so old news is not
  drafted.
- A post is headline and link only, with no model call, when the source does not
  allow rewriting, when there is no API key or when there is too little text to
  write from. The same happens when the model refuses, says the text is unclear,
  or keeps giving unusable answers.
- Temporary feed download failures are retried, up to 3 attempts.

## Safety

- **Secrets** are read from environment variables, never from `config.yaml`. In
  the cloud they are GitHub repository secrets; on your computer they are in a
  `.env` file that Git ignores.
- **Private repository for the cloud run.** The workflow asks GitHub whether the repository is
  private and stops if it is not, because the run keeps drafts and logs. The
  private repository protects what is kept on GitHub only: feed text of sources
  that allow rewriting is sent to Anthropic to write and check posts, and drafts
  are sent through Telegram.
- **Human approval.** With `approval: manual` (the default) only approved posts
  are published, and only presses from the approval chat count. The workflow refuses
  any other approval mode.
- **Protection against double posts.** A post is marked "publishing" before it is
  sent, and an unclear result is not retried automatically; you check the channel
  and decide. In the cloud the mark is saved to the `state` branch only after the
  step, so a crashed, cancelled or unsaved run can still publish a post twice,
  possibly without a notice; see
  [the scheduled run guide](docs/scheduled-run.md#do-not-cancel-a-running-job).
- **AI label.** Every post contains the link to the original. A post whose text
  the model wrote also carries the label "Prepared with AI".
- **Feed text is treated as data.** The model is told not to follow instructions
  found in it, and an answer that contains a link is rejected. This lowers the
  risk but is not a guarantee.

## Fact check

After the model writes a post, a second model call compares it with the text it
was written from. It lists the claims of the post and quotes the passage that
supports each one. The program then looks every quote up in the text the feed
provided (the article text or only its summary, never the web page) or in the
title, ignoring differences in spaces, quotation marks and letter case. A claim
whose quote is not found, or is shorter than 12 characters, counts as not
confirmed, whatever the model said. This checks the post against the source, not
against reality.

The result is only shown on the approval card. It does not block or change
publishing: a post marked "doubt" can still be approved, and it is published like
any other.

Be clear about what this proves. **A quote that is found proves only that the
words are in that text, not that they support the claim correctly.** Whether
the quote supports the claim is the judgment of the model, which can be wrong.
The list of claims is made by the model too, so it can miss one. The check can
lower the number of errors that get through, but does not exclude them, and it
does not replace a person: read each draft against the original.

It is on by default and adds one paid call for each post the model writes. With
Claude Sonnet 5.5, a post cost about $0.014 with the check and about $0.0056
without it. This was measured on three articles only, a small sample. Set
`fact_check: false` to turn the check off. Posts of headline and link are not checked.
Without the full article, the card says that the post was checked against the
feed summary only. If the check fails, the card says it is unavailable and the
post goes on as usual.

## Quick start

### Check the settings on your computer

No keys are needed for this. The commands are for Windows PowerShell, from the
project folder. The workflow uses Python 3.12.

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m unittest
.venv\Scripts\python.exe -m news_kit --config config.yaml
```

The last command prints the number of sources and the publisher type. To use your
own feeds, copy `config.yaml` to `config.local.yaml` (ignored by Git), edit it and
check it:

```powershell
.venv\Scripts\python.exe -m news_kit --config config.local.yaml --check-config
```

The file in the repository is a demo with two public sources.

### Run it in the cloud

Make **your own private copy** of the code:

1. On the page of this repository press **Use this template**, then **Create a
   new repository**.
2. Choose **Private** and create it.

Do not use **Fork**: a fork of a public repository stays public. The workflow
checks this and stops with an error in a public repository.

In your copy, add the secrets, run the workflow once to create the `state` branch
and add your `config.yaml` to that branch. The full steps, and how to turn on a
schedule, are in [docs/scheduled-run.md](docs/scheduled-run.md). Everyday tasks
are in [docs/how-to.md](docs/how-to.md). The workflow in this repository has no
schedule: it starts only by hand.

| Secret | What it is |
|---|---|
| `TELEGRAM_BOT_TOKEN` | the token of your Telegram bot |
| `TELEGRAM_APPROVAL_CHAT_ID` | the id of your private chat with the bot |
| `TELEGRAM_CHANNEL_ID` | the channel; the bot must be allowed to post there |
| `ANTHROPIC_API_KEY` | the key for the AI model (paid); without it posts are headline and link |

## Settings

```yaml
sources:
  - name: Example News
    url: https://example.com/feed.xml
    terms_url: https://example.com/terms
    rewrite_allowed: false
    enabled: true

filters:
  include: []
  exclude: []

max_per_run: 5
style: "Short, neutral, factual. One or two sentences."
model: claude-sonnet-5-5
effort: medium
approval: manual
language: en

publisher:
  type: telegram
```

| Field | Meaning | Default |
|---|---|---|
| `sources[].name` | name shown in the source line of a post | required |
| `sources[].url` | RSS or Atom feed, `http` or `https` | required |
| `sources[].terms_url` | page with the source's terms, for your records | required |
| `sources[].rewrite_allowed` | `true` lets the model write from the feed text | `false` |
| `sources[].enabled` | `false` stops downloading the feed; queued entries stay | `true` |
| `filters.include`, `filters.exclude` | words searched in the title and description | empty |
| `max_per_run` | most new items taken in one run | required |
| `style` | writing instruction for the model | required |
| `model` | Anthropic model name | required |
| `effort` | how much the model may think: `low` or `medium` | `medium` |
| `fact_check` | check each post the model wrote and show the result on the approval card | `true` |
| `check_model` | model name for the check; the check always uses effort `low` | same as `model` |
| `approval` | `manual`; `auto` is accepted by the file check, but automatic publishing is not implemented | `manual` |
| `language` | language of the bot's buttons and notices, `en` or `ru`; posts follow the language of the headline | `en` |
| `publisher.type` | `telegram`; `threads` is accepted by the file check but cannot publish yet | required |
| `labels.source`, `labels.prepared_with_ai` | texts the program adds to a post | `Source:`, `Prepared with AI` |
| `post_max_chars` | length limit of a post | 4096 for Telegram |
| `min_summary_chars` | with less text than this the model is not called | 50 |
| `publish_max_per_run` | most posts published in one run | 5 |
| `max_age_days` | older news is not queued; 0 turns this off | 3 |

## How the model was chosen

Four variants wrote a post for the same 8 recent items of one source: Claude
Haiku 5.5 and Claude Sonnet 5.5, each at effort `low` and `medium`.

| Variant | Cost of 8 drafts (USD) | Result |
|---|---|---|
| Haiku, low | 0.0029 | 8 drafts |
| Haiku, medium | 0.0058 | 8 drafts, a second call was needed for 2 |
| Sonnet, low | 0.0484 | 8 drafts |
| Sonnet, medium | 0.0472 | 7 drafts, 1 item judged unclear (headline and link) |

### The author's manual check

The author compared all 8 drafts of each variant with the full article texts.

| Variant | Significant errors | Notes |
|---|---|---|
| Sonnet, medium | none | the only variant that answered "the text is unclear" where the article was unclear |
| Sonnet, low | 1 | a person's job title |
| Haiku, low | 2 | the publication's opinion stated as fact; a wrong job title |
| Haiku, medium | none | minor inaccuracies (a shortened organisation name, a weak opening); 2 repeated calls |

**Choice: Sonnet 5.5 with effort `medium`, for accuracy.** It cost about the same
as Sonnet at `low`, because Sonnet used no thinking tokens in any of its 16
drafts.

Read this with care:

- The sample is very small: 8 items from one source.
- One person did the check, by hand. It is not an automated or blind evaluation.
- With no thinking tokens used, this sample does not show that effort `medium`
  itself makes Sonnet more accurate than `low`.

Haiku was much cheaper and remains a setting away. To repeat the comparison on
your own feeds, run `python -m news_kit.compare --config FILE`; it shows the
estimated cost, and calls the models only with `--run`.

## Status and plan

- **Working:** collecting, drafting, approval in Telegram, publishing to a
  Telegram channel and the run on GitHub Actions.
- **Planned:** publishing to Threads.
- **Keep in mind:** the model can make mistakes, so read each draft against the
  original before you approve it.

The tests use saved sample data and need no network and no real keys.

## Feeds and their terms

The terms of the demo sources, and of two sources that are not used, are in
[docs/source-terms.md](docs/source-terms.md).

You are responsible for following the terms of every source you add. Read them
before you publish, and set `rewrite_allowed: true` only when a source clearly
allows rewriting. `terms_url` records where the terms are; the program does not
read or check them. A license may ask for more than a post contains: for example,
posts do not include the author's name or a link to a license, or say that the
text was changed.

## Adding a new platform (for example Threads)

This is a description of what is possible. Only the Telegram publisher exists.

Publishing is kept apart from the rest of the program:

- `news_kit/publisher.py` decides which approved posts are sent, saves the state
  before and after each send and handles refusals and unknown outcomes.
- `news_kit/telegram.py` is the only module that talks to the Telegram Bot API
  and knows the bot token. It is also used for approval.
- `run_publish_command` in `news_kit/__main__.py` reads the secrets and connects
  the two.

Collecting, drafting and approval do not send anything to the channel. To add a
platform you would:

1. Write a client module for its API, using the official documentation. Keep its
   token in an environment variable.
2. Add a publisher that keeps the same rules: save "publishing" before the
   request, never send again by itself when the outcome is unknown.
   `publisher.py` now uses Telegram calls and errors, so it has to be split or
   copied.
3. Choose it by `publisher.type` in `run_publish_command`, and let
   `check_scheduled` in `news_kit/config.py` accept it.
4. Check the length limit. `publisher.type: threads` is already accepted by the
   file check, with a default limit of 500 characters, but it cannot publish.
5. Add the secret to `.env.example` and to the "Publish" step of the workflow.
6. Add tests with a fake server: no network, no real token.

Threads also has its own limits on the number of posts and links, and its access
token has to be refreshed. Check the official documentation for the current
values.

## Known gaps

- Posts from sources under a Creative Commons Attribution (CC BY) license have no
  line with the author and a link to the license, and do not say that the text
  was changed.
- A button press can be lost: in two runs the program received no updates for
  presses that were made. The cause is not known. The "Approval in Telegram" step
  logs a `Presses` line; see [docs/how-to.md](docs/how-to.md#read-the-log-of-a-run).
- The U.S. Bureau of Labor Statistics (BLS) blocks the collector (HTTP 403). The
  cause is not known.

## License

The code is under the MIT License, see [LICENSE](LICENSE). The terms of the feeds
are separate: see [docs/source-terms.md](docs/source-terms.md).
