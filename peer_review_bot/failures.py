"""Failure classification, throttled alerting, and log-only diagnostics."""

from __future__ import annotations

import os
import socket
import urllib.error
from datetime import datetime, timezone
from typing import Mapping, Optional, Tuple

from peer_review_bot.config import BotConfig, ConfigError
from peer_review_bot.http_utils import HttpRequestError
from peer_review_bot.state import FailureRecord

# Environment variable names safe to report as present/absent (never their values).
_DIAGNOSTIC_ENV_NAMES = (
    "TRACKER_BASE_URL",
    "TRACKER_TOKEN",
    "REVIEWER_URL",
    "REVIEWER_TOKEN",
    "SLACK_BOT_TOKEN",
    "SLACK_WEBHOOK_URL",
    "VALIDATION_ENABLED",
    "VALIDATION_ADAPTER",
    "TLS_RELAXED_X509",
    "XDG_CONFIG_HOME",
    "XDG_STATE_HOME",
)


def classify_failure(exc: BaseException) -> str:
    """Classify any failure into 'auth', 'network', 'config', or 'other'."""
    if isinstance(exc, ConfigError):
        return "config"
    if isinstance(exc, HttpRequestError):
        if exc.status_code in (401, 403):
            return "auth"
        if exc.status_code is None or exc.status_code in (408, 429) or exc.status_code >= 500:
            return "network"
        return "other"
    if isinstance(exc, (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError)):
        return "network"
    msg = str(exc).lower()
    if any(tok in msg for tok in ("unauthorized", "forbidden", "invalid_auth", "not authenticated", "token expired")):
        return "auth"
    if any(tok in msg for tok in ("timed out", "connection refused", "name or service not known", "unreachable", "network error", "temporary failure")):
        return "network"
    return "other"


def remediation_hint(kind: str, service: str, exc: Optional[BaseException] = None) -> str:
    """Return a concise '->' remediation line tailored to failure kind and service."""
    if kind == "auth":
        if service == "tracker":
            return "-> Check TRACKER_TOKEN / TRACKER_EMAIL and TRACKER_AUTH_MODE; regenerate an expired API token."
        if service == "reviewer":
            return "-> Check REVIEWER_TOKEN permissions (token creation may require a dedicated role) and renew if expired."
        if service == "slack":
            return "-> Verify SLACK_BOT_TOKEN scopes (chat:write, im:write) or SLACK_WEBHOOK_URL."
        return "-> Verify credentials and re-authenticate in your login session."
    if kind == "network":
        if service == "validation":
            return "-> Confirm your non-prod database tunnel/proxy is active and reachable from this session."
        return f"-> Confirm {service} endpoint URL is reachable (VPN/proxy active) and TLS_RELAXED_X509 if behind an inspecting proxy."
    if kind == "config":
        return "-> Fix the setting in config.env (or run `python3 -m peer_review_bot --setup`) and re-run `--check`."
    detail = f" ({exc})" if exc else ""
    return f"-> Run with BOT_DEBUG=1 to inspect the full error for {service}{detail}."


def format_failure_diagnostics(
    config: BotConfig,
    environ: Optional[Mapping[str, str]] = None,
    session_note: Optional[str] = None,
) -> str:
    """Build a single log-only diagnostics line (never includes secret values)."""
    env = os.environ if environ is None else environ
    present = [name for name in _DIAGNOSTIC_ENV_NAMES if env.get(name, "").strip()]
    session = session_note or (
        "gui" if env.get("DISPLAY") or env.get("TERM_PROGRAM") or env.get("XPC_SERVICE_NAME") else "headless"
    )
    return (
        f"diagnostics: session={session} reviewer_mode={config.reviewer_mode} "
        f"validation_enabled={config.validation_enabled} "
        f"env_set=[{', '.join(present) if present else 'none'}]"
    )


def _parse_iso(ts: str) -> Optional[datetime]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def should_announce_failure(
    previous: Optional[FailureRecord],
    current_kind: str,
    now: Optional[datetime] = None,
    quiet_seconds: int = 3600,
) -> Tuple[bool, str]:
    """Decide whether to emit a failure notification and explain why.

    Rules:
    - First failure for this target -> announce immediately.
    - Failure kind changed (e.g. network -> auth) -> announce immediately.
    - Same failure kind within ``quiet_seconds`` -> suppress (still logged).
    - Same failure kind after ``quiet_seconds`` -> repeat with count and since timestamp.
    """
    current_time = now or datetime.now(timezone.utc)
    if previous is None or not previous.last_announced:
        return True, "initial"
    if previous.kind != current_kind:
        return True, "kind_changed"
    last_dt = _parse_iso(previous.last_announced)
    if last_dt is None:
        return True, "initial"
    elapsed = (current_time - last_dt).total_seconds()
    if elapsed >= max(0, quiet_seconds):
        return True, "quiet_period_elapsed"
    return False, "throttled"


def format_failure_notice(
    target: str,
    kind: str,
    record: FailureRecord,
    hint: str = "",
) -> str:
    """Format a concise failure alert (never includes raw diagnostics or DB rows)."""
    scope = "Bot pass" if target == "__pass__" else f"Item {target}"
    repeat_note = ""
    if record.count > 1 and record.since:
        repeat_note = f" ({record.count} attempts since {record.since})"
    lines = [
        f":warning: {scope} failed [{kind}]{repeat_note}: {record.last_message}",
    ]
    if hint:
        lines.append(hint)
    return "\n".join(lines)


def format_recovery_notice(target: str, prior: FailureRecord) -> str:
    """Format a single 'working again' recovery message after a prior failure."""
    scope = "Peer Review Bot" if target == "__pass__" else f"Item {target}"
    since = f" (after {prior.count} {prior.kind} failure(s) since {prior.since})" if prior.since else ""
    return f":white_check_mark: {scope} is working again{since}."
