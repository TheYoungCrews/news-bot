# Lotus news bot

A Slack bot that reads crypto news feeds every 15 minutes, asks an LLM which stories
matter to the Lotus Labs team, and posts only those to the team's `#news` channel. The
team reacts 👍 or 👎, and every later run feeds those reactions back into the filter.

Lotus Labs is building an onchain credit protocol. The team already lives on crypto
Twitter, so a news channel is only worth reading if it's short: lending venues changing,
exploits and how they worked, curator and risk-manager moves, stablecoin and tokenization
plumbing, regulation once it's final. Piping the raw feeds into Slack gets you mostly
price recaps, ETF flows and executives giving quotes. The filter's bar is one line in
[`scope.md`](scope.md): post a story only if it would change a decision, pitch, risk
assumption or competitive read this week. The rules ask for six posts a day at most, fewer
at weekends, and the code enforces a hard daily cap.

## How a run works

1. Fetch the four enabled feeds in [`feeds.json`](feeds.json) (CoinDesk, The Block, The
   Defiant, SEC press releases) and drop anything already seen or older than 36 hours.
2. Send what's left to the LLM in batches of 12, with three kinds of context: the
   editorial rules in `scope.md`, the last 10 stories posted (so it doesn't repeat one in
   different words), and the team's newest 8 thumbs-down and 4 thumbs-up stories.
3. The model returns post or skip and a priority for each story. Then code applies the
   checks the model kept getting wrong:
   - headlines built on "X says", "proposes" or "weighs a plan" drop to the lowest
     priority, because two rounds of rewording the rules didn't stop them
   - the same story from two outlets posts once, even when the headlines share few words
   - a daily budget and a per-run cap, so one busy news hour can't flood the channel
4. Post each survivor as a headline, link and preview card.
5. Save what was seen and posted for the next run. Each run also reads the reactions on
   the last three days of posts, which is where step 2's feedback comes from.

On Mondays the bot also posts a recap: how many stories went out, which got reactions, the
top keeps, the thumbs-downs, and the stories nobody has rated yet.

## Does the feedback loop work

Each week someone (in practice, a scheduled Claude Code session) reads the reactions,
looks for a pattern that repeats across two or more stories, and tightens the wording of
the rule that let them through. Those edits have to make `scope.md` sharper, never
longer: it's resent with every LLM call, so each added sentence costs tokens on every
batch, forever. The policy is in [`docs/scope-review.md`](docs/scope-review.md) and each
week's numbers and edits are in [`docs/review-log.md`](docs/review-log.md).

The numbers so far: in the week of October 5, 9 of the 18 posts the team reacted to got a
thumbs-down, mostly regulatory proposals and executives talking. After the October 6
changes (stricter wording plus the code-level check in step 3), the seven weeks from late
October through December 7 had 1 thumbs-down out of 19 reactions. Reactions also got rarer
over that stretch, so read it as fewer complaints, not proof of a better filter.

## Design choices

- **Standard library only.** `newsbot.py` imports nothing outside Python itself, so the
  GitHub Actions job has nothing to install and no dependencies to keep updated.
- **Editorial rules in plain English.** Changing what posts means editing a sentence in
  `scope.md`, not code. Anyone on the team can do it.
- **LLM for judgment, code for the rest.** The model decides whether a story matters. Code
  handles what has to be exact: duplicates across batches and outlets, the daily budget,
  and the language patterns the team kept rejecting.
- **A size budget on the prompt.** On September 22 a run of edits, plus a bug that stored
  `scope.md` as its own base64 text, pushed the prompt past the LLM provider's per-minute
  token limit, and every call failed until it was fixed that day. `scope.md` now has a
  hard size budget, and the code trims older context rather than send an oversized prompt.
- **A git branch as the database.** State (what's been seen and posted, the team's
  reactions) is one JSON file on the `bot-state` branch, encrypted because the repo is
  public. No server, no database.
- **Public rules, private context.** The rules are in this repo. Company plans and partner
  names live in a repo secret that's appended at runtime.
- **Fails loudly.** A feed down for 24 runs in a row, the filter failing 3 runs in a row,
  or a crash each tag the owner in Slack, at most once every 12 hours per problem. If the
  bot token stops working, posts go out through a webhook and an alert says the feedback
  loop is blind. Setting `PAUSED=true` stops everything without a deploy.
- **Any LLM provider.** Works with any OpenAI-compatible API (Groq, Gemini, xAI,
  OpenRouter) or Anthropic's, with a fallback list of models. It runs on Groq.
- **An outside scheduler.** GitHub's own cron skipped runs and ran hours late on weekends,
  so an external cron service triggers the workflow every 15 minutes instead.

## Files

| File | What it is |
|---|---|
| [`newsbot.py`](newsbot.py) | The bot. Start at `posting_run`, which reads top to bottom as the steps above |
| [`scope.md`](scope.md) | Editorial rules, sent to the LLM every run |
| [`feeds.json`](feeds.json) | News sources; set `enabled` to false to pause one |
| [`test_newsbot.py`](test_newsbot.py) | Unit tests, no network needed |
| [`.github/workflows/newsbot.yml`](.github/workflows/newsbot.yml) | The scheduled job: load state, run, save state |
| [`.github/workflows/checks.yml`](.github/workflows/checks.yml) | Compile, JSON and test checks on every PR |
| [`docs/`](docs) | The `scope.md` editing policy and the weekly review log |

## Running it

Locally, with no Slack and no API key:

```
python3 -m unittest test_newsbot
python3 newsbot.py --dry-run --backfill-hours 24 --stub-llm
```

`--stub-llm` swaps the LLM for a keyword match, to test the plumbing. Drop it and set
`LLM_API_KEY` (plus `LLM_BASE_URL` and `LLM_MODEL` for a provider other than Gemini) to see
the real filter's verdict on every story from the last 24 hours. `--feeds-dir <dir>` reads
saved feed files instead of fetching.

To run your own copy, fork the repo, add the secrets and variables below, and trigger the
`news-bot` workflow from an external scheduler (or add a `schedule:` to the workflow). The
first run only records what's already in the feeds, so it doesn't post a backlog.

**Secrets**

| Name | |
|---|---|
| `LLM_API_KEY` | Key for the LLM provider |
| `SLACK_BOT_TOKEN` | `xoxb-` token with `chat:write` and `reactions:read`; the bot must be in the channel |
| `SLACK_CHANNEL_PROD`, `SLACK_CHANNEL_TEST` | Channel IDs for each target |
| `SLACK_WEBHOOK_PROD`, `SLACK_WEBHOOK_TEST` | Fallback webhooks; they post but can't read reactions |
| `STATE_KEY` | Encrypts the state file. Any long random string. If it's lost, runs fail until you delete the `bot-state` branch, which resets state |
| `ALERT_USER` | Slack member ID to tag when something breaks |
| `SCOPE_PRIVATE` | Optional context appended to `scope.md` |

**Variables:** `TARGET` (`prod` or `test`), `PAUSED`, and optional tuning such as
`LLM_BASE_URL`, `LLM_MODEL`, `MAX_POSTS_PER_DAY` and `MAX_POSTS_PER_RUN`. The full list is
at the top of `newsbot.py`.

**Operating it** from the workflow's manual run form:

- `dry_run` off and `backfill_hours` set to `test` reposts the last story, to check Slack is wired
- `post_url` posts one story right away, skipping the filter
- `repost` and `delete` take part of a posted story's title
- `weekly_review` posts the Monday recap on demand

Built by Crews Enochs with [Claude Code](https://claude.com/claude-code).
