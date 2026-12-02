"""Collision-safe artifact archival into <output>/Processed/.

Rules:
- Only move artifacts belonging to items that have left review and are now in
  a configured "done" status.
- Items still in review (or sent back to review) are never moved.
- Never overwrite existing files in Processed/: collisions receive ``_1``,
  ``_2``, and so on before the file suffix (handling compound suffixes like
  ``.raw.json`` cleanly).
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Sequence, Tuple


def split_artifact_suffix(filename: str) -> Tuple[str, str]:
    """Split a filename into (stem, suffix), preserving compound '.raw.json'."""
    if filename.endswith(".raw.json"):
        return filename[: -len(".raw.json")], ".raw.json"
    p = Path(filename)
    return p.stem, p.suffix


def next_collision_safe_path(dest_dir: Path, filename: str) -> Path:
    """Return a non-existing path inside dest_dir, adding _1, _2... on collision."""
    candidate = dest_dir / filename
    if not candidate.exists():
        return candidate
    stem, suffix = split_artifact_suffix(filename)
    counter = 1
    while True:
        candidate = dest_dir / f"{stem}_{counter}{suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def discover_artifact_keys(output_dir: Path, artifact_extension: str) -> List[str]:
    """Find issue keys that currently have saved artifacts directly in output_dir."""
    if not output_dir.is_dir():
        return []
    keys = set()
    ext = artifact_extension if artifact_extension.startswith(".") else f".{artifact_extension}"
    for entry in output_dir.iterdir():
        if not entry.is_file():
            continue
        if entry.name.endswith(".raw.json"):
            keys.add(entry.name[: -len(".raw.json")])
        elif entry.name.endswith(ext):
            keys.add(entry.name[: -len(ext)])
    return sorted(keys)


def artifact_files_for_key(
    output_dir: Path, key: str, artifact_extension: str
) -> List[Path]:
    """Return existing artifact and raw-response files for a single issue key."""
    ext = artifact_extension if artifact_extension.startswith(".") else f".{artifact_extension}"
    candidates = [
        output_dir / f"{key}{ext}",
        output_dir / f"{key}.raw.json",
    ]
    return [path for path in candidates if path.is_file()]


@dataclass(frozen=True)
class ArchiveAction:
    key: str
    source: Path
    destination: Path
    moved: bool


def archive_finished_items(
    output_dir: Path,
    artifact_extension: str,
    active_review_keys: Iterable[str],
    done_statuses: Sequence[str],
    resolve_status: Callable[[str], Optional[str]],
    dry_run: bool = False,
) -> List[ArchiveAction]:
    """Archive saved artifacts for items that have moved into a done status."""
    active_set = set(active_review_keys)
    done_lower = {s.strip().lower() for s in done_statuses if s.strip()}
    processed_dir = output_dir / "Processed"
    actions: List[ArchiveAction] = []

    for key in discover_artifact_keys(output_dir, artifact_extension):
        # Never move an item currently in review (including items sent back to review)
        if key in active_set:
            continue
        status = resolve_status(key)
        if not status or status.strip().lower() not in done_lower:
            continue

        files = artifact_files_for_key(output_dir, key, artifact_extension)
        if not files:
            continue

        if not dry_run:
            processed_dir.mkdir(parents=True, exist_ok=True)

        for src in files:
            dest = next_collision_safe_path(processed_dir, src.name)
            if not dry_run:
                shutil.move(str(src), str(dest))
            actions.append(
                ArchiveAction(key=key, source=src, destination=dest, moved=not dry_run)
            )

    return actions
