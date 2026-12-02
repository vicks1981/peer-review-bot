"""Unit tests for pure-Python KEY=VALUE configuration loading and validation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from peer_review_bot.config import ConfigError, load_bot_config, load_env_file, parse_env_line


class ConfigLoaderTests(unittest.TestCase):
    def test_parses_awkward_values_with_spaces_parentheses_quotes_and_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.env"
            cfg_file.write_text(
                "\n".join(
                    [
                        "# Comment line",
                        "TRACKER_BASE_URL=https://tracker.example.com/",
                        'TRACKER_QUERY=assignee = currentUser() AND status IN ("In Review", "Peer Review")',
                        "QUOTED_SPACES='value with (parens) and # hash inside'",
                        'DOUBLE_QUOTED="line1\\nline2"',
                        "EMPTY_VAL=",
                        "export INLINE_COMMENT=hello world # trailing comment",
                        "REVIEW_STATUSES=In Review, Peer Review (SQL)",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            parsed = load_env_file(cfg_file)
            self.assertEqual(parsed["TRACKER_BASE_URL"], "https://tracker.example.com/")
            self.assertEqual(
                parsed["TRACKER_QUERY"],
                'assignee = currentUser() AND status IN ("In Review", "Peer Review")',
            )
            self.assertEqual(parsed["QUOTED_SPACES"], "value with (parens) and # hash inside")
            self.assertEqual(parsed["DOUBLE_QUOTED"], "line1\nline2")
            self.assertEqual(parsed["EMPTY_VAL"], "")
            self.assertEqual(parsed["INLINE_COMMENT"], "hello world")
            self.assertEqual(parsed["REVIEW_STATUSES"], "In Review, Peer Review (SQL)")

    def test_malformed_lines_raise_explicit_config_error(self) -> None:
        with self.assertRaises(ConfigError):
            parse_env_line("NOT_A_KEY_VALUE_LINE", 1)
        with self.assertRaises(ConfigError):
            parse_env_line('UNTERMINATED="missing quote', 2)
        with self.assertRaises(ConfigError):
            parse_env_line("1BADKEY=foo", 3)

    def test_env_overrides_config_file_and_defaults_stay_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.env"
            cfg_file.write_text(
                "\n".join(
                    [
                        "TRACKER_BASE_URL=https://tracker.example.com",
                        "REVIEWER_URL=https://llm.example.com/v1/chat/completions",
                        "ARTIFACT_EXTENSION=sql",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            cfg = load_bot_config(
                config_file=cfg_file,
                environ={"BOT_DATA_DIR": tmp, "REVIEWER_MODEL": "override-model"},
            )
            self.assertEqual(cfg.reviewer_model, "override-model")
            self.assertEqual(cfg.artifact_extension, ".sql")
            self.assertFalse(cfg.tls_relaxed_x509)
            self.assertFalse(cfg.outbox_enabled)
            cfg.validate_for_run()

    def test_validation_rejects_missing_required_fields(self) -> None:
        cfg = load_bot_config(environ={})
        with self.assertRaises(ConfigError):
            cfg.validate_for_run()


if __name__ == "__main__":
    unittest.main()
