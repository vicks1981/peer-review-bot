"""Atomic state tracking: reviewed vs. notified vs. unvalidated + failure records.

State persists:
- ``items``: per-issue records with ``reviewed``, ``notified``, ``unvalidated``,
  and artifact paths so failed notifications or unreachable-DB validations retry
  without repeating paid reviewer calls.
- ``failures``: per-item and whole-pass (``"__pass__"``) failure classification
  and throttling timestamps so alerts never spam and recovery emits one notice.
- ``last_pass_at`` and ``last_dark_wake_*`` metadata surfaced by ``--check``.
- Backwards-compatible loading of legacy list/seen-set state files.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass
class ItemRecord:
    """Per-issue lifecycle record persisted in state.json."""

    key: str
    reviewed: bool = True
    notified: bool = False
    unvalidated: bool = False
    artifact_path: str = ""
    raw_path: str = ""
    results_path: str = ""
    summary: str = ""
    notification_text: str = ""
    updated_at: str = ""


@dataclass
class FailureRecord:
    """Tracks classified failures for throttled notices and recovery."""

    kind: str
    since: str
    count: int = 1
    last_announced: str = ""
    last_message: str = ""


class BotState:
    """In-memory view of state.json with atomic temp-file + replace saves."""

    def __init__(
        self,
        items: Optional[Dict[str, ItemRecord]] = None,
        failures: Optional[Dict[str, FailureRecord]] = None,
        last_pass_at: str = "",
        last_dark_wake_defer_at: str = "",
        last_dark_wake_evidence: str = "",
    ) -> None:
        self.items: Dict[str, ItemRecord] = items or {}
        self.failures: Dict[str, FailureRecord] = failures or {}
        self.last_pass_at: str = last_pass_at
        self.last_dark_wake_defer_at: str = last_dark_wake_defer_at
        self.last_dark_wake_evidence: str = last_dark_wake_evidence

    @classmethod
    def load(cls, path: Path) -> "BotState":
        if not path.is_file():
            return cls()
        raw = json.loads(path.read_text(encoding="utf-8"))

        # Legacy flat-list state file: treat every entry as seen (reviewed & notified)
        if isinstance(raw, list):
            records = {
                str(k): ItemRecord(key=str(k), reviewed=True, notified=True)
                for k in raw
                if str(k).strip()
            }
            return cls(items=records)

        if not isinstance(raw, dict):
            return cls()

        records: Dict[str, ItemRecord] = {}
        # Legacy {"seen": [...]} format
        if "items" not in raw and isinstance(raw.get("seen"), list):
            for k in raw["seen"]:
                key_str = str(k).strip()
                if key_str:
                    records[key_str] = ItemRecord(key=key_str, reviewed=True, notified=True)

        raw_items = raw.get("items", {})
        if isinstance(raw_items, dict):
            for key, payload in raw_items.items():
                if not isinstance(payload, dict):
                    continue
                records[key] = ItemRecord(
                    key=str(payload.get("key", key)),
                    reviewed=bool(payload.get("reviewed", True)),
                    notified=bool(payload.get("notified", False)),
                    unvalidated=bool(payload.get("unvalidated", False)),
                    artifact_path=str(payload.get("artifact_path", "")),
                    raw_path=str(payload.get("raw_path", "")),
                    results_path=str(payload.get("results_path", "")),
                    summary=str(payload.get("summary", "")),
                    notification_text=str(payload.get("notification_text", "")),
                    updated_at=str(payload.get("updated_at", "")),
                )

        failures: Dict[str, FailureRecord] = {}
        raw_failures = raw.get("failures", {})
        if isinstance(raw_failures, dict):
            for target, payload in raw_failures.items():
                if not isinstance(payload, dict):
                    continue
                failures[target] = FailureRecord(
                    kind=str(payload.get("kind", "other")),
                    since=str(payload.get("since", "")),
                    count=int(payload.get("count", 1)),
                    last_announced=str(payload.get("last_announced", "")),
                    last_message=str(payload.get("last_message", "")),
                )

        return cls(
            items=records,
            failures=failures,
            last_pass_at=str(raw.get("last_pass_at", "")),
            last_dark_wake_defer_at=str(raw.get("last_dark_wake_defer_at", "")),
            last_dark_wake_evidence=str(raw.get("last_dark_wake_evidence", "")),
        )

    def save(self, path: Path) -> None:
        """Write state atomically via temp file + os.replace."""
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 2,
            "updated_at": _utc_now_iso(),
            "last_pass_at": self.last_pass_at,
            "last_dark_wake_defer_at": self.last_dark_wake_defer_at,
            "last_dark_wake_evidence": self.last_dark_wake_evidence,
            "items": {k: asdict(v) for k, v in sorted(self.items.items())},
            "failures": {k: asdict(v) for k, v in sorted(self.failures.items())},
        }
        serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(serialized)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def is_reviewed(self, key: str) -> bool:
        rec = self.items.get(key)
        return bool(rec and rec.reviewed)

    def needs_notification(self, key: str) -> bool:
        rec = self.items.get(key)
        return bool(rec and rec.reviewed and not rec.notified)

    def needs_validation(self, key: str) -> bool:
        rec = self.items.get(key)
        return bool(rec and rec.reviewed and rec.unvalidated)

    def mark_reviewed(
        self,
        key: str,
        artifact_path: str,
        raw_path: str,
        summary: str,
        notification_text: str,
        unvalidated: bool = False,
        results_path: str = "",
    ) -> ItemRecord:
        record = ItemRecord(
            key=key,
            reviewed=True,
            notified=False,
            unvalidated=unvalidated,
            artifact_path=artifact_path,
            raw_path=raw_path,
            results_path=results_path,
            summary=summary,
            notification_text=notification_text,
            updated_at=_utc_now_iso(),
        )
        self.items[key] = record
        return record

    def mark_notified(self, key: str) -> None:
        if key in self.items:
            self.items[key].notified = True
            self.items[key].updated_at = _utc_now_iso()

    def mark_validated(self, key: str, results_path: str = "") -> None:
        if key in self.items:
            self.items[key].unvalidated = False
            if results_path:
                self.items[key].results_path = results_path
            self.items[key].updated_at = _utc_now_iso()

    def mark_unvalidated(self, key: str) -> None:
        if key in self.items:
            self.items[key].unvalidated = True
            self.items[key].updated_at = _utc_now_iso()

    def mark_baseline(self, key: str, summary: str = "") -> ItemRecord:
        """Mark an existing in-review item as seen without reviewing or notifying."""
        record = ItemRecord(
            key=key,
            reviewed=True,
            notified=True,
            unvalidated=False,
            summary=summary,
            updated_at=_utc_now_iso(),
        )
        self.items[key] = record
        return record

    def forget_item(self, key: str) -> None:
        """Remove all recorded state and failure history for ``key`` (used by --rereview)."""
        self.items.pop(key, None)
        self.failures.pop(key, None)

    def record_failure(
        self,
        target: str,
        kind: str,
        message: str,
        announced: bool = False,
        now_iso: Optional[str] = None,
    ) -> FailureRecord:
        ts = now_iso or _utc_now_iso()
        existing = self.failures.get(target)
        if existing is None or existing.kind != kind:
            rec = FailureRecord(
                kind=kind,
                since=ts,
                count=1,
                last_announced=ts if announced else "",
                last_message=message,
            )
        else:
            rec = FailureRecord(
                kind=kind,
                since=existing.since or ts,
                count=existing.count + 1,
                last_announced=ts if announced else existing.last_announced,
                last_message=message,
            )
        self.failures[target] = rec
        return rec

    def clear_failure(self, target: str) -> Optional[FailureRecord]:
        """Clear and return any prior FailureRecord for ``target``."""
        return self.failures.pop(target, None)

    def prune_to_active(self, active_review_keys: Iterable[str]) -> List[str]:
        """Keep only items still in review so a later re-assignment triggers again."""
        active_set = set(active_review_keys)
        removed = [k for k in sorted(self.items) if k not in active_set]
        for key in removed:
            del self.items[key]
            self.failures.pop(key, None)
        return removed
