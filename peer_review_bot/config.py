"""Configuration loading and validation for Peer Review Bot and Slack Relay.

Parses KEY=VALUE ``.env`` files directly in Python (never shell-sourced),
supporting spaces, parentheses, single/double quotes, inline comments, and
empty values cleanly. Follows XDG Base Directory conventions on Linux with
explicit overrides for every path.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Mapping, Optional, Tuple


class ConfigError(ValueError):
    """Raised when configuration values are missing or malformed."""


def parse_env_line(line: str, line_no: int = 0) -> Optional[Tuple[str, str]]:
    """Parse a single KEY=VALUE line safely without invoking a shell."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    if stripped.startswith("export "):
        stripped = stripped[len("export ") :].strip()
    if "=" not in stripped:
        raise ConfigError(f"Malformed config line {line_no}: missing '='")

    key, raw_value = stripped.split("=", 1)
    key = key.strip()
    if not key or not all(ch.isalnum() or ch == "_" for ch in key) or key[0].isdigit():
        raise ConfigError(f"Invalid config key {key!r} on line {line_no}")

    val = raw_value.strip()
    if not val:
        return key, ""

    if val[0] in ('"', "'"):
        quote = val[0]
        out_chars = []
        escaped = False
        closed = False
        idx = 1
        while idx < len(val):
            ch = val[idx]
            if escaped:
                if quote == '"' and ch == "n":
                    out_chars.append("\n")
                elif quote == '"' and ch == "t":
                    out_chars.append("\t")
                else:
                    out_chars.append(ch)
                escaped = False
            elif ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                closed = True
                idx += 1
                break
            else:
                out_chars.append(ch)
            idx += 1
        if not closed:
            raise ConfigError(f"Unterminated quote for key {key!r} on line {line_no}")
        trailing = val[idx:].strip()
        if trailing and not trailing.startswith("#"):
            raise ConfigError(
                f"Unexpected trailing characters after quoted value for {key!r} on line {line_no}"
            )
        return key, "".join(out_chars)

    comment_idx = val.find(" #")
    if comment_idx != -1:
        val = val[:comment_idx].rstrip()
    return key, val


def load_env_file(path: Path) -> Dict[str, str]:
    """Read a KEY=VALUE file into a dictionary."""
    if not path.is_file():
        raise ConfigError(f"Config file not found: {path}")
    values: Dict[str, str] = {}
    text = path.read_text(encoding="utf-8")
    for line_no, line in enumerate(text.splitlines(), start=1):
        parsed = parse_env_line(line, line_no)
        if parsed is not None:
            key, val = parsed
            values[key] = val
    return values


def _parse_bool(raw: Optional[str], default: bool = False) -> bool:
    if raw is None or raw == "":
        return default
    lowered = raw.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"Invalid boolean value: {raw!r}")


def _parse_int(raw: Optional[str], default: int, min_value: int = 0) -> int:
    if raw is None or raw == "":
        return default
    try:
        parsed = int(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"Invalid integer value: {raw!r}") from exc
    if parsed < min_value:
        raise ConfigError(f"Integer value {parsed} must be >= {min_value}")
    return parsed


def _parse_csv(raw: Optional[str], default: Tuple[str, ...]) -> Tuple[str, ...]:
    if raw is None or not raw.strip():
        return default
    items = tuple(part.strip() for part in raw.split(",") if part.strip())
    return items or default


def default_data_dir(env: Mapping[str, str]) -> Path:
    """Resolve platform-appropriate state/data directory (XDG on Linux)."""
    if sys.platform.startswith("linux"):
        base = Path(env.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
        return base / "peer-review-bot"
    return Path.home() / ".peer-review-bot"


def default_config_path(env: Mapping[str, str]) -> Path:
    """Resolve default config file path (XDG on Linux)."""
    if sys.platform.startswith("linux"):
        base = Path(env.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
        return base / "peer-review-bot" / "config.env"
    return Path.home() / ".peer-review-bot" / "config.env"


@dataclass(frozen=True)
class BotConfig:
    """Fully resolved runtime settings for a single bot pass."""

    # Issue tracker
    tracker_base_url: str = ""
    tracker_query: str = "assignee = currentUser() AND status = 'In Review'"
    tracker_email: str = ""
    tracker_token: str = ""
    tracker_auth_mode: str = "bearer"  # "bearer", "basic", or "none"
    tracker_timeout_seconds: int = 30
    review_statuses: Tuple[str, ...] = ("In Review", "Peer Review")
    done_statuses: Tuple[str, ...] = ("Done", "Approved", "Closed")

    # Reviewer backend
    reviewer_mode: str = "http"  # "http" or "demo"
    reviewer_url: str = ""
    reviewer_token: str = ""
    reviewer_model: str = "default"
    reviewer_timeout_seconds: int = 120
    prompt_file: Optional[Path] = None
    prompt_template: str = ""

    # Artifact extraction
    artifact_fence_lang: str = "sql"
    artifact_extension: str = ".sql"

    # Storage & bounded files
    output_dir: Path = field(default_factory=lambda: Path("./output"))
    state_file: Path = field(default_factory=lambda: Path("./state.json"))
    lock_file: Path = field(default_factory=lambda: Path("./bot.lock"))
    log_file: Path = field(default_factory=lambda: Path("./bot.log"))
    log_max_bytes: int = 1_048_576  # 1 MiB
    log_backup_count: int = 3

    # Notifications & outbox
    slack_bot_token: str = ""
    slack_channel: str = ""
    slack_api_base_url: str = "https://slack.com/api"
    outbox_enabled: bool = False
    outbox_file: Path = field(default_factory=lambda: Path("./outbox.jsonl"))
    outbox_max_lines: int = 500
    desktop_notify: bool = False
    stdout_notify: bool = True

    # Operational safety, throttling & wake handling
    tls_relaxed_x509: bool = False
    failure_quiet_minutes: int = 60
    skip_dark_wake_check: bool = False
    dark_wake_max_age_seconds: int = 300
    bot_debug: bool = False

    # Optional read-only database validation (disabled by default)
    validation_enabled: bool = False
    validation_python: str = ""
    validation_adapter: str = ""
    validation_dsn: str = ""
    validation_dialect: str = "generic"
    validation_functions_file: Optional[Path] = None
    validation_row_cap: int = 50
    validation_query_timeout_seconds: int = 15
    validation_file_timeout_seconds: int = 60
    validation_prod_only_schemas: Tuple[str, ...] = ()

    def validate_for_run(self) -> None:
        """Validate required settings before executing a live pass."""
        if not self.tracker_base_url:
            raise ConfigError("TRACKER_BASE_URL is required.")
        if self.reviewer_mode not in ("http", "demo"):
            raise ConfigError(
                f"REVIEWER_MODE must be 'http' or 'demo', got {self.reviewer_mode!r}"
            )
        if self.reviewer_mode == "http" and not self.reviewer_url:
            raise ConfigError("REVIEWER_URL is required when REVIEWER_MODE=http.")
        if self.tracker_auth_mode not in ("bearer", "basic", "none"):
            raise ConfigError(
                f"TRACKER_AUTH_MODE must be 'bearer', 'basic', or 'none', got {self.tracker_auth_mode!r}"
            )
        if self.tracker_auth_mode == "basic" and (not self.tracker_email or not self.tracker_token):
            raise ConfigError(
                "TRACKER_EMAIL and TRACKER_TOKEN are required when TRACKER_AUTH_MODE=basic."
            )
        if self.slack_bot_token and not self.slack_channel:
            raise ConfigError("SLACK_CHANNEL is required when SLACK_BOT_TOKEN is set.")
        if self.validation_enabled and not self.validation_adapter:
            raise ConfigError("VALIDATION_ADAPTER is required when VALIDATION_ENABLED=true.")


# Canonical list of every setting key loaded by load_bot_config (checked by docs-sync tests).
BOT_CONFIG_KEYS: Tuple[str, ...] = (
    "BOT_DATA_DIR",
    "TRACKER_BASE_URL",
    "TRACKER_QUERY",
    "TRACKER_EMAIL",
    "TRACKER_TOKEN",
    "TRACKER_AUTH_MODE",
    "TRACKER_TIMEOUT_SECONDS",
    "REVIEW_STATUSES",
    "DONE_STATUSES",
    "REVIEWER_MODE",
    "REVIEWER_URL",
    "REVIEWER_TOKEN",
    "REVIEWER_MODEL",
    "REVIEWER_TIMEOUT_SECONDS",
    "REVIEWER_PROMPT_FILE",
    "REVIEWER_PROMPT_TEMPLATE",
    "ARTIFACT_FENCE_LANG",
    "ARTIFACT_EXTENSION",
    "OUTPUT_DIR",
    "STATE_FILE",
    "LOCK_FILE",
    "LOG_FILE",
    "LOG_MAX_BYTES",
    "LOG_BACKUP_COUNT",
    "SLACK_BOT_TOKEN",
    "SLACK_CHANNEL",
    "SLACK_API_BASE_URL",
    "OUTBOX_ENABLED",
    "OUTBOX_FILE",
    "OUTBOX_MAX_LINES",
    "DESKTOP_NOTIFY",
    "STDOUT_NOTIFY",
    "TLS_RELAXED_X509",
    "FAILURE_QUIET_MINUTES",
    "SKIP_DARK_WAKE_CHECK",
    "DARK_WAKE_MAX_AGE_SECONDS",
    "BOT_DEBUG",
    "VALIDATION_ENABLED",
    "VALIDATION_PYTHON",
    "VALIDATION_ADAPTER",
    "VALIDATION_DSN",
    "VALIDATION_DIALECT",
    "VALIDATION_FUNCTIONS_FILE",
    "VALIDATION_ROW_CAP",
    "VALIDATION_QUERY_TIMEOUT_SECONDS",
    "VALIDATION_FILE_TIMEOUT_SECONDS",
    "VALIDATION_PROD_ONLY_SCHEMAS",
)


def load_bot_config(
    config_file: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> BotConfig:
    """Load BotConfig merging config file values with environment overrides.

    Process environment variables take precedence over config file entries so
    schedulers and tests can override individual settings cleanly.
    """
    env = dict(os.environ if environ is None else environ)
    file_values: Dict[str, str] = {}
    if config_file is not None:
        file_values = load_env_file(config_file)

    merged: Dict[str, str] = {**file_values, **env}
    base_dir = Path(merged.get("BOT_DATA_DIR") or default_data_dir(merged)).expanduser()

    def _path(key: str, default_path: Path) -> Path:
        raw = merged.get(key, "").strip()
        return Path(raw).expanduser() if raw else default_path

    def _opt_path(key: str) -> Optional[Path]:
        raw = merged.get(key, "").strip()
        return Path(raw).expanduser() if raw else None

    ext = merged.get("ARTIFACT_EXTENSION", ".sql").strip() or ".sql"
    if not ext.startswith("."):
        ext = f".{ext}"

    return BotConfig(
        tracker_base_url=merged.get("TRACKER_BASE_URL", "").strip().rstrip("/"),
        tracker_query=merged.get(
            "TRACKER_QUERY",
            "assignee = currentUser() AND status = 'In Review'",
        ).strip(),
        tracker_email=merged.get("TRACKER_EMAIL", "").strip(),
        tracker_token=merged.get("TRACKER_TOKEN", "").strip(),
        tracker_auth_mode=(merged.get("TRACKER_AUTH_MODE", "bearer").strip().lower() or "bearer"),
        tracker_timeout_seconds=_parse_int(merged.get("TRACKER_TIMEOUT_SECONDS"), 30, 1),
        review_statuses=_parse_csv(merged.get("REVIEW_STATUSES"), ("In Review", "Peer Review")),
        done_statuses=_parse_csv(merged.get("DONE_STATUSES"), ("Done", "Approved", "Closed")),
        reviewer_mode=(merged.get("REVIEWER_MODE", "http").strip().lower() or "http"),
        reviewer_url=merged.get("REVIEWER_URL", "").strip(),
        reviewer_token=merged.get("REVIEWER_TOKEN", "").strip(),
        reviewer_model=merged.get("REVIEWER_MODEL", "default").strip() or "default",
        reviewer_timeout_seconds=_parse_int(merged.get("REVIEWER_TIMEOUT_SECONDS"), 120, 1),
        prompt_file=_opt_path("REVIEWER_PROMPT_FILE"),
        prompt_template=merged.get("REVIEWER_PROMPT_TEMPLATE", ""),
        artifact_fence_lang=merged.get("ARTIFACT_FENCE_LANG", "sql").strip(),
        artifact_extension=ext,
        output_dir=_path("OUTPUT_DIR", base_dir / "output"),
        state_file=_path("STATE_FILE", base_dir / "state.json"),
        lock_file=_path("LOCK_FILE", base_dir / "bot.lock"),
        log_file=_path("LOG_FILE", base_dir / "bot.log"),
        log_max_bytes=_parse_int(merged.get("LOG_MAX_BYTES"), 1_048_576, 1024),
        log_backup_count=_parse_int(merged.get("LOG_BACKUP_COUNT"), 3, 0),
        slack_bot_token=merged.get("SLACK_BOT_TOKEN", "").strip(),
        slack_channel=merged.get("SLACK_CHANNEL", "").strip(),
        slack_api_base_url=merged.get("SLACK_API_BASE_URL", "https://slack.com/api").strip().rstrip("/"),
        outbox_enabled=_parse_bool(merged.get("OUTBOX_ENABLED"), default=False),
        outbox_file=_path("OUTBOX_FILE", base_dir / "outbox.jsonl"),
        outbox_max_lines=_parse_int(merged.get("OUTBOX_MAX_LINES"), 500, 1),
        desktop_notify=_parse_bool(merged.get("DESKTOP_NOTIFY"), default=False),
        stdout_notify=_parse_bool(merged.get("STDOUT_NOTIFY"), default=True),
        tls_relaxed_x509=_parse_bool(merged.get("TLS_RELAXED_X509"), default=False),
        failure_quiet_minutes=_parse_int(merged.get("FAILURE_QUIET_MINUTES"), 60, 0),
        skip_dark_wake_check=_parse_bool(merged.get("SKIP_DARK_WAKE_CHECK"), default=False),
        dark_wake_max_age_seconds=_parse_int(merged.get("DARK_WAKE_MAX_AGE_SECONDS"), 300, 10),
        bot_debug=_parse_bool(merged.get("BOT_DEBUG"), default=False),
        validation_enabled=_parse_bool(merged.get("VALIDATION_ENABLED"), default=False),
        validation_python=merged.get("VALIDATION_PYTHON", "").strip(),
        validation_adapter=merged.get("VALIDATION_ADAPTER", "").strip(),
        validation_dsn=merged.get("VALIDATION_DSN", "").strip(),
        validation_dialect=merged.get("VALIDATION_DIALECT", "generic").strip().lower() or "generic",
        validation_functions_file=_opt_path("VALIDATION_FUNCTIONS_FILE"),
        validation_row_cap=_parse_int(merged.get("VALIDATION_ROW_CAP"), 50, 1),
        validation_query_timeout_seconds=_parse_int(
            merged.get("VALIDATION_QUERY_TIMEOUT_SECONDS"), 15, 1
        ),
        validation_file_timeout_seconds=_parse_int(
            merged.get("VALIDATION_FILE_TIMEOUT_SECONDS"), 60, 1
        ),
        validation_prod_only_schemas=_parse_csv(merged.get("VALIDATION_PROD_ONLY_SCHEMAS"), ()),
    )
