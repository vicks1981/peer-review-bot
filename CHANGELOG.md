# Changelog

All notable changes to this project will be documented in this file.

## [0.2.0] - 2026-12-21

### Added
- **Operational hardening & pilot lessons:**
  - Failure classification (`network`, `auth`, `config`, `other`), throttled failure notices (`FAILURE_QUIET_MINUTES`), single `"working again"` recovery alerts, log-only diagnostics (never exposing secret values), and debug-gated tracebacks (`BOT_DEBUG`).
  - macOS dark-wake deferral (`peer_review_bot/wake.py`) checking both `pmset -g log` and `sysctl` sleep/wake timestamps, with `"Display is turned on"` override, stale dark-wake age cap (`DARK_WAKE_MAX_AGE_SECONDS`), logged evidence, and `SKIP_DARK_WAKE_CHECK` escape hatch while allowing cheap steps (archiving + notification retries) to run.
  - Guided interactive setup (`--setup`) writing owner-only `chmod 600 config.env`, running `--check`, offering `--baseline` with `--rereview` instructions, test notification, and scheduler setup.
  - Single-item re-review command (`--rereview KEY`) preserving earlier files in `<output>/Previous/<timestamp>/` only after the reviewer succeeds.
  - Actionable `--check` output with `->` remediation hints, optional validation probing (warn if disabled & broken, fail only if enabled), scheduler status, `last_pass`, and dark-wake visibility.
  - Login-session macOS `Aqua` LaunchAgent generator/installer (`scheduler/make_agent.py`, `scheduler/install.sh`, `scheduler/uninstall.sh`) with `--dry-run`, idempotent reinstall, legacy `crontab` warning, and fake-tool unit tests.
  - Lenient `errors="replace"` decoding across all captured subprocesses, enforced by a non-UTF-8 fake-executable test and an AST source-scan test.
  - Backwards-compatible loading of legacy flat-list / `seen`-set state files.
- **Optional 5-layer read-only SQL validation (`peer_review_bot/validation/`):**
  - Pure, zero-I/O SQL guard (`guard.py`) with full string/alternative-quote/comment tokenization, allowlisted read-only functions, section-aware post-rollback validation skipping, and shared query naming between `--validate --dry-run` previews and reports.
  - Pluggable `DatabaseAdapter` interface (`database.py`) with `SqliteReadOnlyAdapter` stdlib example and `FakeDatabaseAdapter` raising on `commit()`.
  - Subprocess validation runner (`runner.py`) enforcing guard re-check, read-only transaction, forced `rollback()`, and constant `FIXED_NONPROD_TARGET` (verified by AST & 250 randomized fuzz tests).
  - Expectation scorecard & `chmod 600` markdown report (`report.py`) with `PASSED` / `FAILED` / `REVIEW` / `BEFORE CHANGE` / `NO EXPECTATION` / `ERROR` verdicts, summary-only notifications, unreachable-DB `unvalidated` retry state, and on-demand `--validate <file>`.
- **Documentation & doc-sync tests:** `docs/scheduling.md`, `docs/validation.md`, `docs/writing-a-database-adapter.md`, `docs/rollout.md`, expanded README troubleshooting/files tables, and automated tests asserting every config key and CLI flag is documented.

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
