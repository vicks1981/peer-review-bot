# Scheduling & Sleep / Dark-Wake Behavior

## Why a Login-Session Agent Instead of `cron`

On macOS, `cron` runs inside a background session without access to the user's interactive GUI keychain, SSO credentials, or local database access proxies. A command that succeeds in your terminal will often answer `not authenticated` when invoked by `cron`.

A per-user macOS **LaunchAgent** with `LimitLoadToSessionType = Aqua` runs inside your GUI login session so interactive credentials stay available.

## Installing & Managing the Scheduler

Preview the generated plist without writing or loading anything:

```sh
./scheduler/install.sh --dry-run
```

Install (or idempotently reinstall after moving your checkout or changing interval):

```sh
./scheduler/install.sh --config ~/.peer-review-bot/config.env --interval 15
```

Check status (verifies the plist exists, points at this checkout, and warns if an older `crontab` entry is still active):

```sh
python3 scheduler/make_agent.py --status
```

Uninstall cleanly:

```sh
./scheduler/uninstall.sh
```

> **Development tip:** The scheduler runs directly from your working tree. Do active development in a separate git worktree/branch so a half-finished change never runs on a schedule.

## Sleep, Catch-Up & Dark-Wake Deferral

- **Sleeping laptops:** `cron` silently drops slots while asleep. `StartCalendarInterval` runs a missed slot once when the machine wakes.
- **Maintenance ("dark") wakes:** macOS periodically wakes silently for ~45 seconds with nobody at the keyboard. Starting a multi-minute LLM review during a dark wake gets cut off mid-request.
- Before starting long work (new reviews or validation retries), the bot checks both the macOS power log (`pmset -g log`) and kernel sleep/wake timestamps (`sysctl`):
  - Cheap steps (archiving done items and resending owed notifications) still run.
  - A `"Display is turned on"` notification newer than the dark wake means a person woke the machine (awake, not deferred).
  - A dark wake older than `DARK_WAKE_MAX_AGE_SECONDS` (default `300` seconds) is treated as stale so the bot never stalls indefinitely.
  - Every wake decision logs its evidence; long-lasting deferrals are surfaced by `--check`.
  - Set `SKIP_DARK_WAKE_CHECK=true` to bypass the check if needed.
