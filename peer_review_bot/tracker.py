"""Issue tracker interface and configurable REST adapter."""

from __future__ import annotations

import base64
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol

from peer_review_bot.config import BotConfig
from peer_review_bot.http_utils import build_ssl_context, http_json_request


@dataclass(frozen=True)
class IssueItem:
    """Normalized representation of a reviewable issue."""

    key: str
    summary: str
    status: str
    description: str = ""
    url: str = ""
    fields: Dict[str, Any] = field(default_factory=dict)


class Tracker(Protocol):
    """Minimal contract any issue tracker adapter must satisfy."""

    def fetch_review_items(self) -> List[IssueItem]:
        """Return items currently assigned and awaiting peer review."""

    def fetch_issue_status(self, key: str) -> Optional[str]:
        """Return the current workflow status for a single issue key."""

    def check_connection(self) -> str:
        """Verify credentials and query syntax without side effects."""


class RestIssueTracker:
    """Generic Jira-compatible REST issue tracker adapter driven by config."""

    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self.ssl_context = build_ssl_context(config.tls_relaxed_x509)

    def _auth_headers(self) -> Dict[str, str]:
        mode = self.config.tracker_auth_mode
        if mode == "none" or not self.config.tracker_token:
            return {}
        if mode == "basic":
            raw = f"{self.config.tracker_email}:{self.config.tracker_token}".encode("utf-8")
            encoded = base64.b64encode(raw).decode("ascii")
            return {"Authorization": f"Basic {encoded}"}
        return {"Authorization": f"Bearer {self.config.tracker_token}"}

    def _parse_issue(self, raw: Dict[str, Any]) -> IssueItem:
        key = str(raw.get("key") or raw.get("id") or "").strip()
        fields = raw.get("fields") if isinstance(raw.get("fields"), dict) else raw
        summary = str(fields.get("summary") or fields.get("title") or "").strip()
        status_obj = fields.get("status")
        if isinstance(status_obj, dict):
            status = str(status_obj.get("name") or "").strip()
        else:
            status = str(status_obj or "").strip()
        description = fields.get("description")
        if isinstance(description, dict):
            description_text = str(description)
        else:
            description_text = str(description or "")
        url = str(raw.get("url") or f"{self.config.tracker_base_url}/browse/{key}")
        return IssueItem(
            key=key,
            summary=summary,
            status=status,
            description=description_text,
            url=url,
            fields=dict(fields) if isinstance(fields, dict) else {},
        )

    def fetch_review_items(self) -> List[IssueItem]:
        params = urllib.parse.urlencode(
            {
                "jql": self.config.tracker_query,
                "fields": "summary,status,description",
                "maxResults": "50",
            }
        )
        url = f"{self.config.tracker_base_url}/rest/api/2/search?{params}"
        _, data = http_json_request(
            url,
            method="GET",
            headers=self._auth_headers(),
            timeout=self.config.tracker_timeout_seconds,
            ssl_context=self.ssl_context,
        )
        issues = data.get("issues", []) if isinstance(data, dict) else []
        review_lower = {s.strip().lower() for s in self.config.review_statuses if s.strip()}
        results: List[IssueItem] = []
        for raw in issues:
            if not isinstance(raw, dict):
                continue
            item = self._parse_issue(raw)
            if not item.key:
                continue
            if review_lower and item.status and item.status.lower() not in review_lower:
                continue
            results.append(item)
        return results

    def fetch_issue_status(self, key: str) -> Optional[str]:
        encoded_key = urllib.parse.quote(key, safe="")
        url = f"{self.config.tracker_base_url}/rest/api/2/issue/{encoded_key}?fields=status"
        _, data = http_json_request(
            url,
            method="GET",
            headers=self._auth_headers(),
            timeout=self.config.tracker_timeout_seconds,
            ssl_context=self.ssl_context,
        )
        if not isinstance(data, dict):
            return None
        fields = data.get("fields") if isinstance(data.get("fields"), dict) else data
        status_obj = fields.get("status")
        if isinstance(status_obj, dict):
            return str(status_obj.get("name") or "").strip() or None
        return str(status_obj or "").strip() or None

    def check_connection(self) -> str:
        items = self.fetch_review_items()
        return f"OK ({len(items)} item(s) matched review query)"
