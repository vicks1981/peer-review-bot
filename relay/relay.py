"""Deterministic Slack relay consuming append-only JSONL outbox files.

Design guarantees:
- Single-instance advisory lock (fcntl.flock) prevents overlapping cron runs.
- Working-hours gate skips runs outside configured hours without self-rescheduling.
- Supports Slack Incoming Webhooks and Slack Bot Tokens (chat.postMessage).
- Per-line confirmation: writes to ``<outbox>.sent`` only after Slack confirms,
  then atomically removes that leading line from the outbox via temp file +
  ``os.replace`` while preserving any lines the bot appended mid-run.
- Invalid JSON lines are skipped and reported; Slack delivery errors leave the
  failing line and all later lines intact and exit non-zero.
- Missing or empty outbox exits cleanly (retirement path once bot sends directly).
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, time as dt_time
from pathlib import Path
from typing import Callable, Iterator, List, Mapping, Optional, Sequence, Tuple

# Allow direct execution via `python3 relay/relay.py` as well as `python3 -m relay.relay`
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from peer_review_bot.config import (
    ConfigError,
    default_config_path,
    default_data_dir,
    load_env_file,
)
from peer_review_bot.http_utils import build_ssl_context, http_json_request


@dataclass(frozen=True)
class RelayConfig:
    """Configuration for the outbox-to-Slack relay."""

    outbox_file: Path
    lock_file: Path
    mode: str = "webhook"  # "webhook" or "bot_token"
    webhook_url: str = ""
    slack_bot_token: str = ""
    slack_channel: str = ""
    slack_api_base_url: str = "https://slack.com/api"
    work_hours: str = ""  # e.g. "08:00-18:45" (empty = 24/7)
    stagger_seconds: float = 0.0
    timeout_seconds: int = 20
    tls_relaxed_x509: bool = False

    @property
    def sent_file(self) -> Path:
        return Path(f"{self.outbox_file}.sent")

    def validate(self) -> None:
        if self.mode not in ("webhook", "bot_token"):
            raise ConfigError(
                f"RELAY_MODE must be 'webhook' or 'bot_token', got {self.mode!r}"
            )
        if self.mode == "webhook" and not self.webhook_url:
            raise ConfigError("SLACK_WEBHOOK_URL is required when RELAY_MODE=webhook.")
        if self.mode == "bot_token" and (not self.slack_bot_token or not self.slack_channel):
            raise ConfigError(
                "SLACK_BOT_TOKEN and SLACK_CHANNEL are required when RELAY_MODE=bot_token."
            )
        if self.work_hours:
            parse_work_hours(self.work_hours)
        if self.stagger_seconds < 0:
            raise ConfigError("RELAY_STAGGER_SECONDS must be >= 0.")


def parse_work_hours(spec: str) -> Tuple[dt_time, dt_time]:
    """Parse 'HH:MM-HH:MM' into (start_time, end_time)."""
    parts = [p.strip() for p in spec.split("-", 1)]
    if len(parts) != 2:
        raise ConfigError(f"Invalid RELAY_WORK_HOURS {spec!r}; expected HH:MM-HH:MM")
    try:
        start = datetime.strptime(parts[0], "%H:%M").time()
        end = datetime.strptime(parts[1], "%H:%M").time()
    except ValueError as exc:
        raise ConfigError(f"Invalid RELAY_WORK_HOURS {spec!r}; expected HH:MM-HH:MM") from exc
    return start, end


def is_within_work_hours(spec: str, now: Optional[datetime] = None) -> bool:
    """Return True if ``now`` falls within the configured working-hours window."""
    if not spec.strip():
        return True
    start, end = parse_work_hours(spec)
    current = (now or datetime.now()).time()
    if start <= end:
        return start <= current <= end
    # Overnight window (e.g. 22:00-06:00)
    return current >= start or current <= end


def load_relay_config(
    config_file: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> RelayConfig:
    """Load RelayConfig from optional .env file merged with environment overrides."""
    env = dict(os.environ if environ is None else environ)
    file_values = load_env_file(config_file) if config_file is not None else {}
    merged = {**file_values, **env}
    base_dir = Path(merged.get("BOT_DATA_DIR") or default_data_dir(merged)).expanduser()

    outbox_raw = merged.get("OUTBOX_FILE", "").strip()
    lock_raw = merged.get("RELAY_LOCK_FILE", "").strip()
    stagger_raw = merged.get("RELAY_STAGGER_SECONDS", "0").strip()
    timeout_raw = merged.get("RELAY_TIMEOUT_SECONDS", "20").strip()
    tls_raw = merged.get("TLS_RELAXED_X509", "false").strip().lower()

    try:
        stagger = float(stagger_raw or "0")
    except ValueError as exc:
        raise ConfigError(f"Invalid RELAY_STAGGER_SECONDS: {stagger_raw!r}") from exc
    try:
        timeout = int(timeout_raw or "20")
    except ValueError as exc:
        raise ConfigError(f"Invalid RELAY_TIMEOUT_SECONDS: {timeout_raw!r}") from exc

    mode = merged.get("RELAY_MODE", "").strip().lower()
    if not mode:
        mode = "bot_token" if merged.get("SLACK_BOT_TOKEN", "").strip() else "webhook"

    return RelayConfig(
        outbox_file=Path(outbox_raw).expanduser() if outbox_raw else (base_dir / "outbox.jsonl"),
        lock_file=Path(lock_raw).expanduser() if lock_raw else (base_dir / "relay.lock"),
        mode=mode,
        webhook_url=merged.get("SLACK_WEBHOOK_URL", "").strip(),
        slack_bot_token=merged.get("SLACK_BOT_TOKEN", "").strip(),
        slack_channel=merged.get("SLACK_CHANNEL", "").strip(),
        slack_api_base_url=merged.get("SLACK_API_BASE_URL", "https://slack.com/api").strip().rstrip("/"),
        work_hours=merged.get("RELAY_WORK_HOURS", "").strip(),
        stagger_seconds=stagger,
        timeout_seconds=timeout,
        tls_relaxed_x509=tls_raw in ("1", "true", "yes", "on"),
    )


@contextlib.contextmanager
def relay_lock(lock_path: Path) -> Iterator[bool]:
    """Acquire non-blocking exclusive advisory lock for the relay."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def _deliver_to_slack(config: RelayConfig, text: str) -> None:
    ssl_ctx = build_ssl_context(config.tls_relaxed_x509)
    if config.mode == "webhook":
        http_json_request(
            config.webhook_url,
            method="POST",
            payload={"text": text},
            timeout=config.timeout_seconds,
            ssl_context=ssl_ctx,
        )
        return

    url = f"{config.slack_api_base_url}/chat.postMessage"
    _, data = http_json_request(
        url,
        method="POST",
        headers={"Authorization": f"Bearer {config.slack_bot_token}"},
        payload={"channel": config.slack_channel, "text": text},
        timeout=config.timeout_seconds,
        ssl_context=ssl_ctx,
    )
    if isinstance(data, dict) and data.get("ok") is False:
        raise RuntimeError(f"Slack chat.postMessage error: {data.get('error', 'unknown')}")


def _append_sent_line(sent_file: Path, raw_line: str) -> None:
    sent_file.parent.mkdir(parents=True, exist_ok=True)
    line = raw_line if raw_line.endswith("\n") else raw_line + "\n"
    with sent_file.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def _drop_leading_line_atomically(outbox_file: Path, expected_first_line: str) -> None:
    """Remove the handled first line atomically while preserving concurrent appends."""
    current_lines = outbox_file.read_text(encoding="utf-8").splitlines(keepends=True)
    if not current_lines:
        return
    if current_lines[0].rstrip("\r\n") == expected_first_line.rstrip("\r\n"):
        remaining = current_lines[1:]
    else:
        # Fallback: remove first exact matching line if file shifted unexpectedly
        remaining = []
        removed = False
        for line in current_lines:
            if not removed and line.rstrip("\r\n") == expected_first_line.rstrip("\r\n"):
                removed = True
                continue
            remaining.append(line)

    fd, tmp_name = tempfile.mkstemp(
        prefix=".outbox-", suffix=".tmp", dir=str(outbox_file.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.writelines(remaining)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, outbox_file)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@dataclass(frozen=True)
class RelayResult:
    sent: int = 0
    malformed: int = 0
    failed: int = 0
    skipped_reason: str = ""
    exit_code: int = 0


def run_relay(
    config: RelayConfig,
    dry_run: bool = False,
    force: bool = False,
    now: Optional[datetime] = None,
    deliver_fn: Optional[Callable[[RelayConfig, str], None]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> RelayResult:
    """Process the outbox under an exclusive lock with at-least-once guarantees."""
    if not force and not is_within_work_hours(config.work_hours, now=now):
        return RelayResult(skipped_reason="outside_work_hours", exit_code=0)

    if not config.outbox_file.is_file():
        return RelayResult(skipped_reason="outbox_missing_or_retired", exit_code=0)

    sender = deliver_fn or _deliver_to_slack

    with relay_lock(config.lock_file) as acquired:
        if not acquired:
            return RelayResult(skipped_reason="locked", exit_code=0)

        snapshot = config.outbox_file.read_text(encoding="utf-8").splitlines(keepends=True)
        if not any(line.strip() for line in snapshot):
            return RelayResult(skipped_reason="outbox_empty", exit_code=0)

        sent = 0
        malformed = 0

        for raw_line in snapshot:
            if not raw_line.strip():
                if not dry_run:
                    _drop_leading_line_atomically(config.outbox_file, raw_line)
                continue

            try:
                parsed = json.loads(raw_line)
                if not isinstance(parsed, dict) or not isinstance(parsed.get("text"), str):
                    raise ValueError("JSON object must contain string field 'text'")
            except Exception as exc:
                malformed += 1
                print(
                    f"[relay] Skipping malformed JSONL line ({exc}): {raw_line.strip()[:120]}",
                    file=sys.stderr,
                )
                if not dry_run:
                    _drop_leading_line_atomically(config.outbox_file, raw_line)
                continue

            text = parsed["text"]
            if dry_run:
                sent += 1
                print(f"[relay][dry-run] Would deliver ({config.mode}): {text}")
                continue

            if sent > 0 and config.stagger_seconds > 0:
                sleep_fn(config.stagger_seconds)

            try:
                sender(config, text)
            except Exception as exc:
                print(
                    f"[relay] Slack delivery failed; leaving remaining lines in {config.outbox_file}: {exc}",
                    file=sys.stderr,
                )
                return RelayResult(sent=sent, malformed=malformed, failed=1, exit_code=1)

            # Confirmed by Slack: persist to .sent then drop from outbox atomically
            _append_sent_line(config.sent_file, raw_line)
            _drop_leading_line_atomically(config.outbox_file, raw_line)
            sent += 1

        if sent > 0 or malformed > 0:
            print(f"[relay] Delivered {sent} message(s), skipped {malformed} malformed line(s).")
        return RelayResult(sent=sent, malformed=malformed, failed=0, exit_code=0)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="slack-relay",
        description="Deliver queued JSONL outbox notifications to Slack with at-least-once guarantees.",
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to KEY=VALUE config file.")
    parser.add_argument("--dry-run", action="store_true", help="Preview deliveries without sending or modifying files.")
    parser.add_argument("--force", action="store_true", help="Run even outside RELAY_WORK_HOURS.")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    config_path = args.config
    if config_path is None:
        candidate = default_config_path({})
        if candidate.is_file():
            config_path = candidate

    try:
        config = load_relay_config(config_file=config_path)
        config.validate()
    except ConfigError as exc:
        print(f"Relay configuration error: {exc}", file=sys.stderr)
        return 2

    result = run_relay(config, dry_run=args.dry_run, force=args.force)
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
