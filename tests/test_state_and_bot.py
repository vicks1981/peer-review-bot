"""Unit tests for bot safeguards: reviewed-vs-notified, baseline, dry-run, pruning, bounds."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Optional

from peer_review_bot.__main__ import run_pass
from peer_review_bot.config import BotConfig
from peer_review_bot.notify import NotificationOutcome, NotifierChain, OutboxError, append_outbox_line
from peer_review_bot.reviewer import DemoReviewer, ReviewResult
from peer_review_bot.state import BotState
from peer_review_bot.tracker import IssueItem


class _MemoryTracker:
    def __init__(self, items: List[IssueItem], statuses: Optional[Dict[str, str]] = None) -> None:
        self.items = list(items)
        self.statuses = dict(statuses or {i.key: i.status for i in items})

    def fetch_review_items(self) -> List[IssueItem]:
        return [i for i in self.items if self.statuses.get(i.key) == "In Review"]

    def fetch_issue_status(self, key: str) -> Optional[str]:
        return self.statuses.get(key)

    def check_connection(self) -> str:
        return "OK"


class _CountingReviewer:
    def __init__(self) -> None:
        self.calls: List[str] = []
        self._delegate = DemoReviewer("sql")

    def review(self, item: IssueItem) -> ReviewResult:
        self.calls.append(item.key)
        return self._delegate.review(item)

    def check_connection(self) -> str:
        return "OK"


class _ToggleNotifier(NotifierChain):
    def __init__(self, config: BotConfig, should_succeed: bool) -> None:
        super().__init__(config)
        self.should_succeed = should_succeed
        self.sent: List[str] = []

    def notify(self, title: str, text: str) -> NotificationOutcome:
        if not self.should_succeed:
            return NotificationOutcome(delivered=False, channels=(), errors=("simulated outage",))
        self.sent.append(text)
        return NotificationOutcome(delivered=True, channels=("mock",), errors=())


class BotSafeguardsTests(unittest.TestCase):
    def _make_config(self, root: Path) -> BotConfig:
        return BotConfig(
            tracker_base_url="https://tracker.example.com",
            reviewer_mode="demo",
            output_dir=root / "output",
            state_file=root / "state.json",
            lock_file=root / "bot.lock",
            log_file=root / "bot.log",
            outbox_enabled=True,
            outbox_file=root / "outbox.jsonl",
            stdout_notify=False,
            skip_dark_wake_check=True,
        )

    def test_failed_notification_does_not_repeat_review_and_retries_next_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_config(Path(tmp))
            item = IssueItem(key="PRJ-10", summary="Migration review", status="In Review")
            tracker = _MemoryTracker([item])
            reviewer = _CountingReviewer()
            notifier = _ToggleNotifier(cfg, should_succeed=False)

            s1 = run_pass(cfg, tracker, reviewer, notifier)
            self.assertEqual(s1.reviewed, 1)
            self.assertEqual(s1.notified, 0)
            self.assertEqual(s1.errors, 1)
            self.assertEqual(reviewer.calls, ["PRJ-10"])
            self.assertTrue((cfg.output_dir / "PRJ-10.sql").is_file())

            # State records reviewed=True, notified=False
            state = BotState.load(cfg.state_file)
            self.assertTrue(state.is_reviewed("PRJ-10"))
            self.assertTrue(state.needs_notification("PRJ-10"))

            # Pass 2: notifier recovers -> delivers WITHOUT re-calling reviewer
            notifier.should_succeed = True
            s2 = run_pass(cfg, tracker, reviewer, notifier)
            self.assertEqual(s2.reviewed, 0)
            self.assertEqual(s2.retried_notifications, 1)
            self.assertEqual(s2.notified, 1)
            self.assertEqual(reviewer.calls, ["PRJ-10"])  # Still only 1 review call!
            self.assertEqual(len(notifier.sent), 1)

    def test_baseline_marks_existing_items_seen_without_reviewing_or_notifying(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_config(Path(tmp))
            items = [
                IssueItem(key="PRJ-1", summary="Existing 1", status="In Review"),
                IssueItem(key="PRJ-2", summary="Existing 2", status="In Review"),
            ]
            tracker = _MemoryTracker(items)
            reviewer = _CountingReviewer()
            notifier = _ToggleNotifier(cfg, should_succeed=True)

            s_base = run_pass(cfg, tracker, reviewer, notifier, baseline=True)
            self.assertEqual(s_base.baselined, 2)
            self.assertEqual(reviewer.calls, [])
            self.assertEqual(notifier.sent, [])
            self.assertFalse(cfg.output_dir.exists())

            # Next normal pass sees them as already handled; new item PRJ-3 triggers review
            new_item = IssueItem(key="PRJ-3", summary="Brand new", status="In Review")
            tracker.items.append(new_item)
            tracker.statuses["PRJ-3"] = "In Review"

            s_next = run_pass(cfg, tracker, reviewer, notifier)
            self.assertEqual(s_next.reviewed, 1)
            self.assertEqual(reviewer.calls, ["PRJ-3"])
            self.assertEqual(len(notifier.sent), 1)

    def test_global_dry_run_has_zero_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_config(root)
            cfg.output_dir.mkdir(parents=True)
            (cfg.output_dir / "PRJ-OLD.sql").write_text("old", encoding="utf-8")

            item = IssueItem(key="PRJ-NEW", summary="New ticket", status="In Review")
            tracker = _MemoryTracker([item], statuses={"PRJ-NEW": "In Review", "PRJ-OLD": "Done"})
            reviewer = _CountingReviewer()
            notifier = _ToggleNotifier(cfg, should_succeed=True)

            summary = run_pass(cfg, tracker, reviewer, notifier, dry_run=True)
            self.assertTrue(summary.dry_run)
            self.assertEqual(summary.reviewed, 1)
            self.assertEqual(summary.archived, 1)
            self.assertEqual(reviewer.calls, [])
            self.assertEqual(notifier.sent, [])
            self.assertFalse(cfg.state_file.exists())
            self.assertFalse(cfg.outbox_file.exists())
            self.assertTrue((cfg.output_dir / "PRJ-OLD.sql").is_file())
            self.assertFalse((cfg.output_dir / "Processed").exists())

    def test_pruning_allows_reassigned_item_to_trigger_again_without_overwriting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_config(Path(tmp))
            item = IssueItem(key="PRJ-7", summary="Config change", status="In Review")
            tracker = _MemoryTracker([item])
            reviewer = _CountingReviewer()
            notifier = _ToggleNotifier(cfg, should_succeed=True)

            run_pass(cfg, tracker, reviewer, notifier)
            self.assertEqual(reviewer.calls, ["PRJ-7"])

            # Item leaves review temporarily (In Progress), so state prunes PRJ-7
            tracker.statuses["PRJ-7"] = "In Progress"
            s_prune = run_pass(cfg, tracker, reviewer, notifier)
            self.assertEqual(s_prune.pruned, 1)

            # Re-assigned back into review -> triggers fresh review without overwriting PRJ-7.sql
            tracker.statuses["PRJ-7"] = "In Review"
            s_again = run_pass(cfg, tracker, reviewer, notifier)
            self.assertEqual(s_again.reviewed, 1)
            self.assertEqual(reviewer.calls, ["PRJ-7", "PRJ-7"])
            self.assertTrue((cfg.output_dir / "PRJ-7.sql").is_file())
            self.assertTrue((cfg.output_dir / "PRJ-7_1.sql").is_file())

    def test_outbox_enforces_max_lines_bound(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            outbox = Path(tmp) / "outbox.jsonl"
            append_outbox_line(outbox, "msg 1", max_lines=2)
            append_outbox_line(outbox, "msg 2", max_lines=2)
            with self.assertRaises(OutboxError):
                append_outbox_line(outbox, "msg 3", max_lines=2)


if __name__ == "__main__":
    unittest.main()
