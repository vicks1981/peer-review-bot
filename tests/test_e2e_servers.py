"""End-to-end integration tests using real localhost HTTP servers (zero external network)."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlparse

from peer_review_bot.__main__ import run_check, run_pass
from peer_review_bot.config import BotConfig
from peer_review_bot.notify import NotifierChain
from peer_review_bot.reviewer import HttpReviewer
from peer_review_bot.tracker import RestIssueTracker
from relay.relay import RelayConfig, run_relay


class _FakeServicesState:
    def __init__(self) -> None:
        self.issues: Dict[str, Dict[str, Any]] = {
            "PRJ-101": {
                "key": "PRJ-101",
                "fields": {
                    "summary": "Update nightly settlement SQL",
                    "status": {"name": "In Review"},
                    "description": "Batch update with rollback plan.",
                },
            },
            "PRJ-102": {
                "key": "PRJ-102",
                "fields": {
                    "summary": "Add partner SFTP account",
                    "status": {"name": "In Review"},
                    "description": "Terraform + YAML partner entry.",
                },
            },
        }
        self.reviewer_requests: List[Dict[str, Any]] = []
        self.slack_webhooks: List[Dict[str, Any]] = []
        self.slack_api_posts: List[Dict[str, Any]] = []


def _make_handler(state: _FakeServicesState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/rest/api/2/search":
                in_review = [
                    i
                    for i in state.issues.values()
                    if i["fields"]["status"]["name"] == "In Review"
                ]
                self._send_json(200, {"issues": in_review})
                return
            if parsed.path.startswith("/rest/api/2/issue/"):
                key = parsed.path.rsplit("/", 1)[-1]
                issue = state.issues.get(key)
                if not issue:
                    self._send_json(404, {"error": "not found"})
                    return
                self._send_json(200, issue)
                return
            if parsed.path == "/v1/chat/completions":
                self._send_json(200, {"status": "healthy"})
                return
            self._send_json(404, {"error": "unknown route"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            payload = json.loads(raw)
            parsed = urlparse(self.path)

            if parsed.path == "/v1/chat/completions":
                state.reviewer_requests.append(payload)
                issue_key = payload.get("issue", {}).get("key", "UNKNOWN")
                self._send_json(
                    200,
                    {
                        "id": f"rev-{issue_key}",
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": (
                                        f"Automated review for {issue_key}\n"
                                        f"```sql\n-- Verified {issue_key}\nSELECT 1;\n```\n"
                                    ),
                                }
                            }
                        ],
                    },
                )
                return

            if parsed.path == "/webhook":
                state.slack_webhooks.append(payload)
                self._send_json(200, {"ok": True})
                return

            if parsed.path == "/slack/api/chat.postMessage":
                state.slack_api_posts.append(payload)
                self._send_json(200, {"ok": True, "ts": "1700000000.000100"})
                return

            self._send_json(404, {"error": "unknown post route"})

    return Handler


class LocalhostEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = _FakeServicesState()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self.state))
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def test_full_lifecycle_check_review_outbox_relay_and_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bot_cfg = BotConfig(
                tracker_base_url=self.base_url,
                tracker_token="fake-tracker-token",
                reviewer_mode="http",
                reviewer_url=f"{self.base_url}/v1/chat/completions",
                reviewer_token="fake-reviewer-token",
                artifact_fence_lang="sql",
                artifact_extension=".sql",
                output_dir=root / "output",
                state_file=root / "state.json",
                lock_file=root / "bot.lock",
                log_file=root / "bot.log",
                outbox_enabled=True,
                outbox_file=root / "outbox.jsonl",
                stdout_notify=False,
                skip_dark_wake_check=True,
            )

            tracker = RestIssueTracker(bot_cfg)
            reviewer = HttpReviewer(bot_cfg)
            notifier = NotifierChain(bot_cfg)

            # 1. Preflight --check passes cleanly against localhost servers
            self.assertEqual(run_check(bot_cfg, tracker, reviewer, notifier), 0)

            # 2. Pass 1 reviews both tickets, saves SQL + raw JSON, queues outbox
            s1 = run_pass(bot_cfg, tracker, reviewer, notifier)
            self.assertEqual(s1.polled, 2)
            self.assertEqual(s1.reviewed, 2)
            self.assertEqual(s1.notified, 2)
            self.assertEqual(len(self.state.reviewer_requests), 2)
            self.assertEqual(
                (bot_cfg.output_dir / "PRJ-101.sql").read_text(encoding="utf-8"),
                "-- Verified PRJ-101\nSELECT 1;\n",
            )
            self.assertTrue((bot_cfg.output_dir / "PRJ-101.raw.json").is_file())

            # 3. Relay delivers both outbox lines via Slack webhook
            relay_cfg = RelayConfig(
                outbox_file=bot_cfg.outbox_file,
                lock_file=root / "relay.lock",
                mode="webhook",
                webhook_url=f"{self.base_url}/webhook",
            )
            r1 = run_relay(relay_cfg, force=True)
            self.assertEqual(r1.exit_code, 0)
            self.assertEqual(r1.sent, 2)
            self.assertEqual(len(self.state.slack_webhooks), 2)
            self.assertEqual(bot_cfg.outbox_file.read_text(encoding="utf-8").strip(), "")

            # 4. Move PRJ-101 to Done -> Pass 2 archives PRJ-101 to Processed/
            self.state.issues["PRJ-101"]["fields"]["status"]["name"] = "Done"
            s2 = run_pass(bot_cfg, tracker, reviewer, notifier)
            self.assertEqual(s2.archived, 2)  # .sql + .raw.json
            self.assertEqual(s2.reviewed, 0)
            self.assertEqual(s2.pruned, 1)
            self.assertTrue((bot_cfg.output_dir / "Processed" / "PRJ-101.sql").is_file())
            self.assertTrue((bot_cfg.output_dir / "Processed" / "PRJ-101.raw.json").is_file())
            self.assertTrue((bot_cfg.output_dir / "PRJ-102.sql").is_file())

    def test_direct_slack_bot_token_delivery_skips_outbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bot_cfg = BotConfig(
                tracker_base_url=self.base_url,
                reviewer_mode="http",
                reviewer_url=f"{self.base_url}/v1/chat/completions",
                output_dir=root / "output",
                state_file=root / "state.json",
                lock_file=root / "bot.lock",
                log_file=root / "bot.log",
                slack_bot_token="fake-slack-bot-token",
                slack_channel="U0000000000",
                slack_api_base_url=f"{self.base_url}/slack/api",
                outbox_enabled=True,
                outbox_file=root / "outbox.jsonl",
                stdout_notify=False,
                skip_dark_wake_check=True,
            )

            s = run_pass(
                bot_cfg,
                RestIssueTracker(bot_cfg),
                HttpReviewer(bot_cfg),
                NotifierChain(bot_cfg),
            )
            self.assertEqual(s.notified, 2)
            self.assertEqual(len(self.state.slack_api_posts), 2)
            self.assertFalse(bot_cfg.outbox_file.exists())


if __name__ == "__main__":
    unittest.main()
