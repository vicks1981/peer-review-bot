"""Login-session scheduler generator, installer, uninstaller, and status checker.

Why a macOS LaunchAgent (`LimitLoadToSessionType = Aqua`) instead of cron?
- Credentials living in the user's GUI session (keychain, database access
  proxy) are unavailable to cron's background session.
- `StartCalendarInterval` catches up a missed slot once when a sleeping laptop
  wakes (paired with the bot's dark-wake deferral so short maintenance wakes do
  not interrupt long reviews).
"""

from __future__ import annotations

import argparse
import os
import plistlib
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence

DEFAULT_LABEL = "com.example.peer-review-bot"


@dataclass(frozen=True)
class SchedulerStatus:
    installed: bool
    plist_path: Path
    matches_checkout: bool
    configured_script: str
    legacy_cron_active: bool
    detail: str


def default_plist_path(home: Optional[Path] = None, label: str = DEFAULT_LABEL) -> Path:
    base = home or Path.home()
    return base / "Library" / "LaunchAgents" / f"{label}.plist"


def build_launchd_plist(
    repo_root: Path,
    config_path: Path,
    *,
    label: str = DEFAULT_LABEL,
    interval_minutes: int = 15,
    log_dir: Optional[Path] = None,
) -> bytes:
    """Generate a macOS Aqua-session LaunchAgent plist using StartCalendarInterval."""
    script_path = (repo_root / "scripts" / "run_bot.sh").resolve()
    resolved_config = config_path.expanduser().resolve()
    logs = (log_dir or (resolved_config.parent / "logs")).resolve()

    minutes = list(range(0, 60, max(1, min(60, interval_minutes))))
    calendar_intervals = [{"Minute": m} for m in minutes]

    payload = {
        "Label": label,
        "LimitLoadToSessionType": "Aqua",
        "ProgramArguments": ["/bin/sh", str(script_path)],
        "EnvironmentVariables": {
            "PEER_REVIEW_CONFIG": str(resolved_config),
            "PATH": os.environ.get("PATH", "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin"),
        },
        "StartCalendarInterval": calendar_intervals,
        "RunAtLoad": True,
        "StandardOutPath": str(logs / "launchd.stdout.log"),
        "StandardErrorPath": str(logs / "launchd.stderr.log"),
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def _run_tool(argv: List[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )


def has_legacy_cron_entry(marker: str = "peer-review-bot") -> bool:
    """Return True if the user's crontab still contains a peer-review-bot job."""
    try:
        res = _run_tool(["crontab", "-l"])
    except OSError:
        return False
    if res.returncode != 0:
        return False
    for line in res.stdout.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if marker in stripped or "run_bot.sh" in stripped:
            return True
    return False


def inspect_scheduler_status(
    repo_root: Path,
    *,
    home: Optional[Path] = None,
    label: str = DEFAULT_LABEL,
) -> SchedulerStatus:
    """Check whether the LaunchAgent is installed and points at ``repo_root``."""
    plist_path = default_plist_path(home=home, label=label)
    legacy_cron = has_legacy_cron_entry()
    expected_script = str((repo_root / "scripts" / "run_bot.sh").resolve())

    if not plist_path.is_file():
        note = "not installed"
        if legacy_cron:
            note += " (WARNING: legacy crontab entry is still active)"
        return SchedulerStatus(
            installed=False,
            plist_path=plist_path,
            matches_checkout=False,
            configured_script="",
            legacy_cron_active=legacy_cron,
            detail=note,
        )

    configured_script = ""
    try:
        data = plistlib.loads(plist_path.read_bytes())
        prog_args = data.get("ProgramArguments") or []
        if len(prog_args) >= 2:
            configured_script = str(prog_args[1])
    except Exception:
        configured_script = ""

    matches = Path(configured_script).resolve() == Path(expected_script) if configured_script else False
    parts = [f"installed ({plist_path})"]
    if not matches:
        parts.append(f"points to different checkout: {configured_script or 'unknown'}")
    if legacy_cron:
        parts.append("WARNING: legacy crontab entry is still active")
    return SchedulerStatus(
        installed=True,
        plist_path=plist_path,
        matches_checkout=matches,
        configured_script=configured_script,
        legacy_cron_active=legacy_cron,
        detail="; ".join(parts),
    )


def install_agent(
    repo_root: Path,
    config_path: Path,
    *,
    home: Optional[Path] = None,
    label: str = DEFAULT_LABEL,
    interval_minutes: int = 15,
    dry_run: bool = False,
) -> int:
    """Generate, write, and load the LaunchAgent idempotently."""
    plist_bytes = build_launchd_plist(
        repo_root,
        config_path,
        label=label,
        interval_minutes=interval_minutes,
    )
    plist_path = default_plist_path(home=home, label=label)

    if dry_run:
        print(f"# Target plist: {plist_path}")
        print(plist_bytes.decode("utf-8", errors="replace"))
        if has_legacy_cron_entry():
            print(
                "WARNING: An older crontab entry for peer-review-bot is still active. "
                "Remove it with `crontab -e` to avoid duplicate runs.",
                file=sys.stderr,
            )
        return 0

    plist_path.parent.mkdir(parents=True, exist_ok=True)
    log_dir = config_path.expanduser().resolve().parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    # Unload first for idempotent reinstall
    if plist_path.is_file():
        _run_tool(["launchctl", "unload", str(plist_path)])

    plist_path.write_bytes(plist_bytes)
    res = _run_tool(["launchctl", "load", "-w", str(plist_path)])
    if res.returncode != 0:
        print(
            f"launchctl load failed (exit {res.returncode}): {res.stderr.strip() or res.stdout.strip()}",
            file=sys.stderr,
        )
        return res.returncode

    print(f"Installed login-session LaunchAgent: {plist_path}")
    if has_legacy_cron_entry():
        print(
            "WARNING: An older crontab entry for peer-review-bot is still active. "
            "Remove it with `crontab -e` to avoid duplicate runs.",
            file=sys.stderr,
        )
    return 0


def uninstall_agent(
    *,
    home: Optional[Path] = None,
    label: str = DEFAULT_LABEL,
    dry_run: bool = False,
) -> int:
    """Unload and remove the LaunchAgent cleanly (no-op if not installed)."""
    plist_path = default_plist_path(home=home, label=label)
    if not plist_path.is_file():
        print(f"LaunchAgent not installed ({plist_path}); nothing to remove.")
        return 0
    if dry_run:
        print(f"[dry-run] Would unload and remove {plist_path}")
        return 0

    _run_tool(["launchctl", "unload", str(plist_path)])
    plist_path.unlink(missing_ok=True)
    print(f"Uninstalled LaunchAgent: {plist_path}")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="make_agent",
        description="Generate, install, inspect, or uninstall the macOS Aqua LaunchAgent.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Checkout directory containing scripts/run_bot.sh.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path.home() / ".peer-review-bot" / "config.env",
        help="Path to config.env.",
    )
    parser.add_argument("--label", default=DEFAULT_LABEL, help="LaunchAgent label.")
    parser.add_argument("--interval", type=int, default=15, help="Interval in minutes (default 15).")
    parser.add_argument("--dry-run", action="store_true", help="Print plist / actions without writing or loading.")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--install", action="store_true", help="Install or reinstall LaunchAgent.")
    action.add_argument("--uninstall", action="store_true", help="Unload and delete LaunchAgent.")
    action.add_argument("--status", action="store_true", help="Report LaunchAgent status.")
    args = parser.parse_args(argv)

    if args.install:
        return install_agent(
            args.repo_root,
            args.config,
            label=args.label,
            interval_minutes=args.interval,
            dry_run=args.dry_run,
        )
    if args.uninstall:
        return uninstall_agent(label=args.label, dry_run=args.dry_run)

    status = inspect_scheduler_status(args.repo_root, label=args.label)
    print(f"scheduler: {status.detail}")
    return 0 if (status.installed and status.matches_checkout) else 1


if __name__ == "__main__":
    raise SystemExit(main())
