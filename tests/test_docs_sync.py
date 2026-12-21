"""Verify documentation stays in sync with code flags and configuration keys."""

from __future__ import annotations

import unittest
from pathlib import Path

from peer_review_bot.__main__ import build_arg_parser
from peer_review_bot.config import BOT_CONFIG_KEYS

REPO_ROOT = Path(__file__).resolve().parent.parent


class DocsSyncTests(unittest.TestCase):
    def test_every_bot_config_key_is_documented_in_readme(self) -> None:
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        missing = [key for key in BOT_CONFIG_KEYS if key not in readme]
        self.assertEqual(missing, [], f"Config keys missing from README.md: {missing}")

    def test_every_cli_flag_is_documented_in_readme(self) -> None:
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        parser = build_arg_parser()
        flags = []
        for action in parser._actions:
            for opt in action.option_strings:
                if opt.startswith("--") and opt not in ("--help", "--version"):
                    flags.append(opt)
        missing = [flag for flag in flags if flag not in readme]
        self.assertEqual(missing, [], f"CLI flags missing from README.md: {missing}")


if __name__ == "__main__":
    unittest.main()
