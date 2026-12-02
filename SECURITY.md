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
- `<OUTPUT_DIR>/Processed/` — Collision-safe archived copies of completed items.
- `outbox.jsonl` and `outbox.jsonl.sent` — Queued and delivered notification lines (issue keys, summaries, and links).

All runtime artifacts, logs, state files, and `.env` files are excluded via `.gitignore`. Never commit them to a repository.

## Reporting a Vulnerability

If you discover a security issue in this project, please open a private security advisory on GitHub or contact the maintainer directly rather than posting exploit details in a public issue.
