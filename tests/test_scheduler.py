"""Tests for login-session scheduler installer using fake launchctl/crontab and throwaway HOME."""

from __future__ import annotations

import io
import os
import plistlib
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from scheduler.make_agent import (
    DEFAULT_LABEL,
    build_launchd_plist,
    default_plist_path,
    inspect_scheduler_status,
    install_agent,
    uninstall_agent,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class SchedulerInstallerTests(unittest.TestCase):
    def _make_fake_tools(self, bin_dir: Path, calls_log: Path, cron_output: str = "") -> None:
        bin_dir.mkdir(parents=True, exist_ok=True)
        fake_launchctl = bin_dir / "launchctl"
        fake_launchctl.write_text(
            f"#!/bin/sh\necho \"launchctl $*\" >> \"{calls_log}\"\nexit 0\n",
            encoding="utf-8",
        )
        fake_launchctl.chmod(0o755)

        fake_crontab = bin_dir / "crontab"
        fake_crontab.write_text(
            f"#!/bin/sh\nprintf '%s\\n' '{cron_output}'\nexit 0\n",
            encoding="utf-8",
        )
        fake_crontab.chmod(0o755)

    def test_plist_uses_aqua_session_and_calendar_intervals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.env"
            raw = build_launchd_plist(REPO_ROOT, cfg_path, interval_minutes=15)
            data = plistlib.loads(raw)
            self.assertEqual(data["LimitLoadToSessionType"], "Aqua")
            self.assertEqual(data["StartCalendarInterval"], [{"Minute": 0}, {"Minute": 15}, {"Minute": 30}, {"Minute": 45}])
            self.assertTrue(data["ProgramArguments"][1].endswith("scripts/run_bot.sh"))

    def test_install_reinstall_cron_warning_and_uninstall_with_fakes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            bin_dir = root / "bin"
            calls_log = root / "calls.log"
            cfg_path = fake_home / ".peer-review-bot" / "config.env"
            self._make_fake_tools(
                bin_dir,
                calls_log,
                cron_output="*/15 * * * * /old/peer-review-bot/scripts/run_bot.sh",
            )

            old_path = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{bin_dir}:{old_path}"
            try:
                # 1. Dry-run prints plist, warns about cron, writes nothing, calls no launchctl
                out_dry, err_dry = io.StringIO(), io.StringIO()
                with redirect_stdout(out_dry), redirect_stderr(err_dry):
                    rc = install_agent(REPO_ROOT, cfg_path, home=fake_home, dry_run=True)
                self.assertEqual(rc, 0)
                self.assertIn("LimitLoadToSessionType", out_dry.getvalue())
                self.assertIn("older crontab entry", err_dry.getvalue())
                self.assertFalse(default_plist_path(fake_home).exists())
                self.assertFalse(calls_log.exists())

                # 2. Uninstall when nothing is installed succeeds cleanly
                out_un = io.StringIO()
                with redirect_stdout(out_un):
                    rc_un0 = uninstall_agent(home=fake_home)
                self.assertEqual(rc_un0, 0)
                self.assertIn("nothing to remove", out_un.getvalue())

                # 3. Real install writes plist, calls launchctl load -w, warns about cron
                err_inst = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(err_inst):
                    rc1 = install_agent(REPO_ROOT, cfg_path, home=fake_home)
                self.assertEqual(rc1, 0)
                plist_path = default_plist_path(fake_home, DEFAULT_LABEL)
                self.assertTrue(plist_path.is_file())
                self.assertIn("older crontab entry", err_inst.getvalue())
                calls_1 = calls_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(calls_1, [f"launchctl load -w {plist_path}"])

                # 4. Status confirms installed + matches checkout + legacy cron flagged
                st = inspect_scheduler_status(REPO_ROOT, home=fake_home)
                self.assertTrue(st.installed)
                self.assertTrue(st.matches_checkout)
                self.assertTrue(st.legacy_cron_active)

                # 5. Idempotent reinstall calls unload then load -w
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc2 = install_agent(REPO_ROOT, cfg_path, home=fake_home)
                self.assertEqual(rc2, 0)
                calls_2 = calls_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(
                    calls_2[-2:],
                    [f"launchctl unload {plist_path}", f"launchctl load -w {plist_path}"],
                )

                # 6. Uninstall calls unload and deletes plist
                with redirect_stdout(io.StringIO()):
                    rc_un = uninstall_agent(home=fake_home)
                self.assertEqual(rc_un, 0)
                self.assertFalse(plist_path.exists())
                calls_3 = calls_log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(calls_3[-1], f"launchctl unload {plist_path}")
            finally:
                os.environ["PATH"] = old_path


if __name__ == "__main__":
    unittest.main()
