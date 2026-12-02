# Changelog

All notable changes to this project will be documented in this file.

## [0.1.0] - 2026-12-01

### Added
- Zero-dependency Python stdlib `peer_review_bot` CLI package with single-instance advisory lock, rotating bounded logs, and atomic state persistence.
- Pure-Python `KEY=VALUE` `.env` loader handling spaces, parentheses, quotes, comments, and empty values safely without shell sourcing.
- Separated `reviewed` vs. `notified` state tracking so notification outages retry delivery without repeating paid reviewer calls.
- Global `--dry-run`, first-run `--baseline`, preflight `--check`, and zero-credential `--demo` modes.
- Collision-safe archival (`_1`, `_2`, preserving `.raw.json` compound suffixes) into `<output>/Processed/` for items reaching configured done statuses.
- Decoupled Slack relay (`relay/relay.py`) supporting Incoming Webhooks and Bot Tokens (`chat.postMessage`) with working-hours gating, optional stagger, per-line `.sent` confirmation, and atomic mid-run-append-safe outbox rewriting.
- POSIX `sh` scheduler wrappers (`scripts/run_bot.sh`, `scripts/run_relay.sh`) plus cron and macOS launchd examples.
- Full `unittest` suite including real localhost HTTP fake-server integration tests and cross-OS GitHub Actions CI with `gitleaks` secret scanning.
