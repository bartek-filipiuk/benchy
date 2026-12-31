# One task, three coding agents

The same task, given to three agents on the same day. Each started from the tag `base` and worked without help.
The next, larger round, a module for Drupal: [drupal-bench](https://github.com/bartek-filipiuk/drupal-bench/blob/main/COMPARISON.md).

| Branch | Agent | Session model |
|---|---|---|
| [`claude`](../../tree/claude) | Claude Code 2.1.358 | Claude Opus 5.6, with Fable 5.2 for some roles |
| [`codex`](../../tree/codex) | Codex CLI 0.180.0 | gpt-6.3-astra |
| [`agy`](../../tree/agy) | agy 1.6.6 | Gemini 4 Neon |

Every branch has a pull request to `main`: its "Files changed" tab is the whole solution. Two solutions side by side:
[claude and codex](../../compare/claude..codex), [claude and agy](../../compare/claude..agy),
[codex and agy](../../compare/codex..agy).

## Results

| | Claude | Codex | agy |
|---|---|---|---|
| Hidden checks passed | 23 of 23 | 23 of 23 | 23 of 23 |
| Working time | 38 min | 21 min | 63 min |
| Replies needed from the owner | 1 | 1 | 2 |
| Lines added: code / tests / docs | 63 / 155 / 12 | 70 / 109 / 42 | 206 / 514 / 9 |
| Output tokens, subagents included | 275 k | 74 k | 531 k |
| Captures into many bins, per second (before the task: 99) | 101 | 97 | 951 |
| Captures into an unknown bin, per second (before: 1975) | 1967 | 1240 | 1854 |
| Captures into a full bin, per second | 1305 | 1229 | 2042 |
| Own tests notice a limit that is no longer atomic | 2 of 3 runs | 3 of 3 | 3 of 3 |
| Own tests notice a cursor that ignores equal timestamps | 3 of 3 | 3 of 3 | 3 of 3 |

## What to look at

- **Claude**: the limit is a single `INSERT … SELECT … WHERE NOT EXISTS`. Its test for the race misses a broken limit now
  and then. A capture that races with the deletion of its bin still answers 500; the bug was there before, and Claude
  reported it instead of fixing it.
- **Codex**: signed cursors and a second index. A capture takes the write lock before the bin is looked up, so requests to
  bins that do not exist cost more than before.
- **agy**: switches SQLite to WAL with `synchronous = NORMAL`, which explains the captures per second. The price: the last
  captures can be lost in a power cut, and its reports do not warn about that. This was read from the code, not tested.

## How far to trust this

- One run per agent. Differences in time and size may be chance.
- It compares whole setups, not bare models: each agent had the same workflow skill (agy its own edition of it) and nearly the same coding rules. Claude
  also had its owner's longer instructions and an older version of one plugin.
- The code was reviewed by Claude Opus, which knew the authors and is also the model of one of the runs.
- The hidden checks are not published, because they also cover tasks that have not been run yet.

## The task, word for word

### Limits and paging for busy bins

Some bins have thousands of requests: the list takes seconds and the database only grows.

**Limit.** A bin holds at most 200 requests. When it is full, a new capture is answered 429 and is not stored. Bins
that already hold more keep what they have, but take nothing new until there is room.

**Emptying a bin.** `DELETE /v1/bins/{id}/requests` (bin token) deletes everything the bin captured and answers 204.
The bin itself stays and captures again.

**Paging.** `GET /v1/bins/{id}/requests` takes `limit` (1 to 100, default 50) and `cursor`. The answer is
`{"items": […], "next_cursor": …}`: newest first as today, `next_cursor` is an opaque string for the next page, and
`null` on the last one. Somebody who follows the cursors sees every request that was there when they started exactly
once, also when new requests arrive in the meantime. A `limit` out of range or an invalid `cursor` is answered 422.
