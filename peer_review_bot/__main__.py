"""CLI entry point and single-pass orchestrator for Peer Review Bot."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import logging
import logging.handlers
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence

from peer_review_bot import __version__
from peer_review_bot.archive import archive_finished_items, next_collision_safe_path
from peer_review_bot.config import BotConfig, ConfigError, default_config_path, load_bot_config
from peer_review_bot.notify import NotifierChain, format_review_message
from peer_review_bot.reviewer import DemoReviewer, HttpReviewer, Reviewer
from peer_review_bot.state import BotState
from peer_review_bot.tracker import IssueItem, RestIssueTracker, Tracker


@dataclass(frozen=True)
class PassSummary:
    """Structured summary of a single bot pass (great for logging & tests)."""

    polled: int = 0
    archived: int = 0
    reviewed: int = 0
    notified: int = 0
    retried_notifications: int = 0
    baselined: int = 0
    pruned: int = 0
    errors: int = 0
    dry_run: bool = False


def configure_logging(config: BotConfig, dry_run: bool = False) -> logging.Logger:
    """Set up a bounded rotating file logger (skipped on --dry-run to keep zero disk writes)."""
    logger = logging.getLogger("peer_review_bot")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    if not dry_run:
        config.log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            config.log_file,
            maxBytes=config.log_max_bytes,
            backupCount=config.log_backup_count,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    return logger


@contextlib.contextmanager
def single_instance_lock(lock_path: Path) -> Iterator[bool]:
    """Acquire a non-blocking exclusive advisory lock; yields False if already locked."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def _save_review_files(
    output_dir: Path,
    key: str,
    artifact_extension: str,
    artifact_text: str,
    raw_response: Dict[str, object],
) -> tuple[Path, Path]:
    """Write artifact and raw response without ever overwriting saved work."""
    output_dir.mkdir(parents=True, exist_ok=True)
    artifact_path = next_collision_safe_path(output_dir, f"{key}{artifact_extension}")
    raw_path = next_collision_safe_path(output_dir, f"{key}.raw.json")
    artifact_path.write_text(artifact_text, encoding="utf-8")
    raw_path.write_text(json.dumps(raw_response, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return artifact_path, raw_path


def run_pass(
    config: BotConfig,
    tracker: Tracker,
    reviewer: Reviewer,
    notifier: NotifierChain,
    dry_run: bool = False,
    baseline: bool = False,
    logger: Optional[logging.Logger] = None,
) -> PassSummary:
    """Execute one complete bot pass following the documented order of operations."""
    log = logger or logging.getLogger("peer_review_bot")

    # 1. Poll tracker for items currently awaiting review
    review_items = tracker.fetch_review_items()
    active_keys = [item.key for item in review_items]
    log.info("Polled %d item(s) in review.", len(review_items))

    # 2. File finished items (never overwrite; never move items still in review)
    archive_actions = archive_finished_items(
        output_dir=config.output_dir,
        artifact_extension=config.artifact_extension,
        active_review_keys=active_keys,
        done_statuses=config.done_statuses,
        resolve_status=tracker.fetch_issue_status,
        dry_run=dry_run,
    )
    archived_count = len(archive_actions)
    for act in archive_actions:
        verb = "Would archive" if dry_run else "Archived"
        log.info("%s %s -> %s", verb, act.source.name, act.destination)

    state = BotState.load(config.state_file)
    reviewed_count = 0
    notified_count = 0
    retried_notifications = 0
    baselined_count = 0
    error_count = 0

    # Baseline mode: mark all currently in-review items as seen without reviewing or notifying
    if baseline:
        for item in review_items:
            if not state.is_reviewed(item.key):
                baselined_count += 1
                if dry_run:
                    log.info("[dry-run] Would baseline %s (%s)", item.key, item.summary)
                else:
                    state.mark_baseline(item.key, summary=item.summary)
                    log.info("Baselined %s (%s)", item.key, item.summary)
        pruned = state.prune_to_active(active_keys)
        if not dry_run:
            state.save(config.state_file)
        return PassSummary(
            polled=len(review_items),
            archived=archived_count,
            baselined=baselined_count,
            pruned=len(pruned),
            dry_run=dry_run,
        )

    # 3. Review new items & retry failed notifications without repeating reviews
    for item in review_items:
        if not state.is_reviewed(item.key):
            if dry_run:
                reviewed_count += 1
                log.info("[dry-run] Would review and notify %s (%s)", item.key, item.summary)
                continue

            try:
                result = reviewer.review(item)
                artifact_path, raw_path = _save_review_files(
                    output_dir=config.output_dir,
                    key=item.key,
                    artifact_extension=config.artifact_extension,
                    artifact_text=result.artifact_text,
                    raw_response=result.raw_response,
                )
                message = format_review_message(item, artifact_path)
                # Persist reviewed=True BEFORE notifying so a notification failure never repeats the review
                state.mark_reviewed(
                    key=item.key,
                    artifact_path=str(artifact_path),
                    raw_path=str(raw_path),
                    summary=item.summary,
                    notification_text=message,
                )
                state.save(config.state_file)
                reviewed_count += 1
                log.info("Reviewed %s -> %s", item.key, artifact_path.name)
            except Exception as exc:
                error_count += 1
                log.error("Review failed for %s (will retry next pass): %s", item.key, exc)
                continue

            outcome = notifier.notify(f"Peer Review Ready: {item.key}", message)
            if outcome.delivered:
                state.mark_notified(item.key)
                state.save(config.state_file)
                notified_count += 1
                log.info("Notified %s via %s", item.key, ", ".join(outcome.channels))
            else:
                error_count += 1
                log.warning(
                    "Notification failed for %s (artifact preserved; will retry delivery): %s",
                    item.key,
                    "; ".join(outcome.errors) or "no channels succeeded",
                )
        elif state.needs_notification(item.key):
            if dry_run:
                retried_notifications += 1
                log.info("[dry-run] Would retry notification for %s", item.key)
                continue
            record = state.items[item.key]
            message = record.notification_text or format_review_message(
                item, Path(record.artifact_path or f"{item.key}{config.artifact_extension}")
            )
            outcome = notifier.notify(f"Peer Review Ready: {item.key}", message)
            if outcome.delivered:
                state.mark_notified(item.key)
                state.save(config.state_file)
                retried_notifications += 1
                notified_count += 1
                log.info("Retried notification succeeded for %s", item.key)
            else:
                error_count += 1
                log.warning("Notification retry failed for %s: %s", item.key, "; ".join(outcome.errors))

    # 4. Prune state to items still in review so a re-assignment triggers again
    pruned = state.prune_to_active(active_keys)
    if pruned:
        log.info("Pruned %d item(s) no longer in review: %s", len(pruned), ", ".join(pruned))
    if not dry_run:
        state.save(config.state_file)

    return PassSummary(
        polled=len(review_items),
        archived=archived_count,
        reviewed=reviewed_count,
        notified=notified_count,
        retried_notifications=retried_notifications,
        pruned=len(pruned),
        errors=error_count,
        dry_run=dry_run,
    )


def run_check(
    config: BotConfig,
    tracker: Tracker,
    reviewer: Reviewer,
    notifier: NotifierChain,
) -> int:
    """Verify each configured service in turn and report clear diagnostics."""
    failures = 0
    checks = [
        ("tracker", tracker.check_connection),
        ("reviewer", reviewer.check_connection),
        ("notifier", notifier.check_configuration),
    ]
    for name, fn in checks:
        try:
            detail = fn()
            print(f"[check] {name:10s}: {detail}")
        except Exception as exc:
            failures += 1
            print(f"[check] {name:10s}: FAIL ({exc})", file=sys.stderr)
    return 1 if failures else 0


def run_self_contained_demo() -> int:
    """Execute a zero-credential end-to-end demo using an in-memory tracker, DemoReviewer, and outbox."""
    from relay.relay import RelayConfig, run_relay

    class _DemoTracker:
        def __init__(self) -> None:
            self.items = [
                IssueItem(
                    key="DEMO-101",
                    summary="Add batched rollback SQL for fee-tier update",
                    status="In Review",
                    description="Review SQL migration for 2,400 account records with rollback script.",
                    url="https://tracker.example.com/browse/DEMO-101",
                ),
                IssueItem(
                    key="DEMO-102",
                    summary="Validate partner SFTP key rotation config",
                    status="In Review",
                    description="Confirm YAML partner entry matches schema rules.",
                    url="https://tracker.example.com/browse/DEMO-102",
                ),
            ]
            self.statuses = {"DEMO-101": "In Review", "DEMO-102": "In Review"}

        def fetch_review_items(self) -> List[IssueItem]:
            return [i for i in self.items if self.statuses.get(i.key) == "In Review"]

        def fetch_issue_status(self, key: str) -> Optional[str]:
            return self.statuses.get(key)

        def check_connection(self) -> str:
            return f"OK ({len(self.fetch_review_items())} demo items)"

    with tempfile.TemporaryDirectory(prefix="peer-review-bot-demo-") as tmp:
        root = Path(tmp)
        cfg = BotConfig(
            tracker_base_url="https://tracker.example.com",
            reviewer_mode="demo",
            output_dir=root / "output",
            state_file=root / "state.json",
            lock_file=root / "bot.lock",
            log_file=root / "bot.log",
            outbox_enabled=True,
            outbox_file=root / "outbox.jsonl",
            stdout_notify=True,
        )
        tracker = _DemoTracker()
        reviewer = DemoReviewer(fence_lang="sql")
        notifier = NotifierChain(cfg)

        print("=== Peer Review Bot Zero-Credential Demo ===")
        run_check(cfg, tracker, reviewer, notifier)

        print("\n--- Pass 1: Review new items & queue outbox ---")
        s1 = run_pass(cfg, tracker, reviewer, notifier)
        print(f"Pass 1 summary: {s1}")

        print("\n--- Relay pass (dry-run delivery preview) ---")
        relay_cfg = RelayConfig(
            outbox_file=cfg.outbox_file,
            lock_file=root / "relay.lock",
            mode="webhook",
            webhook_url="https://hooks.slack.example.com/services/T00/B00/DEMO",
        )
        relay_res = run_relay(relay_cfg, dry_run=True, force=True)
        print(f"Relay preview: {relay_res}")

        print("\n--- Pass 2: Mark DEMO-101 Done & archive collision-safely ---")
        tracker.statuses["DEMO-101"] = "Done"
        s2 = run_pass(cfg, tracker, reviewer, notifier)
        print(f"Pass 2 summary: {s2}")
        processed = sorted(p.name for p in (cfg.output_dir / "Processed").iterdir())
        remaining = sorted(p.name for p in cfg.output_dir.iterdir() if p.is_file())
        print(f"Archived to Processed/: {processed}")
        print(f"Still active in output/: {remaining}")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="peer-review-bot",
        description="Safeguarded, stdlib-only peer review automation CLI.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to KEY=VALUE config file (optional if configured via env vars).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Global side-effect-free mode: no reviewer writes, file moves, state updates, or notifications.",
    )
    parser.add_argument(
        "--baseline",
        action="store_true",
        help="Mark all currently in-review items as seen without reviewing or notifying (recommended for first run).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify tracker, reviewer, and notifier configuration/connectivity without mutating state.",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Run a self-contained offline end-to-end demo with zero API keys.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.demo:
        return run_self_contained_demo()

    config_path = args.config
    if config_path is None:
        candidate = default_config_path({})
        if candidate.is_file():
            config_path = candidate

    try:
        config = load_bot_config(config_file=config_path)
        config.validate_for_run()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    tracker: Tracker = RestIssueTracker(config)
    reviewer: Reviewer = (
        DemoReviewer(config.artifact_fence_lang)
        if config.reviewer_mode == "demo"
        else HttpReviewer(config)
    )
    notifier = NotifierChain(config)

    if args.check:
        return run_check(config, tracker, reviewer, notifier)

    logger = configure_logging(config, dry_run=args.dry_run)

    if args.dry_run:
        summary = run_pass(
            config,
            tracker,
            reviewer,
            notifier,
            dry_run=True,
            baseline=args.baseline,
            logger=logger,
        )
        return 1 if summary.errors else 0

    with single_instance_lock(config.lock_file) as acquired:
        if not acquired:
            logger.info("Another peer-review-bot instance holds %s; exiting cleanly.", config.lock_file)
            return 0
        summary = run_pass(
            config,
            tracker,
            reviewer,
            notifier,
            dry_run=False,
            baseline=args.baseline,
            logger=logger,
        )
        return 1 if summary.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
