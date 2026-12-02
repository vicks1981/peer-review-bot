# Optional Agent-Driven Slack Relay Prompt Template

> **Prefer `relay/relay.py` whenever possible.** A deterministic script scheduled by `cron` or `launchd` is faster, cheaper, and does not rely on an LLM session or self-rescheduling.

Use this parameterized prompt template only in locked-down workspaces where you cannot obtain a Slack Incoming Webhook or Bot Token, but do have an AI assistant with a connected Slack integration.

---

## Parameters to Substitute Locally (Never Commit Real Values)

| Placeholder | Example Value |
| :--- | :--- |
| `{{TARGET_USER}}` | `U0000000000` (your own Slack user ID or DM channel) |
| `{{OUTBOX_PATH}}` | `~/.peer-review-bot/outbox.jsonl` |
| `{{SENT_PATH}}` | `~/.peer-review-bot/outbox.jsonl.sent` |
| `{{SCHEDULE_WINDOW}}` | `08:10–18:40 Mon–Fri (every 30 minutes at :10 and :40)` |

---

## Parameterized Prompt Template

```text
You are running a scheduled Slack outbox relay for {{TARGET_USER}}.

1. Read {{OUTBOX_PATH}}. If the file does not exist or has no non-empty lines,
   stop quietly without sending any Slack message.
2. Snapshot the current lines in order. Do NOT delete the entire file at once,
   because the peer review bot may append new lines while you are running.
3. For each line in the snapshot:
   - Parse the line as JSON and require a string field "text".
   - If the line is invalid JSON, skip it, record a brief warning in your final
     report, and remove only that malformed line from {{OUTBOX_PATH}}.
   - Deliver "text" to {{TARGET_USER}}:
     - If your workspace disables direct send, use the Slack schedule-message
       tool instead with `post_at` staggered (first message ~150 seconds from
       now, each subsequent message +60 seconds apart).
     - If a direct send tool becomes available, note that in your final report
       without switching automatically.
   - Only after Slack confirms the delivery/schedule call succeeded:
     a) Append the exact raw JSON line to {{SENT_PATH}}.
     b) Atomically remove only that delivered line from {{OUTBOX_PATH}},
        preserving any lines appended after your initial snapshot.
   - If Slack returns an error, STOP immediately, leave the failed line and all
     later lines untouched in {{OUTBOX_PATH}}, and report the error clearly.
4. Stay completely quiet unless at least one message was delivered, a malformed
   line was skipped, or a delivery failed.
5. Schedule window reference: {{SCHEDULE_WINDOW}}.
```
