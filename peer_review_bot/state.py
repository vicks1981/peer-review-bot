"""Atomic state tracking separating 'reviewed' from 'notified'.

Why two flags instead of a single 'seen' set?
If an item's artifact is saved to disk but every configured notifier fails,
recording ``reviewed=True, notified=False`` guarantees the next pass retries
delivery *without* repeating a paid reviewer backend call.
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
    artifact_path: str = ""
    raw_path: str = ""
    summary: str = ""
    notification_text: str = ""
    updated_at: str = ""


class BotState:
    """In-memory view of state.json with atomic temp-file + replace saves."""

    def __init__(self, items: Optional[Dict[str, ItemRecord]] = None) -> None:
        self.items: Dict[str, ItemRecord] = items or {}

    @classmethod
    def load(cls, path: Path) -> "BotState":
        if not path.is_file():
            return cls()
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw_items = raw.get("items", {}) if isinstance(raw, dict) else {}
        records: Dict[str, ItemRecord] = {}
        for key, payload in raw_items.items():
            if not isinstance(payload, dict):
                continue
            records[key] = ItemRecord(
                key=str(payload.get("key", key)),
                reviewed=bool(payload.get("reviewed", True)),
                notified=bool(payload.get("notified", False)),
                artifact_path=str(payload.get("artifact_path", "")),
                raw_path=str(payload.get("raw_path", "")),
                summary=str(payload.get("summary", "")),
                notification_text=str(payload.get("notification_text", "")),
                updated_at=str(payload.get("updated_at", "")),
            )
        return cls(records)

    def save(self, path: Path) -> None:
        """Write state atomically via temp file + os.replace."""
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "updated_at": _utc_now_iso(),
            "items": {k: asdict(v) for k, v in sorted(self.items.items())},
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

    def mark_reviewed(
        self,
        key: str,
        artifact_path: str,
        raw_path: str,
        summary: str,
        notification_text: str,
    ) -> ItemRecord:
        record = ItemRecord(
            key=key,
            reviewed=True,
            notified=False,
            artifact_path=artifact_path,
            raw_path=raw_path,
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

    def mark_baseline(self, key: str, summary: str = "") -> ItemRecord:
        """Mark an existing in-review item as seen without reviewing or notifying."""
        record = ItemRecord(
            key=key,
            reviewed=True,
            notified=True,
            summary=summary,
            updated_at=_utc_now_iso(),
        )
        self.items[key] = record
        return record

    def prune_to_active(self, active_review_keys: Iterable[str]) -> List[str]:
        """Keep only items still in review so a later re-assignment triggers again."""
        active_set = set(active_review_keys)
        removed = [k for k in sorted(self.items) if k not in active_set]
        for key in removed:
            del self.items[key]
        return removed
