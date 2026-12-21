# Peer Review Bot & Slack Relay

[![CI Quality Gates](https://github.com/vicks1981/peer-review-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/vicks1981/peer-review-bot/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B%20(Stdlib%20Only)-3776AB?style=flat-square&logo=python&logoColor=white)](#requirements)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg?style=flat-square)](LICENSE)

Small, composable, **zero-dependency Python standard-library tools** for safeguarded, unattended first-pass peer reviews—communicating strictly through files and subprocesses.

- **`peer_review_bot`** — Polls an issue tracker for items assigned to you and awaiting review, sends each new item to a pluggable reviewer backend, saves artifacts without overwriting prior work, notifies you with failure throttling & recovery alerts, and collision-safely archives finished items.
- **`relay/relay.py`** — Deterministic Slack relay consuming the bot's append-only JSONL outbox with advisory locking, working-hours gating, per-line `.sent` confirmation, and atomic outbox rewrites.
- **`peer_review_bot/validation/`** *(optional, disabled by default)* — Five-layer read-only SQL validator running plain `SELECT`/`WITH` queries in a separate subprocess against a fixed non-production target and generating an expectation scorecard (`<KEY>_results.md`).

> **Not a replacement for human review:** The bot prepares a structured first pass and gathers read-only evidence so reviewers start from verified context instead of a blank slate.

---

## Architecture

```mermaid
flowchart LR
    S["Aqua LaunchAgent /<br/>Scheduler"] --> B["peer_review_bot<br/>(single-instance lock + dark-wake check)"]
    B -- "poll review & done" --> T["Issue Tracker<br/>(REST query + statuses)"]
    B -- "review new items" --> R["Reviewer Interface<br/>(HTTP/LLM or DemoReviewer)"]
    B -- "opt. read-only SQL" --> V["Validation Subprocess<br/>(5-layer guard -> non-prod DB)"]
    B -- "archive done items" --> A["output/Processed/<br/>(collision-safe _1, _2)"]
    B -- "SLACK_BOT_TOKEN set" --> SL["Slack chat.postMessage"]
    B -- "OUTBOX_ENABLED=true" --> O["outbox.jsonl<br/>(append-only JSONL)"]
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

This runs `--check`, reviews two sample tickets with `DemoReviewer`, previews read-only SQL validation, queues the JSONL outbox, previews Slack relay delivery, and archives a completed ticket into `Processed/`.

---

## Requirements

- Python **3.10+** (standard library only)
- POSIX `sh`
- macOS (`Aqua` LaunchAgent via `./scheduler/install.sh`) or Linux (`systemd` / `cron`)
- Optional: `osascript` (macOS) or `notify-send` (Linux) for local desktop notifications

---

## Guided Setup & First Run

1. **Run the guided interactive setup** (writes owner-only `chmod 600` config, runs `--check`, offers `--baseline`, and prints the exact `--rereview` command):
   ```sh
   python3 -m peer_review_bot --setup
   ```
   Or copy `examples/.env.example` to `~/.peer-review-bot/config.env` (`$XDG_CONFIG_HOME/peer-review-bot/config.env` on Linux) and run `chmod 600`.
2. **Run the side-effect-free health check** (prints `->` fix instructions for any problem, probes optional validation when configured, and checks scheduler status):
   ```sh
   python3 -m peer_review_bot --config ~/.peer-review-bot/config.env --check
   ```
3. **Prevent a first-run burst with `--baseline`:**
   ```sh
   python3 -m peer_review_bot --config ~/.peer-review-bot/config.env --baseline --dry-run
   python3 -m peer_review_bot --config ~/.peer-review-bot/config.env --baseline
   ```
4. **See it work immediately on one existing in-review item (`--rereview`):**
   ```sh
   python3 -m peer_review_bot --config ~/.peer-review-bot/config.env --rereview PROJ-123
   ```
   Earlier files for that key are moved to `output/Previous/<timestamp>/` only after the reviewer succeeds.
5. **Preview or run read-only SQL validation on demand (`--validate`):**
   ```sh
   python3 -m peer_review_bot --config ~/.peer-review-bot/config.env --validate output/PROJ-123.sql --dry-run
   python3 -m peer_review_bot --config ~/.peer-review-bot/config.env --validate output/PROJ-123.sql
   ```
6. **Install the login-session scheduler** (macOS `Aqua` LaunchAgent):
   ```sh
   ./scheduler/install.sh --dry-run
   ./scheduler/install.sh --config ~/.peer-review-bot/config.env
   ```

---

## CLI Flags Reference

| Flag | Purpose |
|---|---|
| `--config PATH` | Path to `KEY=VALUE` settings file (optional when using env vars or default config path). |
| `--setup` | Interactive guided setup writing `chmod 600 config.env`, running `--check`, and offering `--baseline`. |
| `--check` | Side-effect-free health check with `->` fix hints, optional validation probe, scheduler status, and `last_pass`. |
| `--dry-run` | Global side-effect-free mode: zero network writes, zero files, zero locks, zero state changes. |
| `--baseline` | Mark all currently in-review items as seen without reviewing or notifying. |
| `--rereview KEY` | Re-review one currently in-review item; moves prior files to `Previous/<timestamp>/` only on success. |
| `--validate ARTIFACT` | Run on-demand read-only SQL validation on any saved artifact (combine with `--dry-run` to preview). |
| `--demo` | Self-contained zero-credential end-to-end demo. |

---

## Files Read & Written

| Path | Purpose | Safe to Delete? |
|---|---|---|
| `config.env` (`chmod 600`) | Credentials & settings | No (recreate via `--setup`) |
| `output/<KEY><ext>` & `<KEY>.raw.json` | Saved review artifact & raw reviewer response | Yes (archive or re-run with `--rereview`) |
| `output/<KEY>_results.md` (`chmod 600`) | Read-only SQL validation scorecard & capped rows | Yes (re-run with `--validate`) |
| `output/Processed/` | Collision-safe archive of completed items | Yes |
| `output/Previous/<timestamp>/` | Preserved earlier output from `--rereview` | Yes |
| `state.json` | Atomic `reviewed`/`notified`/`unvalidated` & failure records | Yes (re-run `--baseline` after deleting) |
| `bot.lock` / `relay.lock` | Advisory single-instance lock files | Only when no run is active |
| `bot.log` | Bounded rotating log file | Yes |
| `outbox.jsonl` / `outbox.jsonl.sent` | Queued & confirmed Slack relay notifications | `.sent` yes; `outbox.jsonl` only if discarding queued notices |

---

## Configuration Reference

All settings can live in `config.env` (`KEY=VALUE`, parsed directly in Python—never shell-sourced) or as process environment variables (environment wins over file).

| Variable | Required | Default | Description |
|---|---|---|---|
| `BOT_DATA_DIR` | No | `~/.peer-review-bot` (XDG on Linux) | Base directory for output, state, logs, locks, and outbox. |
| `TRACKER_BASE_URL` | Yes | — | Base URL of your REST issue tracker. |
| `TRACKER_QUERY` | No | `assignee = currentUser() AND status = 'In Review'` | Search query for items awaiting review. |
| `TRACKER_AUTH_MODE` | No | `bearer` | `bearer`, `basic`, or `none`. |
| `TRACKER_EMAIL` | Basic auth | — | Account email/username when `TRACKER_AUTH_MODE=basic`. |
| `TRACKER_TOKEN` | Usually | — | Read-only tracker API token. |
| `TRACKER_TIMEOUT_SECONDS` | No | `30` | HTTP timeout for tracker requests. |
| `REVIEW_STATUSES` | No | `In Review,Peer Review` | Comma-separated statuses considered active review. |
| `DONE_STATUSES` | No | `Done,Approved,Closed` | Comma-separated statuses that trigger archival to `Processed/`. |
| `REVIEWER_MODE` | No | `http` | `http` (generic JSON/LLM endpoint) or `demo` (offline built-in). |
| `REVIEWER_URL` | If `http` | — | Reviewer HTTP endpoint URL. |
| `REVIEWER_TOKEN` | No | — | Bearer token for reviewer endpoint. |
| `REVIEWER_MODEL` | No | `default` | Model identifier sent in the reviewer payload. |
| `REVIEWER_TIMEOUT_SECONDS` | No | `120` | HTTP timeout for reviewer calls. |
| `REVIEWER_PROMPT_FILE` | No | — | Path to custom prompt template file. |
| `REVIEWER_PROMPT_TEMPLATE` | No | Built-in default | Inline prompt template (`{key}`, `{summary}`, `{description}`, `{status}`, `{url}`, `{fence_lang}`). |
| `ARTIFACT_FENCE_LANG` | No | `sql` | Code-fence language extracted from reviewer responses. |
| `ARTIFACT_EXTENSION` | No | `.sql` | File extension for saved artifacts. |
| `OUTPUT_DIR` | No | `$BOT_DATA_DIR/output` | Directory where review artifacts and `Processed/` live. |
| `STATE_FILE` | No | `$BOT_DATA_DIR/state.json` | Atomic state persistence path. |
| `LOCK_FILE` | No | `$BOT_DATA_DIR/bot.lock` | Single-instance advisory lock path. |
| `LOG_FILE` | No | `$BOT_DATA_DIR/bot.log` | Rotating log file path. |
| `LOG_MAX_BYTES` | No | `1048576` | Max bytes before log rotation. |
| `LOG_BACKUP_COUNT` | No | `3` | Number of rotated log backups retained. |
| `SLACK_BOT_TOKEN` | No | — | Direct Slack Bot Token (`chat:write`, `im:write`). Disables outbox writes when set. |
| `SLACK_CHANNEL` | With token | — | Slack DM user ID (`U0000000000`) or channel ID. |
| `SLACK_API_BASE_URL` | No | `https://slack.com/api` | Slack Web API base URL (overrideable for local tests). |
| `OUTBOX_ENABLED` | No | `false` | Append summary notifications to `OUTBOX_FILE` when no Slack token is set. |
| `OUTBOX_FILE` | No | `$BOT_DATA_DIR/outbox.jsonl` | Append-only JSONL outbox path. |
| `OUTBOX_MAX_LINES` | No | `500` | Safety cap on unconsumed outbox lines. |
| `DESKTOP_NOTIFY` | No | `false` | Send local macOS (`osascript`) or Linux (`notify-send`) alerts. |
| `STDOUT_NOTIFY` | No | `true` | Print notifications to stdout. |
| `TLS_RELAXED_X509` | No | `false` | Opt-in relaxed strict X.509 verification for corporate inspecting proxies. |
| `FAILURE_QUIET_MINUTES` | No | `60` | Minimum minutes between repeated failure notices of the same kind. |
| `SKIP_DARK_WAKE_CHECK` | No | `false` | Escape hatch to disable macOS dark-wake deferral. |
| `DARK_WAKE_MAX_AGE_SECONDS` | No | `300` | Age limit after which a lone dark-wake event is treated as stale. |
| `BOT_DEBUG` | No | `false` | Include full Python tracebacks in failure logs (default logs one classified line). |
| `VALIDATION_ENABLED` | No | `false` | Enable optional 5-layer read-only SQL validation subprocess. |
| `VALIDATION_PYTHON` | No | Current `python3` | Interpreter path containing your database driver. |
| `VALIDATION_ADAPTER` | If enabled | — | `DatabaseAdapter` class path (`module.path:ClassName`). |
| `VALIDATION_DSN` | No | — | Adapter connection string / SQLite file path. |
| `VALIDATION_DIALECT` | No | `generic` | SQL dialect label for validation guard. |
| `VALIDATION_FUNCTIONS_FILE` | No | — | Optional JSON file extending allowed read-only SQL functions. |
| `VALIDATION_ROW_CAP` | No | `50` | Maximum rows captured per query in `_results.md`. |
| `VALIDATION_QUERY_TIMEOUT_SECONDS` | No | `15` | Per-query timeout budget in seconds. |
| `VALIDATION_FILE_TIMEOUT_SECONDS` | No | `60` | Total per-file validation timeout budget in seconds. |
| `VALIDATION_PROD_ONLY_SCHEMAS` | No | *(empty)* | Comma-separated production-only schemas always skipped by the guard. |

---

## Troubleshooting

| Symptom | Likely Cause | Fix |
|---|---|---|
| Works in terminal, fails `not authenticated` on schedule | Scheduled under `cron` instead of macOS `Aqua` session | Run `./scheduler/install.sh` and remove old `crontab` line |
| Nothing reviewed after `--baseline` | Baseline marks existing queue as handled | Wait for a new item or run `--rereview <KEY>` on an in-review item |
| `--check` shows `validation: WARN` | Adapter configured while `VALIDATION_ENABLED=false` and DB unreachable | Start your non-prod tunnel/proxy and re-run `--check` |
| Duplicate alerts or duplicate passes | Both LaunchAgent and old `crontab` are active | Check `python3 scheduler/make_agent.py --status` and clear `crontab` |
| Pass skipped with `dark_wake` in logs | Laptop briefly woke in maintenance mode | Normal; long reviews run on next awake pass (`SKIP_DARK_WAKE_CHECK=true` to override) |
| `Malformed config line N` | Missing `=` or unterminated quote in `config.env` | Fix line `N` directly (quotes are optional unless values have `#` or trailing spaces) |

---

## Documentation

- [docs/scheduling.md](docs/scheduling.md) — Aqua LaunchAgent installer, sleep catch-up, and dark-wake lessons
- [docs/validation.md](docs/validation.md) — Five-layer read-only SQL validation, scorecard verdicts, and limits
- [docs/writing-a-database-adapter.md](docs/writing-a-database-adapter.md) — Implementing `DatabaseAdapter` and extending allowed functions
- [docs/rollout.md](docs/rollout.md) — Piloting safely one user at a time
- [docs/outbox-contract.md](docs/outbox-contract.md) — JSONL outbox format and relay guarantees
- [docs/slack-setup.md](docs/slack-setup.md) — Webhook vs. Bot Token scopes
- [docs/writing-a-reviewer.md](docs/writing-a-reviewer.md) — Custom `Reviewer` adapters
- [docs/agent-relay-prompt.md](docs/agent-relay-prompt.md) — Optional parameterized agent-driven relay template
- [SECURITY.md](SECURITY.md) — Credentials, permissions, and read-only guarantees

---

## Running Tests

```sh
python3 -m unittest discover -s tests -v
```

Includes unit tests, AST read-only safety proofs, 250 randomized SQL fuzz mixes, fake-executable non-UTF-8 & scheduler installer tests, localhost HTTP fake-server E2E tests, and a doc-vs-code sync test.

## License

MIT — see [LICENSE](LICENSE).
