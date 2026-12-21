# Pilot & Rollout Guide (One User at a Time)

Rolling out a scheduled developer tool one pilot user at a time surfaces environment-specific defects that never appear on the author's machine.

## Owner Pre-Flight Checklist

- [ ] Confirm the pilot user has access to the issue tracker and reviewer backend.
- [ ] **Check token-minting permissions first:** A role that can *use* an API or agent may not have permission to *create* an API token. Prefer a dedicated token-creator role over making everyone an editor of a shared artifact. Never share your personal token.
- [ ] Document token expiration and renewal steps clearly.
- [ ] Start with optional features (`VALIDATION_ENABLED=false`, `SLACK_BOT_TOKEN` unset) until the core loop is green.

## Pilot Setup Steps

1. Clone the repository and run the guided setup:
   ```sh
   python3 -m peer_review_bot --setup
   ```
2. Capture and share the **full `--check` output** after setup.
3. Accept `--baseline` so existing in-review items do not trigger a burst.
4. Immediately verify end-to-end execution on one existing in-review item using:
   ```sh
   python3 -m peer_review_bot --config ~/.peer-review-bot/config.env --rereview PROJ-123
   ```
5. Install the login-session scheduler (`./scheduler/install.sh`) and confirm `--check` reports `scheduler: installed` pointing to the right checkout.

## Symptom Table for Pilot Check-Ins

| Symptom | Likely Cause | Fix |
|---|---|---|
| `--check` passes but nothing runs for days | `--baseline` marked existing items seen; no new item arrived yet | Run `--rereview <KEY>` on an in-review item to verify live output |
| Scheduler logs `not authenticated` while terminal works | Running under `cron` instead of macOS `Aqua` LaunchAgent | Switch to `./scheduler/install.sh` and remove old `crontab` line |
| `--check` shows `wake_state: WARN` while machine is awake | Stale dark-wake event in power log | Confirm `DARK_WAKE_MAX_AGE_SECONDS` (default 300s) or test `SKIP_DARK_WAKE_CHECK=true` |
| `validation: WARN (disabled, probe failed)` | Validation adapter configured before DB tunnel is active | Start non-prod DB tunnel/proxy and re-run `--check` before setting `VALIDATION_ENABLED=true` |
| `401` / `403` failure alert | Token expired or missing scope | Rotate token in `config.env` (`chmod 600`) and run `--check` |
