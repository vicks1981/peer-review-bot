"""Unit tests for the decoupled Slack relay."""

from __future__ import annotations

import fcntl
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import List

from relay.relay import RelayConfig, is_within_work_hours, run_relay


def _jsonl(text: str) -> str:
    return json.dumps({"queued": "2026-01-01T09:00:00+00:00", "text": text}) + "\n"


class RelayTests(unittest.TestCase):
    def _config(self, root: Path, **overrides) -> RelayConfig:
        base = dict(
            outbox_file=root / "outbox.jsonl",
            lock_file=root / "relay.lock",
            mode="webhook",
            webhook_url="https://hooks.slack.example.com/services/T0/B0/X",
        )
        base.update(overrides)
        return RelayConfig(**base)

    def test_preserves_order_staggers_and_keeps_mid_run_bot_appends(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(root, stagger_seconds=1.5)
            cfg.outbox_file.write_text(_jsonl("first") + _jsonl("second"), encoding="utf-8")

            delivered: List[str] = []
            sleeps: List[float] = []

            def fake_deliver(_cfg: RelayConfig, text: str) -> None:
                delivered.append(text)
                if text == "first":
                    # Simulate the bot appending a new line while relay is mid-run
                    with cfg.outbox_file.open("a", encoding="utf-8") as fh:
                        fh.write(_jsonl("appended-mid-run"))

            res = run_relay(cfg, deliver_fn=fake_deliver, sleep_fn=sleeps.append)
            self.assertEqual(res.exit_code, 0)
            self.assertEqual(res.sent, 2)
            self.assertEqual(delivered, ["first", "second"])
            self.assertEqual(sleeps, [1.5])

            sent_lines = [
                json.loads(l)["text"]
                for l in cfg.sent_file.read_text(encoding="utf-8").splitlines()
                if l.strip()
            ]
            self.assertEqual(sent_lines, ["first", "second"])

            # Mid-run append MUST still be sitting in the outbox for the next tick
            remaining = [
                json.loads(l)["text"]
                for l in cfg.outbox_file.read_text(encoding="utf-8").splitlines()
                if l.strip()
            ]
            self.assertEqual(remaining, ["appended-mid-run"])

    def test_malformed_json_is_skipped_while_valid_lines_deliver(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(Path(tmp))
            cfg.outbox_file.write_text(
                "not valid json\n" + _jsonl("valid message"),
                encoding="utf-8",
            )
            delivered: List[str] = []
            res = run_relay(cfg, deliver_fn=lambda _c, t: delivered.append(t))
            self.assertEqual(res.exit_code, 0)
            self.assertEqual(res.malformed, 1)
            self.assertEqual(res.sent, 1)
            self.assertEqual(delivered, ["valid message"])
            self.assertEqual(cfg.outbox_file.read_text(encoding="utf-8").strip(), "")

    def test_slack_failure_leaves_failed_and_later_lines_in_place_and_exits_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(Path(tmp))
            cfg.outbox_file.write_text(
                _jsonl("msg-1") + _jsonl("msg-2") + _jsonl("msg-3"),
                encoding="utf-8",
            )

            def flaky_deliver(_cfg: RelayConfig, text: str) -> None:
                if text == "msg-2":
                    raise RuntimeError("HTTP 503 Slack unavailable")

            res = run_relay(cfg, deliver_fn=flaky_deliver)
            self.assertEqual(res.exit_code, 1)
            self.assertEqual(res.sent, 1)
            self.assertEqual(res.failed, 1)

            sent = [json.loads(l)["text"] for l in cfg.sent_file.read_text(encoding="utf-8").splitlines()]
            remaining = [
                json.loads(l)["text"] for l in cfg.outbox_file.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(sent, ["msg-1"])
            self.assertEqual(remaining, ["msg-2", "msg-3"])

    def test_missing_or_empty_outbox_exits_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(Path(tmp))
            res_missing = run_relay(cfg)
            self.assertEqual(res_missing.exit_code, 0)
            self.assertEqual(res_missing.skipped_reason, "outbox_missing_or_retired")

            cfg.outbox_file.write_text("", encoding="utf-8")
            res_empty = run_relay(cfg)
            self.assertEqual(res_empty.exit_code, 0)
            self.assertEqual(res_empty.skipped_reason, "outbox_empty")

    def test_working_hours_window_and_lock_contention(self) -> None:
        self.assertTrue(is_within_work_hours("08:00-18:45", datetime(2026, 1, 1, 9, 10)))
        self.assertFalse(is_within_work_hours("08:00-18:45", datetime(2026, 1, 1, 21, 0)))

        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(Path(tmp), work_hours="08:00-18:45")
            cfg.outbox_file.write_text(_jsonl("hello"), encoding="utf-8")
            res_after_hours = run_relay(cfg, now=datetime(2026, 1, 1, 22, 0))
            self.assertEqual(res_after_hours.skipped_reason, "outside_work_hours")

            # Hold lock externally and ensure relay skips cleanly
            with cfg.lock_file.open("a+", encoding="utf-8") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    res_locked = run_relay(cfg, force=True)
                    self.assertEqual(res_locked.skipped_reason, "locked")
                    self.assertEqual(res_locked.exit_code, 0)
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


if __name__ == "__main__":
    unittest.main()
