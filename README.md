# Peer Review Bot & Slack Relay

[![CI Quality Gates](https://github.com/vicks1981/peer-review-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/vicks1981/peer-review-bot/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B%20(Stdlib%20Only)-3776AB?style=flat-square&logo=python&logoColor=white)](#requirements)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg?style=flat-square)](LICENSE)

Two small, independent, **zero-dependency Python standard-library tools** for safeguarded, unattended first-pass peer reviews—communicating strictly through an append-only JSONL outbox file.

- **`peer_review_bot`** — Polls an issue tracker for items assigned to you and awaiting review, sends each new item to a pluggable reviewer backend (any HTTP/LLM endpoint or local reviewer), saves extracted artifacts + raw responses without overwriting prior work, notifies you, and collision-safely archives finished items once they reach a done status.
- **`relay/relay.py`** — Optional deterministic Slack relay that consumes the bot's JSONL outbox and delivers messages to Slack (Incoming Webhook or Bot Token) with advisory locking, working-hours gating, at-least-once `.sent` confirmation, and atomic outbox rewrites.

> **Not a replacement for human review:** The bot prepares a structured first pass (e.g., SQL dry-run & rollback checks) so human reviewers start from verified context instead of a blank slate.

---

## Architecture

```mermaid
flowchart LR
    S["cron / launchd<br/>(POSIX sh wrapper)"] --> B["peer_review_bot<br/>(single-instance lock)"]
    B -- "poll review & done" --> T["Issue Tracker<br/>(REST query + statuses)"]
    B -- "review new items" --> R["Reviewer Interface<br/>(HTTP/LLM or DemoReviewer)"]
    B -- "archive done items" --> A["output/Processed/<br/>(collision-safe _1, _2)"]
    B -- "SLACK_BOT_TOKEN set" --> SL["Slack chat.postMessage"]
    B -- "OUTBOX_ENABLED=true" --> O["outbox.jsonl<br/>(append-only JSONL)"]
    B -- "optional local" --> D["Desktop (macOS/Linux)<br/>& stdout"]
    O --> RL["relay/relay.py<br/>(locked + atomic rewrite)"]
    RL -- "webhook / bot token" --> SL
    RL -- "confirmed lines" --> SN["outbox.jsonl.sent"]
```

---

## 10-Second Zero-Credential Quickstart

Clone the repository and run the built-in offline demo—no API keys, no Slack workspace, and no `pip install` required:

```sh
git clone https://github.com/vicks1981/peer-review-bot.git
cd peer-review-bot
python3 -m peer_review_bot --demo
```

This runs `--check`, reviews two sample tickets with the built-in `DemoReviewer`, extracts fenced SQL artifacts, queues the JSONL outbox, previews relay delivery, and archives a completed ticket into `Processed/`.

---

## Requirements

- Python **3.10+** (standard library only; also compatible with macOS system Python 3.9+)
- POSIX `sh` (`cron` or `launchd` for scheduled runs)
- Optional: `osascript` (macOS) or `notify-send` (Linux) for local desktop notifications

---

## Setup (Live Environment)

1. **Create a protected config file outside the repo:**
   ```sh
   mkdir -p ~/.peer-review-bot
   cp examples/.env.example ~/.peer-review-bot/config.env
   chmod 600 ~/.peer-review-bot/config.env
   ```
   *(On Linux, `$XDG_CONFIG_HOME/peer-review-bot/config.env` and `$XDG_STATE_HOME/peer-review-bot/` are used automatically unless overridden.)*
2. **Edit `~/.peer-review-bot/config.env`** with your tracker URL, read-only token, query, statuses, reviewer endpoint, and notification preference. Values with spaces or parentheses (like JQL queries) are parsed directly in Python—no fragile shell `source` escaping needed.
3. **Run the side-effect-free preflight check:**
   ```sh
   python3 -m peer_review_bot --config ~/.peer-review-bot/config.env --check
   ```
4. **Prevent a first-run burst with `--baseline`:**
   ```sh
   # Preview what would be marked seen (zero writes)
   python3 -m peer_review_bot --config ~/.peer-review-bot/config.env --baseline --dry-run

   # Mark currently in-review items as seen without reviewing or notifying
   python3 -m peer_review_bot --config ~/.peer-review-bot/config.env --baseline
   ```
5. **Run a global dry-run, then schedule via `cron` or `launchd`:**
   ```sh
   python3 -m peer_review_bot --config ~/.peer-review-bot/config.env --dry-run
   ```
   See [`examples/cron.example`](examples/cron.example) and [`examples/launchd.example.plist`](examples/launchd.example.plist).

---

## Files Read & Written

| File / Directory | Written By | Purpose | Safe to Delete? |
| :--- | :--- | :--- | :--- |
| `config.env` | User (`chmod 600`) | Credentials, query, statuses, paths | No (keep backed up securely) |
| `output/<KEY><ext>` | `peer_review_bot` | Extracted review artifact (e.g., `.sql`) | Yes, once no longer needed |
| `output/<KEY>.raw.json` | `peer_review_bot` | Raw reviewer backend JSON payload | Yes (may contain ticket details) |
| `output/Processed/` | `peer_review_bot` | Collision-safe archive (`_1`, `_2`) for done items | Yes, periodically prune old files |
| `state.json` | `peer_review_bot` | Tracks `reviewed` vs. `notified` per active item | Yes, but run `--baseline` after deleting |
| `bot.log` (+ `.1..3`) | `peer_review_bot` | Size-capped rotating execution log | Yes |
| `bot.lock` / `relay.lock` | Bot / Relay | Non-blocking `fcntl.flock` concurrency locks | Yes when no process is running |
| `outbox.jsonl` | Bot (append) / Relay (atomic rewrite) | Queued Slack notifications (opt-in) | Only if pending alerts can be discarded |
| `outbox.jsonl.sent` | `relay/relay.py` | Confirmed delivered notification audit trail | Yes |

---

## Notification Options

1. **Direct Slack (`SLACK_BOT_TOKEN` + `SLACK_CHANNEL`):** Bot calls `chat.postMessage` directly and skips the outbox.
2. **Decoupled Slack Relay (`OUTBOX_ENABLED=true` + `relay/relay.py`):** Bot appends to bounded `outbox.jsonl`; `relay/relay.py` delivers via Slack Incoming Webhook or Bot Token.
3. **Desktop & Stdout (`DESKTOP_NOTIFY=true`, `STDOUT_NOTIFY=true`):** Zero-token local notifications on macOS (`osascript`) and Linux (`notify-send`).
4. **Agent-Driven Relay (locked-down workspaces):** Parameterized prompt template in [`docs/agent-relay-prompt.md`](docs/agent-relay-prompt.md).

---

## Troubleshooting

| Symptom | Likely Cause | Fix |
| :--- | :--- | :--- |
| Config error on startup | Missing `TRACKER_BASE_URL` / `REVIEWER_URL` or unterminated quote in `config.env` | Run `--check` and verify `config.env` syntax |
| Item reviewed once, no Slack alert | Notification channel failed or none enabled | Check `bot.log`; item stays `reviewed=True, notified=False` and retries delivery next pass **without** repeating the review |
| `Outbox ... reached max cap` | `OUTBOX_ENABLED=true` with no relay draining `outbox.jsonl` | Run `relay/relay.py`, raise `OUTBOX_MAX_LINES`, or set `OUTBOX_ENABLED=false` |
| TLS certificate verification error behind corporate proxy | Inspecting proxy CA fails Python strict X.509 checks | Opt in with `TLS_RELAXED_X509=true` in `config.env` |
| Relay exits `0` without sending | Outside `RELAY_WORK_HOURS`, outbox empty, or another relay holds `relay.lock` | Test with `python3 -m relay.relay --force --dry-run` |
| First run triggers dozens of reviews | Existing review queue was not baselined | Run `--baseline` before enabling scheduled passes |

---

## Settings Reference

| Variable | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `TRACKER_BASE_URL` | Yes | — | Base URL of REST issue tracker (e.g., `https://tracker.example.com`) |
| `TRACKER_QUERY` | No | `assignee = currentUser() AND status = 'In Review'` | Issue search query |
| `TRACKER_AUTH_MODE` | No | `bearer` | `bearer`, `basic`, or `none` |
| `TRACKER_EMAIL` | Basic only | — | Account email for `basic` auth |
| `TRACKER_TOKEN` | Recommended | — | Read-only tracker API token |
| `REVIEW_STATUSES` | No | `In Review, Peer Review` | Comma-separated statuses considered active review |
| `DONE_STATUSES` | No | `Done, Approved, Closed` | Comma-separated statuses eligible for archival to `Processed/` |
| `REVIEWER_MODE` | No | `http` | `http` (generic JSON/LLM endpoint) or `demo` (offline SQL example) |
| `REVIEWER_URL` | If `http` | — | Reviewer HTTP POST endpoint |
| `REVIEWER_TOKEN` | No | — | Bearer token for reviewer endpoint |
| `REVIEWER_MODEL` | No | `default` | Model identifier passed in request body |
| `REVIEWER_PROMPT_FILE` | No | Built-in template | Path to prompt template (`{key}`, `{summary}`, `{status}`, `{description}`, `{url}`, `{fence_lang}`) |
| `ARTIFACT_FENCE_LANG` | No | `sql` | Preferred fenced code block language to extract |
| `ARTIFACT_EXTENSION` | No | `.sql` | File extension for saved artifacts |
| `BOT_DATA_DIR` | No | `~/.peer-review-bot` (or XDG on Linux) | Base directory for output, state, logs, locks, outbox |
| `SLACK_BOT_TOKEN` | No | — | Direct Slack `chat.postMessage` token (or relay `bot_token` mode) |
| `SLACK_CHANNEL` | If Slack token | — | Slack user/channel ID (e.g., `U0000000000`) |
| `OUTBOX_ENABLED` | No | `false` | Opt-in append-only `outbox.jsonl` writer (ignored when `SLACK_BOT_TOKEN` is set) |
| `OUTBOX_MAX_LINES` | No | `500` | Maximum queued lines allowed in `outbox.jsonl` |
| `DESKTOP_NOTIFY` | No | `false` | Send local macOS/Linux desktop notifications |
| `STDOUT_NOTIFY` | No | `true` | Print notifications to stdout |
| `RELAY_MODE` | Relay | `webhook` | `webhook` or `bot_token` |
| `SLACK_WEBHOOK_URL` | If webhook | — | Slack Incoming Webhook URL |
| `RELAY_WORK_HOURS` | No | `""` (24/7) | Local delivery window (`HH:MM-HH:MM`, e.g., `08:00-18:45`) |
| `RELAY_STAGGER_SECONDS` | No | `0` | Delay in seconds between consecutive relay messages |
| `TLS_RELAXED_X509` | No | `false` | Opt-in flag clearing `VERIFY_X509_STRICT` for inspecting proxies |

---

## Running Tests

The test suite uses Python's standard `unittest` library—including real localhost HTTP servers for tracker, reviewer, and Slack endpoints with zero external network calls:

```sh
python3 -m unittest discover -s tests -v
```

---

## Documentation

- [`docs/outbox-contract.md`](docs/outbox-contract.md) — JSONL schema, locking, and at-least-once delivery guarantees
- [`docs/slack-setup.md`](docs/slack-setup.md) — Webhook vs. Bot Token scopes and setup
- [`docs/writing-a-reviewer.md`](docs/writing-a-reviewer.md) — Implementing custom `Reviewer` backends
- [`docs/agent-relay-prompt.md`](docs/agent-relay-prompt.md) — Parameterized prompt template for locked-down workspaces
- [`SECURITY.md`](SECURITY.md) — Token scopes, file permissions, and disk hygiene

## License

MIT — see [LICENSE](LICENSE).
