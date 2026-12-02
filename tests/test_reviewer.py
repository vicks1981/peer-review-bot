"""Unit tests for fenced-block artifact extraction and prompt rendering."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from peer_review_bot.config import BotConfig
from peer_review_bot.reviewer import (
    DemoReviewer,
    build_artifact_text,
    extract_fenced_blocks,
    render_prompt,
)
from peer_review_bot.tracker import IssueItem


class ReviewerTests(unittest.TestCase):
    def test_extracts_matching_language_fenced_blocks(self) -> None:
        raw = (
            "Summary notes:\n"
            "```bash\necho ignore\n```\n"
            "```SQL\nSELECT 1;\n```\n"
            "```sql\nSELECT 2;\n```\n"
        )
        blocks = extract_fenced_blocks(raw, language="sql")
        self.assertEqual(blocks, ["SELECT 1;", "SELECT 2;"])

    def test_falls_back_to_any_fence_or_full_text(self) -> None:
        generic = "Here is a YAML check:\n```yaml\nkey: value\n```\n"
        self.assertEqual(extract_fenced_blocks(generic, language="sql"), ["key: value"])

        plain = build_artifact_text("Plain review text without fences.", fence_lang="sql")
        self.assertEqual(plain.extracted_blocks, 0)
        self.assertEqual(plain.artifact_text, "Plain review text without fences.\n")

    def test_render_prompt_reads_template_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prompt_file = Path(tmp) / "prompt.txt"
            prompt_file.write_text("Review {key} ({status}): {summary}", encoding="utf-8")
            cfg = BotConfig(prompt_file=prompt_file, artifact_fence_lang="sql")
            item = IssueItem(key="PRJ-42", summary="Check migration", status="In Review")
            rendered = render_prompt(cfg, item)
            self.assertEqual(rendered, "Review PRJ-42 (In Review): Check migration")

    def test_demo_reviewer_produces_sql_artifact(self) -> None:
        item = IssueItem(key="DEMO-1", summary="Test check", status="In Review")
        res = DemoReviewer("sql").review(item)
        self.assertEqual(res.extracted_blocks, 1)
        self.assertIn("DEMO-1", res.artifact_text)
        self.assertIn("SELECT COUNT(*)", res.artifact_text)


if __name__ == "__main__":
    unittest.main()
