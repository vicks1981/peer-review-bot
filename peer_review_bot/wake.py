"""macOS maintenance-wake (dark wake) detection with live-tested safeguards.

Lessons encoded from production runs:
1. Check two signals when on macOS (power log + kernel sleep/wake timestamps).
2. A person opening the lid during a dark wake logs a "Display is turned on"
   notification rather than a full wake event — a display-on newer than the
   dark wake means the machine is awake.
3. A dark wake older than ``max_age_seconds`` (default 5 minutes) is stale
   (real maintenance wakes return to sleep within ~2 minutes), preventing
   indefinite deferrals when nothing follows the event.
4. Always decode system command output with ``errors="replace"`` so non-UTF-8
   device names in OS logs never crash a pass or health check.
"""

from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional, Tuple

_PMSET_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s+([+-]\d{4})?\s*(.*)$")
_SYSCTL_SEC_RE = re.compile(r"sec\s*=\s*(\d+)")


@dataclass(frozen=True)
class WakeDecision:
    """Outcome and logged evidence of a maintenance-wake check."""

    defer: bool
    reason: str
    evidence: str


def _parse_pmset_timestamp(ts_text: str, tz_text: Optional[str]) -> Optional[datetime]:
    try:
        if tz_text:
            return datetime.strptime(f"{ts_text} {tz_text}", "%Y-%m-%d %H:%M:%S %z")
        return datetime.strptime(ts_text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def parse_pmset_log(
    log_text: str,
    now: Optional[datetime] = None,
    max_age_seconds: int = 300,
) -> Tuple[bool, str]:
    """Inspect macOS ``pmset -g log`` lines and decide if a fresh dark wake is active."""
    latest_event_kind: Optional[str] = None
    latest_event_ts: Optional[datetime] = None
    latest_display_on_ts: Optional[datetime] = None

    for raw_line in (log_text or "").splitlines():
        match = _PMSET_TS_RE.match(raw_line.strip())
        if not match:
            continue
        ts_str, tz_str, rest = match.groups()
        ts = _parse_pmset_timestamp(ts_str, tz_str)
        if ts is None:
            continue

        # Classify strictly on the event column, not arbitrary words starting with "Wake".
        parts = rest.split(None, 1)
        if not parts:
            continue
        token = parts[0]
        body = parts[1] if len(parts) > 1 else ""
        lower_rest = rest.lower()

        if "display is turned on" in lower_rest or "display turned on" in lower_rest:
            if latest_display_on_ts is None or ts >= latest_display_on_ts:
                latest_display_on_ts = ts
            continue

        if token == "DarkWake" or "darkwake from" in lower_rest:
            if latest_event_ts is None or ts >= latest_event_ts:
                latest_event_kind = "dark_wake"
                latest_event_ts = ts
        elif token == "Wake" and ("wake from" in lower_rest or "due to" in lower_rest):
            if latest_event_ts is None or ts >= latest_event_ts:
                latest_event_kind = "full_wake"
                latest_event_ts = ts
        elif token == "Sleep" and ("entering sleep" in lower_rest or "sleep" in body.lower() or not body):
            if latest_event_ts is None or ts >= latest_event_ts:
                latest_event_kind = "sleep"
                latest_event_ts = ts

    if latest_event_kind != "dark_wake" or latest_event_ts is None:
        return False, f"pmset=awake(latest={latest_event_kind or 'none'})"

    if latest_display_on_ts is not None and latest_display_on_ts >= latest_event_ts:
        return (
            False,
            f"pmset=awake(display_on={latest_display_on_ts.isoformat()} >= dark_wake={latest_event_ts.isoformat()})",
        )

    ref_now = now or datetime.now(latest_event_ts.tzinfo or timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=latest_event_ts.tzinfo or timezone.utc)
    age = (ref_now - latest_event_ts).total_seconds()
    if age > max_age_seconds:
        return (
            False,
            f"pmset=stale_dark_wake(age={int(age)}s > max={max_age_seconds}s)",
        )

    return True, f"pmset=dark_wake(ts={latest_event_ts.isoformat()}, age={int(max(0, age))}s)"


def parse_sysctl_sleep_wake(sleep_out: str, wake_out: str) -> Tuple[bool, str]:
    """Compare kern.sleeptime vs kern.waketime timestamps."""
    sleep_m = _SYSCTL_SEC_RE.search(sleep_out or "")
    wake_m = _SYSCTL_SEC_RE.search(wake_out or "")
    if not sleep_m or not wake_m:
        return False, "sysctl=unavailable"
    sleep_sec = int(sleep_m.group(1))
    wake_sec = int(wake_m.group(1))
    if sleep_sec > wake_sec:
        return True, f"sysctl=dark(sleep={sleep_sec} > wake={wake_sec})"
    return False, f"sysctl=awake(sleep={sleep_sec} <= wake={wake_sec})"


def _run_cmd_lenient(argv: list[str], timeout: int = 5) -> Optional[str]:
    try:
        res = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
        if res.returncode != 0:
            return None
        return res.stdout
    except (OSError, subprocess.SubprocessError):
        return None


def check_dark_wake(
    *,
    skip_check: bool = False,
    max_age_seconds: int = 300,
    now: Optional[datetime] = None,
    platform_name: Optional[str] = None,
    run_cmd: Optional[Callable[[list[str]], Optional[str]]] = None,
) -> WakeDecision:
    """Return whether long-running work should be deferred for a maintenance wake."""
    if skip_check:
        return WakeDecision(defer=False, reason="skipped_by_config", evidence="SKIP_DARK_WAKE_CHECK=true")

    plat = platform_name or sys.platform
    if plat != "darwin":
        return WakeDecision(defer=False, reason="non_macos", evidence=f"platform={plat}")

    runner = run_cmd or _run_cmd_lenient
    evidence_parts = []

    pmset_out = runner(["pmset", "-g", "log"])
    if pmset_out is not None:
        pmset_dark, pmset_ev = parse_pmset_log(pmset_out, now=now, max_age_seconds=max_age_seconds)
        evidence_parts.append(pmset_ev)
    else:
        pmset_dark = False
        evidence_parts.append("pmset=unavailable")

    sleep_out = runner(["sysctl", "-n", "kern.sleeptime"])
    wake_out = runner(["sysctl", "-n", "kern.waketime"])
    if sleep_out is not None and wake_out is not None:
        sysctl_dark, sysctl_ev = parse_sysctl_sleep_wake(sleep_out, wake_out)
        evidence_parts.append(sysctl_ev)
    else:
        sysctl_dark = False
        evidence_parts.append("sysctl=unavailable")

    evidence = "; ".join(evidence_parts)
    # If pmset explicitly saw display-on or a stale dark wake, trust that user is awake.
    if pmset_dark:
        return WakeDecision(defer=True, reason="dark_wake_pmset", evidence=evidence)
    if sysctl_dark and "display_on=" not in evidence and "stale_dark_wake" not in evidence:
        return WakeDecision(defer=True, reason="dark_wake_sysctl", evidence=evidence)
    return WakeDecision(defer=False, reason="awake", evidence=evidence)
