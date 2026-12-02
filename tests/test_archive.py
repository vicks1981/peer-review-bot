"""Unit tests for collision-safe, status-driven artifact archiving."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from peer_review_bot.archive import archive_finished_items, next_collision_safe_path


class ArchiveTests(unittest.TestCase):
    def test_collision_safe_path_handles_standard_and_compound_suffixes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            (dest / "PRJ-1.sql").write_text("v0", encoding="utf-8")
            (dest / "PRJ-1_1.sql").write_text("v1", encoding="utf-8")
            self.assertEqual(
                next_collision_safe_path(dest, "PRJ-1.sql").name,
                "PRJ-1_2.sql",
            )

            (dest / "PRJ-1.raw.json").write_text("{}", encoding="utf-8")
            self.assertEqual(
                next_collision_safe_path(dest, "PRJ-1.raw.json").name,
                "PRJ-1_1.raw.json",
            )

    def test_archives_done_items_with_collisions_and_skips_in_review_items(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            processed = out / "Processed"
            processed.mkdir()
            # Pre-existing archived copy to trigger collision handling
            (processed / "PRJ-1.sql").write_text("previous", encoding="utf-8")
            (processed / "PRJ-1.raw.json").write_text('{"old": true}', encoding="utf-8")

            # Active artifacts in output dir
            (out / "PRJ-1.sql").write_text("new-done", encoding="utf-8")
            (out / "PRJ-1.raw.json").write_text('{"new": true}', encoding="utf-8")
            (out / "PRJ-2.sql").write_text("sent-back-to-review", encoding="utf-8")
            (out / "PRJ-3.sql").write_text("blocked-status", encoding="utf-8")

            statuses = {
                "PRJ-1": "Done",
                "PRJ-2": "Done",  # Even if resolver lagged, active_review_keys protects it
                "PRJ-3": "Blocked",
            }

            actions = archive_finished_items(
                output_dir=out,
                artifact_extension=".sql",
                active_review_keys=["PRJ-2"],
                done_statuses=("Done", "Closed"),
                resolve_status=lambda k: statuses.get(k),
                dry_run=False,
            )

            self.assertEqual(len(actions), 2)
            self.assertFalse((out / "PRJ-1.sql").exists())
            self.assertFalse((out / "PRJ-1.raw.json").exists())
            self.assertEqual((processed / "PRJ-1.sql").read_text(encoding="utf-8"), "previous")
            self.assertEqual((processed / "PRJ-1_1.sql").read_text(encoding="utf-8"), "new-done")
            self.assertTrue((processed / "PRJ-1_1.raw.json").is_file())
            # PRJ-2 (sent back to review) and PRJ-3 (not done) remain untouched
            self.assertTrue((out / "PRJ-2.sql").is_file())
            self.assertTrue((out / "PRJ-3.sql").is_file())

    def test_dry_run_makes_no_filesystem_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "PRJ-9.sql").write_text("select 1;", encoding="utf-8")
            actions = archive_finished_items(
                output_dir=out,
                artifact_extension=".sql",
                active_review_keys=[],
                done_statuses=("Done",),
                resolve_status=lambda _: "Done",
                dry_run=True,
            )
            self.assertEqual(len(actions), 1)
            self.assertFalse(actions[0].moved)
            self.assertTrue((out / "PRJ-9.sql").is_file())
            self.assertFalse((out / "Processed").exists())


if __name__ == "__main__":
    unittest.main()
