"""Reviewer interface, fenced-block extractor, generic HTTP client, and demo reviewer."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Protocol

from peer_review_bot.config import BotConfig
from peer_review_bot.http_utils import build_ssl_context, http_json_request
from peer_review_bot.tracker import IssueItem

DEFAULT_PROMPT_TEMPLATE = (
    "You are preparing a structured first-pass peer review for issue {key}.\n"
    "Summary: {summary}\n"
    "Description:\n{description}\n\n"
    "Produce a concise review artifact inside a fenced ```{fence_lang}``` code block "
    "checking safety, rollback readiness, and edge cases."
)

_FENCE_RE = re.compile(r"```([a-zA-Z0-9_+-]*)[ \t]*\r?\n(.*?)```", re.DOTALL)


@dataclass(frozen=True)
class ReviewResult:
    """Output produced by any Reviewer implementation."""

    artifact_text: str
    raw_response: Dict[str, Any]
    extracted_blocks: int = 0


def extract_fenced_blocks(text: str, language: str = "") -> List[str]:
    """Extract fenced code blocks matching ``language`` (case-insensitive).

    If ``language`` is provided and exact matches exist, return only those blocks.
    Otherwise fall back to all fenced blocks found in ``text``.
    """
    matches = _FENCE_RE.findall(text or "")
    if not matches:
        return []
    wanted = language.strip().lower()
    if wanted:
        lang_matches = [body.strip() for lang, body in matches if lang.strip().lower() == wanted]
        if lang_matches:
            return lang_matches
    return [body.strip() for _, body in matches if body.strip()]


def build_artifact_text(raw_text: str, fence_lang: str = "") -> ReviewResult:
    """Build a ReviewResult extracting matching fenced blocks or full text fallback."""
    blocks = extract_fenced_blocks(raw_text, fence_lang)
    if blocks:
        joined = "\n\n".join(blocks).rstrip() + "\n"
        return ReviewResult(
            artifact_text=joined,
            raw_response={"content": raw_text},
            extracted_blocks=len(blocks),
        )
    fallback = (raw_text or "").strip() + "\n"
    return ReviewResult(
        artifact_text=fallback,
        raw_response={"content": raw_text},
        extracted_blocks=0,
    )


def render_prompt(config: BotConfig, item: IssueItem) -> str:
    """Load the configured prompt template and substitute issue fields safely."""
    template = config.prompt_template
    if not template and config.prompt_file is not None and config.prompt_file.is_file():
        template = config.prompt_file.read_text(encoding="utf-8")
    if not template:
        template = DEFAULT_PROMPT_TEMPLATE
    return (
        template.replace("{key}", item.key)
        .replace("{summary}", item.summary)
        .replace("{status}", item.status)
        .replace("{description}", item.description)
        .replace("{url}", item.url)
        .replace("{fence_lang}", config.artifact_fence_lang or "text")
    )


class Reviewer(Protocol):
    """Minimal contract any reviewer backend must implement."""

    def review(self, item: IssueItem) -> ReviewResult:
        """Produce a review artifact and raw response payload for ``item``."""

    def check_connection(self) -> str:
        """Verify reviewer endpoint configuration and reachability."""


def _extract_response_text(payload: Any) -> str:
    """Extract text from common OpenAI-compatible or generic JSON reviewer responses."""
    if isinstance(payload, str):
        return payload
    if not isinstance(payload, dict):
        return str(payload)

    # OpenAI chat-completions style
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            message = first.get("message")
            if isinstance(message, dict) and isinstance(message.get("content"), str):
                return message["content"]
            if isinstance(first.get("text"), str):
                return first["text"]

    # Generic JSON keys
    for key in ("artifact", "content", "output", "review", "text", "response"):
        val = payload.get(key)
        if isinstance(val, str):
            return val
    return str(payload)


class HttpReviewer:
    """Generic HTTP/LLM reviewer posting JSON prompts to a configurable endpoint."""

    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self.ssl_context = build_ssl_context(config.tls_relaxed_x509)

    def _headers(self) -> Dict[str, str]:
        headers: Dict[str, str] = {"Content-Type": "application/json"}
        if self.config.reviewer_token:
            headers["Authorization"] = f"Bearer {self.config.reviewer_token}"
        return headers

    def review(self, item: IssueItem) -> ReviewResult:
        prompt = render_prompt(self.config, item)
        body = {
            "model": self.config.reviewer_model,
            "issue": {
                "key": item.key,
                "summary": item.summary,
                "status": item.status,
                "url": item.url,
            },
            "messages": [{"role": "user", "content": prompt}],
        }
        _, response_data = http_json_request(
            self.config.reviewer_url,
            method="POST",
            headers=self._headers(),
            payload=body,
            timeout=self.config.reviewer_timeout_seconds,
            ssl_context=self.ssl_context,
        )
        text = _extract_response_text(response_data)
        extracted = build_artifact_text(text, self.config.artifact_fence_lang)
        raw_payload = (
            response_data if isinstance(response_data, dict) else {"raw": response_data}
        )
        return ReviewResult(
            artifact_text=extracted.artifact_text,
            raw_response=raw_payload,
            extracted_blocks=extracted.extracted_blocks,
        )

    def check_connection(self) -> str:
        health_url = self.config.reviewer_url.rstrip("/")
        status, _ = http_json_request(
            health_url,
            method="GET",
            headers=self._headers(),
            timeout=min(self.config.reviewer_timeout_seconds, 15),
            ssl_context=self.ssl_context,
        )
        return f"OK (HTTP {status} from {health_url})"


class DemoReviewer:
    """Offline zero-credential reviewer producing a worked SQL review example."""

    def __init__(self, fence_lang: str = "sql") -> None:
        self.fence_lang = fence_lang or "sql"

    def review(self, item: IssueItem) -> ReviewResult:
        raw_text = (
            f"First-pass automated review for {item.key}: {item.summary}\n\n"
            f"```{self.fence_lang}\n"
            f"-- Pre-flight review checklist for {item.key}\n"
            f"-- Summary: {item.summary}\n"
            f"-- 1. Verify row counts before mutation (dry-run SELECT).\n"
            f"-- 2. Confirm rollback SQL is staged and batched for large IN lists.\n"
            f"SELECT COUNT(*) AS affected_rows\n"
            f"FROM target_config_table\n"
            f"WHERE change_ticket = '{item.key}';\n"
            f"```\n"
        )
        result = build_artifact_text(raw_text, self.fence_lang)
        return ReviewResult(
            artifact_text=result.artifact_text,
            raw_response={"mode": "demo", "issue_key": item.key, "content": raw_text},
            extracted_blocks=result.extracted_blocks,
        )

    def check_connection(self) -> str:
        return "OK (built-in DemoReviewer, no network required)"
