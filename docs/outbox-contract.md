# Outbox Contract

The JSON Lines (`.jsonl`) outbox is the **sole interface** between `peer_review_bot` and `relay/relay.py`. Either component can be replaced or upgraded independently as long as both sides honor this contract.

---

## Line Format

Each non-empty line in `outbox.jsonl` is a single UTF-8 JSON object:

```json
{"queued": "2026-01-01T09:00:00+00:00", "text": ":memo: First-pass peer review ready for <https://tracker.example.com/browse/PRJ-101|PRJ-101>: *Update settlement SQL*"}
```

| Field | Type | Required | Description |
| :--- | :--- | :---: | :--- |
| `queued` | ISO-8601 string | Recommended | UTC timestamp when the bot appended the notification. |
| `text` | string | Yes | Message body formatted in Slack `mrkdwn`. |

---

## Ownership & Concurrency Guarantees

1. **Bot side (`peer_review_bot/notify.py`):**
   - **Append-only:** The bot only ever opens the outbox in append mode (`"a"`). It never reads, truncates, or rewrites existing lines.
   - **Bounded:** Opt-in (`OUTBOX_ENABLED=false` by default) and capped at `OUTBOX_MAX_LINES` (default `500`) so an unconsumed file cannot grow unbounded.
2. **Relay side (`relay/relay.py`):**
   - **Single-instance lock:** Acquires a non-blocking `fcntl.flock` lock before reading the outbox so overlapping cron ticks cannot race.
   - **Per-line confirmation (at-least-once):** Delivers lines in FIFO order. Only after Slack confirms delivery does the relay append the line to `<outbox>.sent` (`fsync`) and atomically remove that leading line from `outbox.jsonl` via temp file + `os.replace`.
   - **Mid-run append preservation:** Before each atomic rewrite, the relay re-reads `outbox.jsonl` and drops only the handled leading line, keeping any new lines the bot appended mid-run intact for the next tick.
   - **Error handling:**
     - Malformed JSON lines (or objects missing a string `text` field) are skipped, logged to `stderr`, and removed so one corrupt line cannot block later notifications.
     - On a Slack delivery error, the failing line and **all subsequent lines** remain untouched in `outbox.jsonl` and the relay exits with code `1`.
   - **Retirement:** Once `SLACK_BOT_TOKEN` is configured on the bot, the bot posts directly to Slack and stops writing to the outbox. The relay exits cleanly (`0`) on missing or empty outbox files.
