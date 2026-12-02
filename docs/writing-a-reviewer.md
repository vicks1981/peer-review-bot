# Writing a Custom Reviewer Backend

`peer_review_bot` decouples issue polling and artifact management from how a review is generated via the small `Reviewer` protocol in `peer_review_bot/reviewer.py`.

---

## The `Reviewer` Protocol

```python
from typing import Protocol
from peer_review_bot.reviewer import ReviewResult
from peer_review_bot.tracker import IssueItem


class Reviewer(Protocol):
    def review(self, item: IssueItem) -> ReviewResult:
        """Produce a review artifact and raw response payload for ``item``."""

    def check_connection(self) -> str:
        """Verify reviewer endpoint configuration and reachability."""
```

`ReviewResult` carries:
- `artifact_text: str` — final artifact saved to `<OUTPUT_DIR>/<KEY><ARTIFACT_EXTENSION>`
- `raw_response: dict` — raw backend response saved to `<OUTPUT_DIR>/<KEY>.raw.json`
- `extracted_blocks: int` — number of matching fenced code blocks extracted (optional metadata)

---

## Using the Built-In Generic HTTP Reviewer

For any OpenAI-compatible chat completions endpoint or internal JSON HTTP service, you do not need to write Python code—just configure:

```env
REVIEWER_MODE=http
REVIEWER_URL=https://llm.example.com/v1/chat/completions
REVIEWER_TOKEN=your-api-token
REVIEWER_MODEL=your-model-name
REVIEWER_PROMPT_FILE=./examples/sql_review_prompt.txt
ARTIFACT_FENCE_LANG=sql
ARTIFACT_EXTENSION=.sql
```

`HttpReviewer` automatically extracts text from `choices[0].message.content` (OpenAI format) or generic top-level JSON keys (`artifact`, `content`, `output`, `review`, `text`, `response`), then extracts fenced blocks matching `ARTIFACT_FENCE_LANG`.

---

## Minimal Custom Reviewer Example

```python
from peer_review_bot.reviewer import ReviewResult, build_artifact_text
from peer_review_bot.tracker import IssueItem


class StaticChecklistReviewer:
    """Example custom reviewer that requires no external API."""

    def review(self, item: IssueItem) -> ReviewResult:
        markdown = (
            f"```markdown\n"
            f"# Peer Review Checklist — {item.key}\n"
            f"- [ ] Confirm scope matches: {item.summary}\n"
            f"- [ ] Verify dry-run and rollback plan\n"
            f"```\n"
        )
        res = build_artifact_text(markdown, fence_lang="markdown")
        return ReviewResult(
            artifact_text=res.artifact_text,
            raw_response={"reviewer": "static-checklist", "key": item.key},
            extracted_blocks=res.extracted_blocks,
        )

    def check_connection(self) -> str:
        return "OK (local StaticChecklistReviewer)"
```
