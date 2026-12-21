"""Composable notification chain: direct Slack, bounded JSONL outbox, desktop, stdout."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Tuple

from peer_review_bot.config import BotConfig
from peer_review_bot.http_utils import build_ssl_context, http_json_request
from peer_review_bot.tracker import IssueItem


class OutboxError(RuntimeError):
    """Raised when the JSONL outbox cannot accept another line."""


def format_review_message(
    item: IssueItem,
    artifact_path: Path,
    validation_summary: str = "",
) -> str:
    """Format a concise Slack mrkdwn notification for a completed first-pass review.

    Messages carry summaries only—validation query result rows are never included.
    """
    link = f"<{item.url}|{item.key}>" if item.url else f"*{item.key}*"
    lines = [
        f":memo: First-pass peer review ready for {link}: *{item.summary}*",
        f"Saved artifact: `{artifact_path.name}`",
    ]
    if validation_summary:
        lines.append(f"Validation: {validation_summary}")
    return "\n".join(lines)


def append_outbox_line(outbox_file: Path, text: str, max_lines: int = 500) -> int:
    """Append a single JSONL notification line to ``outbox_file``.

    The bot only ever appends—it never rewrites or deletes from the outbox.
    If ``outbox_file`` has already reached ``max_lines``, raises ``OutboxError``
    so an unconsumed outbox stays bounded.
    """
    outbox_file.parent.mkdir(parents=True, exist_ok=True)
    existing_lines = 0
    if outbox_file.is_file():
        with outbox_file.open("r", encoding="utf-8") as fh:
            existing_lines = sum(1 for line in fh if line.strip())
    if existing_lines >= max_lines:
        raise OutboxError(
            f"Outbox {outbox_file} reached max cap of {max_lines} lines; "
            "run relay/relay.py or raise OUTBOX_MAX_LINES."
        )

    entry = {
        "queued": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "text": text,
    }
    serialized = json.dumps(entry, ensure_ascii=False) + "\n"
    with outbox_file.open("a", encoding="utf-8") as fh:
        fh.write(serialized)
        fh.flush()
    return existing_lines + 1


def send_slack_message(
    bot_token: str,
    channel: str,
    text: str,
    api_base_url: str = "https://slack.com/api",
    timeout: int = 20,
    tls_relaxed_x509: bool = False,
) -> None:
    """Post a message via Slack's chat.postMessage Web API."""
    url = f"{api_base_url.rstrip('/')}/chat.postMessage"
    _, data = http_json_request(
        url,
        method="POST",
        headers={"Authorization": f"Bearer {bot_token}"},
        payload={"channel": channel, "text": text},
        timeout=timeout,
        ssl_context=build_ssl_context(tls_relaxed_x509),
    )
    if isinstance(data, dict) and data.get("ok") is False:
        raise RuntimeError(f"Slack chat.postMessage error: {data.get('error', 'unknown')}")


def send_desktop_notification(title: str, message: str, platform_name: Optional[str] = None) -> bool:
    """Send a local desktop notification on macOS (osascript) or Linux (notify-send)."""
    plat = platform_name or sys.platform
    if plat == "darwin":
        if not shutil.which("osascript"):
            return False
        safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
        safe_msg = message.replace("\\", "\\\\").replace('"', '\\"')
        script = f'display notification "{safe_msg}" with title "{safe_title}"'
        res = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            errors="replace",
        )
        return res.returncode == 0
    if plat.startswith("linux"):
        if not shutil.which("notify-send"):
            return False
        res = subprocess.run(
            ["notify-send", title, message],
            capture_output=True,
            text=True,
            errors="replace",
        )
        return res.returncode == 0
    return False


@dataclass(frozen=True)
class NotificationOutcome:
    delivered: bool
    channels: Tuple[str, ...]
    errors: Tuple[str, ...]


class NotifierChain:
    """Dispatches notifications across configured channels and reports delivery."""

    def __init__(self, config: BotConfig) -> None:
        self.config = config

    def notify(self, title: str, text: str) -> NotificationOutcome:
        channels: List[str] = []
        errors: List[str] = []

        if self.config.slack_bot_token:
            try:
                send_slack_message(
                    bot_token=self.config.slack_bot_token,
                    channel=self.config.slack_channel,
                    text=text,
                    api_base_url=self.config.slack_api_base_url,
                    tls_relaxed_x509=self.config.tls_relaxed_x509,
                )
                channels.append("slack")
            except Exception as exc:
                errors.append(f"slack: {exc}")
        elif self.config.outbox_enabled:
            try:
                append_outbox_line(
                    self.config.outbox_file,
                    text=text,
                    max_lines=self.config.outbox_max_lines,
                )
                channels.append("outbox")
            except Exception as exc:
                errors.append(f"outbox: {exc}")

        if self.config.desktop_notify:
            try:
                if send_desktop_notification(title, text):
                    channels.append("desktop")
                else:
                    errors.append("desktop: notifier unavailable on this system")
            except Exception as exc:
                errors.append(f"desktop: {exc}")

        if self.config.stdout_notify:
            print(f"[{title}] {text}")
            channels.append("stdout")

        return NotificationOutcome(
            delivered=len(channels) > 0,
            channels=tuple(channels),
            errors=tuple(errors),
        )

    def check_configuration(self) -> str:
        active: List[str] = []
        if self.config.slack_bot_token:
            active.append(f"slack(channel={self.config.slack_channel})")
        elif self.config.outbox_enabled:
            active.append(
                f"outbox(path={self.config.outbox_file}, max_lines={self.config.outbox_max_lines})"
            )
        if self.config.desktop_notify:
            active.append("desktop")
        if self.config.stdout_notify:
            active.append("stdout")
        if not active:
            return "WARN (no notification channel enabled; notifications will retry until one is configured)"
        return f"OK (channels: {', '.join(active)})"
