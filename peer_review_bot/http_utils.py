"""Minimal stdlib HTTP/TLS helpers shared by the bot and Slack relay."""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.request
from typing import Any, Dict, Mapping, Optional, Tuple


class HttpRequestError(RuntimeError):
    """Raised when an HTTP request fails or returns a non-2xx status."""

    def __init__(self, message: str, status_code: Optional[int] = None, body: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


def build_ssl_context(relaxed_x509: bool = False) -> ssl.SSLContext:
    """Create an SSL context. Strict X.509 verification is enabled by default."""
    ctx = ssl.create_default_context()
    if relaxed_x509 and hasattr(ssl, "VERIFY_X509_STRICT"):
        ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return ctx


def http_json_request(
    url: str,
    method: str = "GET",
    headers: Optional[Mapping[str, str]] = None,
    payload: Optional[Dict[str, Any]] = None,
    timeout: int = 30,
    ssl_context: Optional[ssl.SSLContext] = None,
) -> Tuple[int, Any]:
    """Perform an HTTP request returning ``(status_code, decoded_json_or_text)``."""
    req_headers: Dict[str, str] = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)

    data: Optional[bytes] = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")

    request = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    ctx = ssl_context if ssl_context is not None else build_ssl_context(False)

    try:
        with urllib.request.urlopen(request, timeout=timeout, context=ctx) as response:
            status = getattr(response, "status", 200)
            raw = response.read().decode("utf-8", errors="replace")
            if not raw.strip():
                return status, {}
            try:
                return status, json.loads(raw)
            except json.JSONDecodeError:
                return status, raw
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        raise HttpRequestError(
            f"HTTP {exc.code} for {method} {url}: {body[:200]}",
            status_code=exc.code,
            body=body,
        ) from exc
    except urllib.error.URLError as exc:
        raise HttpRequestError(f"Network error for {method} {url}: {exc.reason}") from exc
