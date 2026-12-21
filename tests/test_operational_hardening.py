"""Tests for Tier 1 operational hardening, pilot fixes, --rereview, --setup, and dark wake."""

from __future__ import annotations

import ast
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

from peer_review_bot.__main__ import run_check, run_pass, run_rereview
from peer_review_bot.config import BotConfig, ConfigError, load_bot_config
from peer_review_bot.failures import classify_failure, format_failure_diagnostics, should_announce_failure
from peer_review_bot.http_utils import HttpRequestError
from peer_review_bot.notify import NotifierChain
from peer_review_bot.reviewer import DemoReviewer, ReviewResult
from peer_review_bot.setup_wizard import run_guided_setup
from peer_review_bot.state import BotState
from peer_review_bot.tracker import IssueItem
from peer_review_bot.wake import WakeDecision, check_dark_wake, parse_pmset_log

REPO_ROOT = Path(__file__).resolve().parent.parent


class _StubTracker:
    def __init__(self, items: List[IssueItem], fail_exc: Optional[Exception] = None) -> None:
        self.items = list(items)
        self.statuses: Dict[str, str] = {i.key: i.status for i in items}
        self.fail_exc = fail_exc

    def fetch_review_items(self) -> List[IssueItem]:
        if self.fail_exc is not None:
            raise self.fail_exc
        return [i for i in self.items if self.statuses.get(i.key) == "In Review"]

    def fetch_issue_status(self, key: str) -> Optional[str]:
        return self.statuses.get(key)

    def check_connection(self) -> str:
        if self.fail_exc is not None:
            raise self.fail_exc
        return f"OK ({len(self.fetch_review_items())} items)"


class _FlakyReviewer:
    def __init__(self, fail_exc: Optional[Exception] = None) -> None:
        self.fail_exc = fail_exc
        self.calls = 0

    def review(self, item: IssueItem) -> ReviewResult:
        self.calls += 1
        if self.fail_exc is not None:
            raise self.fail_exc
        return DemoReviewer("sql").review(item)

    def check_connection(self) -> str:
        if self.fail_exc is not None:
            raise self.fail_exc
        return "OK (flaky reviewer)"


class OperationalHardeningTests(unittest.TestCase):
    def _cfg(self, root: Path, **overrides) -> BotConfig:
        base = dict(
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
            failure_quiet_minutes=60,
        )
        base.update(overrides)
        return BotConfig(**base)

    def test_failure_classification_throttling_and_recovery(self) -> None:
        self.assertEqual(classify_failure(HttpRequestError("denied", status_code=401)), "auth")
        self.assertEqual(classify_failure(HttpRequestError("timeout", status_code=None)), "network")
        self.assertEqual(classify_failure(ConfigError("bad")), "config")
        self.assertEqual(classify_failure(RuntimeError("boom")), "other")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._cfg(root)
            item = IssueItem(key="OPS-1", summary="Test throttling", status="In Review")
            tracker = _StubTracker([item])
            reviewer = _FlakyReviewer(fail_exc=HttpRequestError("network down", status_code=None))
            notifier = NotifierChain(cfg)

            t0 = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)
            # 1st failure -> announced immediately
            run_pass(cfg, tracker, reviewer, notifier, now=t0)
            lines_1 = cfg.outbox_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines_1), 1)
            self.assertIn("[network]", lines_1[0])

            # 2nd same-kind failure 10 min later -> throttled (logged, not announced)
            run_pass(cfg, tracker, reviewer, notifier, now=t0 + timedelta(minutes=10))
            lines_2 = cfg.outbox_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines_2), 1)

            # Failure kind changes (network -> auth) -> announced immediately
            reviewer.fail_exc = HttpRequestError("401 unauthorized", status_code=401)
            run_pass(cfg, tracker, reviewer, notifier, now=t0 + timedelta(minutes=15))
            lines_3 = cfg.outbox_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines_3), 2)
            self.assertIn("[auth]", lines_3[1])

            # Same auth failure after quiet period (65 min later) -> repeat with count & since
            run_pass(cfg, tracker, reviewer, notifier, now=t0 + timedelta(minutes=80))
            lines_4 = cfg.outbox_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines_4), 3)
            self.assertIn("2 attempts since", lines_4[2])

            # Recovery -> emits one "working again" message plus the review notification
            reviewer.fail_exc = None
            run_pass(cfg, tracker, reviewer, notifier, now=t0 + timedelta(minutes=85))
            lines_5 = cfg.outbox_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines_5), 5)
            self.assertIn("working again", lines_5[3])
            self.assertIn("First-pass peer review ready", lines_5[4])

            # Verify diagnostics line never leaks token values
            diag = format_failure_diagnostics(cfg, environ={"TRACKER_TOKEN": "SUPER_SECRET_123"})
            self.assertIn("TRACKER_TOKEN", diag)
            self.assertNotIn("SUPER_SECRET_123", diag)

    def test_rereview_moves_previous_only_on_success_and_refuses_non_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._cfg(root)
            item = IssueItem(key="RR-1", summary="Re-review test", status="In Review")
            tracker = _StubTracker([item])
            reviewer = _FlakyReviewer()
            notifier = NotifierChain(cfg)

            # Baseline first
            run_pass(cfg, tracker, reviewer, notifier, baseline=True)
            self.assertEqual(reviewer.calls, 0)

            # Seed existing output files as if reviewed previously
            cfg.output_dir.mkdir(parents=True, exist_ok=True)
            (cfg.output_dir / "RR-1.sql").write_text("-- old sql\n", encoding="utf-8")
            (cfg.output_dir / "RR-1.raw.json").write_text('{"old": true}\n', encoding="utf-8")
            (cfg.output_dir / "RR-1_results.md").write_text("# old results\n", encoding="utf-8")

            # Dry-run re-review touches nothing
            rc_dry = run_rereview("RR-1", cfg, tracker, reviewer, notifier, dry_run=True)
            self.assertEqual(rc_dry, 0)
            self.assertEqual((cfg.output_dir / "RR-1.sql").read_text(encoding="utf-8"), "-- old sql\n")
            self.assertFalse((cfg.output_dir / "Previous").exists())

            # Failed re-review moves NOTHING
            reviewer.fail_exc = HttpRequestError("503 down", status_code=503)
            rc_fail = run_rereview("RR-1", cfg, tracker, reviewer, notifier, dry_run=False)
            self.assertEqual(rc_fail, 1)
            self.assertEqual((cfg.output_dir / "RR-1.sql").read_text(encoding="utf-8"), "-- old sql\n")
            self.assertFalse((cfg.output_dir / "Previous").exists())

            # Successful re-review moves old files into Previous/<stamp>/ and writes new artifact
            reviewer.fail_exc = None
            rc_ok = run_rereview("RR-1", cfg, tracker, reviewer, notifier, dry_run=False)
            self.assertEqual(rc_ok, 0)
            prev_dirs = list((cfg.output_dir / "Previous").iterdir())
            self.assertEqual(len(prev_dirs), 1)
            moved_names = sorted(p.name for p in prev_dirs[0].iterdir())
            self.assertEqual(moved_names, ["RR-1.raw.json", "RR-1.sql", "RR-1_results.md"])
            self.assertIn("SELECT COUNT(*)", (cfg.output_dir / "RR-1.sql").read_text(encoding="utf-8"))

            # Refuses an item not currently in review
            tracker.statuses["RR-1"] = "Done"
            rc_refused = run_rereview("RR-1", cfg, tracker, reviewer, notifier, dry_run=False)
            self.assertEqual(rc_refused, 1)

    def test_dark_wake_detector_handles_display_on_and_stale_dark_wake(self) -> None:
        now = datetime(2026, 12, 20, 14, 5, 0, tzinfo=timezone.utc)

        # Fresh dark wake (60s ago) -> defer
        fresh_log = "2026-12-20 14:04:00 +0000 DarkWake  DarkWake from Deep Idle\n"
        defer, ev = parse_pmset_log(fresh_log, now=now, max_age_seconds=300)
        self.assertTrue(defer, ev)

        # Person opens lid during dark wake ("Display is turned on" newer than dark wake) -> awake!
        lid_opened_log = (
            "2026-12-20 14:04:00 +0000 DarkWake  DarkWake from Deep Idle\n"
            "2026-12-20 14:04:30 +0000 Notification  Display is turned on\n"
        )
        defer2, ev2 = parse_pmset_log(lid_opened_log, now=now, max_age_seconds=300)
        self.assertFalse(defer2, ev2)
        self.assertIn("display_on=", ev2)

        # Stale dark wake (2 hours old with nothing following) -> awake!
        stale_log = "2026-12-20 12:00:00 +0000 DarkWake  DarkWake from Deep Idle\n"
        defer3, ev3 = parse_pmset_log(stale_log, now=now, max_age_seconds=300)
        self.assertFalse(defer3, ev3)
        self.assertIn("stale_dark_wake", ev3)

        # In a pass: cheap steps (archiving) STILL run during dark wake, while review is deferred
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._cfg(root, skip_dark_wake_check=False)
            cfg.output_dir.mkdir(parents=True, exist_ok=True)
            (cfg.output_dir / "DONE-1.sql").write_text("SELECT 1;\n", encoding="utf-8")
            item = IssueItem(key="NEW-1", summary="Should defer", status="In Review")
            tracker = _StubTracker([item])
            tracker.statuses["DONE-1"] = "Done"
            reviewer = _FlakyReviewer()
            notifier = NotifierChain(cfg)

            summary = run_pass(
                cfg,
                tracker,
                reviewer,
                notifier,
                wake_check_fn=lambda: WakeDecision(True, "dark_wake_pmset", "pmset=dark_wake(age=20s)"),
            )
            self.assertTrue(summary.deferred)
            self.assertEqual(summary.archived, 1)
            self.assertEqual(summary.reviewed, 0)
            self.assertEqual(reviewer.calls, 0)
            self.assertTrue((cfg.output_dir / "Processed" / "DONE-1.sql").is_file())

    def test_non_utf8_bytes_from_real_fake_executable_decoded_leniently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            fake_pmset = bin_dir / "pmset"
            # Emit a real non-UTF-8 byte (Windows-1252 curly apostrophe 0x92) in a device name
            fake_pmset.write_text(
                "#!/bin/sh\n"
                "printf '2026-12-20 14:00:00 +0000 Wake  Wake from Dan\\222s MacBook\\n'\n",
                encoding="utf-8",
            )
            fake_pmset.chmod(0o755)
            fake_sysctl = bin_dir / "sysctl"
            fake_sysctl.write_text("#!/bin/sh\necho '{ sec = 100, usec = 0 }'\n", encoding="utf-8")
            fake_sysctl.chmod(0o755)

            old_path = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{bin_dir}:{old_path}"
            try:
                decision = check_dark_wake(platform_name="darwin")
                self.assertFalse(decision.defer)
                self.assertIn("pmset=awake", decision.evidence)
            finally:
                os.environ["PATH"] = old_path

    def test_source_scan_requires_lenient_decoding_on_all_captured_subprocesses(self) -> None:
        """Fail if any subprocess.run(..., text=True/capture_output=True) omits errors='replace'."""
        offenders: List[str] = []
        for sub in ("peer_review_bot", "relay", "scheduler"):
            for py_file in (REPO_ROOT / sub).rglob("*.py"):
                tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Call):
                        continue
                    func = node.func
                    is_sub_run = (
                        isinstance(func, ast.Attribute)
                        and func.attr == "run"
                        and isinstance(func.value, ast.Name)
                        and func.value.id == "subprocess"
                    )
                    if not is_sub_run:
                        continue
                    kw = {k.arg: k.value for k in node.keywords if k.arg}
                    captures = (
                        isinstance(kw.get("capture_output"), ast.Constant)
                        and kw["capture_output"].value is True
                    ) or (
                        isinstance(kw.get("text"), ast.Constant)
                        and kw["text"].value is True
                    )
                    if captures:
                        err_node = kw.get("errors")
                        if not (isinstance(err_node, ast.Constant) and err_node.value == "replace"):
                            offenders.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}")
        self.assertEqual(offenders, [], f"subprocess.run missing errors='replace': {offenders}")

    def test_guided_setup_writes_chmod_600_and_prints_rereview_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.env"
            answers = iter(
                [
                    "https://tracker.example.com",
                    "user@example.com",
                    "",  # demo reviewer
                    "y",  # baseline
                    "y",  # test notify
                    "n",  # skip scheduler
                ]
            )
            secrets = iter(["tok_tracker_123", ""])
            printed: List[str] = []

            rc = run_guided_setup(
                config_path=cfg_path,
                input_fn=lambda _: next(answers),
                secret_fn=lambda _: next(secrets),
                print_fn=printed.append,
                check_fn=lambda _: 0,
                baseline_fn=lambda _: (3, "DEMO-42"),
                test_notify_fn=lambda _: True,
                install_scheduler_fn=lambda _: 0,
            )
            self.assertEqual(rc, 0)
            self.assertTrue(cfg_path.is_file())
            mode = stat.S_IMODE(cfg_path.stat().st_mode)
            self.assertEqual(mode, 0o600)
            joined = "\n".join(printed)
            self.assertIn("--rereview DEMO-42", joined)
            loaded = load_bot_config(config_file=cfg_path, environ={})
            self.assertEqual(loaded.tracker_auth_mode, "basic")
            self.assertEqual(loaded.reviewer_mode, "demo")

    def test_check_probes_optional_validation_warn_when_off_fail_when_on(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tracker = _StubTracker([])
            reviewer = DemoReviewer("sql")

            # Validation configured, OFF, probe broken -> WARN, exit 0
            cfg_off = self._cfg(
                root,
                validation_enabled=False,
                validation_adapter="peer_review_bot.validation.database:SqliteReadOnlyAdapter",
                stdout_notify=True,
            )
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc_off = run_check(
                    cfg_off,
                    tracker,
                    reviewer,
                    NotifierChain(cfg_off),
                    probe_validation_fn=lambda: (_ for _ in ()).throw(ConnectionError("tunnel closed")),
                    scheduler_status_fn=lambda: "not installed",
                )
            self.assertEqual(rc_off, 0)
            self.assertIn("WARN (disabled, probe failed", out_buf.getvalue())
            self.assertIn("->", out_buf.getvalue())

            # Validation configured, ON, probe broken -> FAIL, exit 1
            cfg_on = self._cfg(
                root,
                validation_enabled=True,
                validation_adapter="peer_review_bot.validation.database:SqliteReadOnlyAdapter",
                stdout_notify=True,
            )
            out_buf2 = io.StringIO()
            err_buf2 = io.StringIO()
            with redirect_stdout(out_buf2), redirect_stderr(err_buf2):
                rc_on = run_check(
                    cfg_on,
                    tracker,
                    reviewer,
                    NotifierChain(cfg_on),
                    probe_validation_fn=lambda: (_ for _ in ()).throw(ConnectionError("tunnel closed")),
                    scheduler_status_fn=lambda: "not installed",
                )
            self.assertEqual(rc_on, 1)
            self.assertIn("FAIL [network]", err_buf2.getvalue())
            self.assertIn("->", err_buf2.getvalue())

    def test_legacy_state_formats_load_as_seen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "legacy_list.json"
            p1.write_text(json.dumps(["OLD-1", "OLD-2"]), encoding="utf-8")
            s1 = BotState.load(p1)
            self.assertTrue(s1.is_reviewed("OLD-1"))
            self.assertFalse(s1.needs_notification("OLD-1"))

            p2 = Path(tmp) / "legacy_seen.json"
            p2.write_text(json.dumps({"seen": ["OLD-3"]}), encoding="utf-8")
            s2 = BotState.load(p2)
            self.assertTrue(s2.is_reviewed("OLD-3"))
            self.assertFalse(s2.needs_notification("OLD-3"))


if __name__ == "__main__":
    unittest.main()
