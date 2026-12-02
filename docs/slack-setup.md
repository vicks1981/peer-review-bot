# Slack Delivery Setup

You can deliver review notifications to Slack in three ways depending on what your workspace permits.

---

## Option 1: Direct Bot Token (Recommended when allowed)

When your workspace allows a Slack app with a bot token, you do not need the relay at all—the bot sends messages directly via `chat.postMessage`.

- **Required Slack OAuth Scopes:**
  - `chat:write` — post messages to a channel or DM
  - `im:write` — open or message direct message channels (if posting to a user ID like `U0000000000`)
- **Config (`config.env`):**
  ```env
  SLACK_BOT_TOKEN=<your-slack-bot-token>
  SLACK_CHANNEL=U0000000000
  OUTBOX_ENABLED=false
  ```

---

## Option 2: Decoupled Relay with Incoming Webhook (Simplest relay setup)

If you can create an Incoming Webhook for a private channel or DM but cannot obtain a full Bot Token:

1. Create a Slack Incoming Webhook targeting your private alerts channel or DM.
2. Enable the outbox on the bot and configure the relay in `config.env`:
   ```env
   SLACK_BOT_TOKEN=
   OUTBOX_ENABLED=true
   RELAY_MODE=webhook
   SLACK_WEBHOOK_URL=https://hooks.slack.com/services/<workspace-id>/<channel-id>/<token>
   RELAY_WORK_HOURS=08:00-18:45
   RELAY_STAGGER_SECONDS=2
   ```
3. Preview delivery safely:
   ```sh
   python3 -m relay.relay --config ~/.peer-review-bot/config.env --dry-run --force
   ```
4. Schedule `scripts/run_relay.sh` via `cron` or `launchd` (see `examples/cron.example`).

---

## Option 3: Agent-Driven Relay (Locked-Down Workspaces)

If your workspace blocks both Incoming Webhooks and Bot Tokens—or disables direct `send` tools in Slack integrations—see [agent-relay-prompt.md](agent-relay-prompt.md) for a parameterized assistant prompt template, including the staggered `schedule_message` workaround.
