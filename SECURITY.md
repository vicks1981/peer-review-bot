# Security Policy

## Credential & File Hygiene

- **Restrict config file permissions:** Store credentials outside the repository (for example `~/.peer-review-bot/config.env` or `$XDG_CONFIG_HOME/peer-review-bot/config.env`) and lock permissions down:
  ```sh
  chmod 600 ~/.peer-review-bot/config.env
  ```
- **Least-privilege tokens:**
  - Issue tracker token: read-only access to search assigned issues and inspect workflow status.
  - Slack Bot Token (if used): only `chat:write` (and `im:write` if opening a DM channel).
  - Slack Incoming Webhook (if used): scoped strictly to a single private channel or DM.
- **Strict TLS by default:** Certificate verification uses Python's default strict X.509 validation. `TLS_RELAXED_X509=true` is strictly opt-in for corporate inspecting proxies whose intermediate certificates omit newer strict extensions.

## Sensitive Content Written to Disk

Be aware of what the bot writes locally so you can protect or prune your data directory:

- `<OUTPUT_DIR>/<KEY><ext>` — Extracted review artifact (for example SQL checks or config review notes).
- `<OUTPUT_DIR>/<KEY>.raw.json` — Raw response returned by your reviewer backend. **May contain excerpts of ticket descriptions or internal schema names.**
- `<OUTPUT_DIR>/<KEY>_results.md` (`chmod 600`) — Read-only SQL validation scorecard and capped query rows (only when `VALIDATION_ENABLED=true`). **May contain non-production query results; never sent in notifications.**
- `<OUTPUT_DIR>/Processed/` and `<OUTPUT_DIR>/Previous/` — Collision-safe archived copies of completed or re-reviewed items.
- `outbox.jsonl` and `outbox.jsonl.sent` — Queued and delivered summary notification lines (issue keys, summaries, scorecard counts, and links; never query rows).

## Read-Only Database Validation Layers

When `VALIDATION_ENABLED=true`, read-only guarantees are enforced in five independent layers:

1. Pure SQL tokenizer & allowlist guard (`peer_review_bot/validation/guard.py`) permitting only a single plain `SELECT`/`WITH` with side-effect-free built-in functions and no placeholders.
2. Runner re-checks every statement with the guard immediately before execution.
3. Read-only transaction statement executes first; failure aborts before the query runs.
4. Every connection ends in `conn.rollback()`; `commit()` is never called (verified by AST tests).
5. Target is fixed to the module constant `FIXED_NONPROD_TARGET` (never overridable via CLI or config).

All runtime artifacts, logs, state files, and `.env` files are excluded via `.gitignore`. Never commit them to a repository.

## Reporting a Vulnerability

If you discover a security issue in this project, please open a private security advisory on GitHub or contact the maintainer directly rather than posting exploit details in a public issue.
