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
import traceback
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Sequence

from peer_review_bot import __version__
from peer_review_bot.archive import (
    archive_finished_items,
    move_to_previous,
    next_collision_safe_path,
)
from peer_review_bot.config import BotConfig, ConfigError, default_config_path, load_bot_config
from peer_review_bot.failures import (
    classify_failure,
    format_failure_diagnostics,
    format_failure_notice,
    format_recovery_notice,
    remediation_hint,
    should_announce_failure,
)
from peer_review_bot.notify import NotifierChain, format_review_message
from peer_review_bot.reviewer import DemoReviewer, HttpReviewer, Reviewer
from peer_review_bot.setup_wizard import run_guided_setup
from peer_review_bot.state import BotState
from peer_review_bot.tracker import IssueItem, RestIssueTracker, Tracker
from peer_review_bot.validation.report import (
    summarize_validation_report,
    write_validation_results,
)
from peer_review_bot.validation.runner import (
    invoke_validation_subprocess,
    probe_database_readonly,
    run_validation_on_text,
)
from peer_review_bot.wake import WakeDecision, check_dark_wake

REPO_ROOT = Path(__file__).resolve().parent.parent


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass(frozen=True)
class PassSummary:
    """Structured summary of a single bot pass (great for logging & tests)."""

    polled: int = 0
    archived: int = 0
    reviewed: int = 0
    notified: int = 0
    retried_notifications: int = 0
    validated: int = 0
    retried_validations: int = 0
    baselined: int = 0
    pruned: int = 0
    errors: int = 0
    deferred: bool = False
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


def _record_and_maybe_announce_failure(
    *,
    state: BotState,
    config: BotConfig,
    notifier: NotifierChain,
    target: str,
    service: str,
    exc: BaseException,
    log: logging.Logger,
    now: Optional[datetime] = None,
) -> None:
    kind = classify_failure(exc)
    hint = remediation_hint(kind, service, exc)
    log.error("Failure [%s] on %s (%s): %s", kind, target, service, exc)
    log.info("%s", format_failure_diagnostics(config))
    if config.bot_debug:
        log.error("%s", traceback.format_exc())

    prev = state.failures.get(target)
    announce, _ = should_announce_failure(
        prev,
        kind,
        now=now,
        quiet_seconds=config.failure_quiet_minutes * 60,
    )
    now_iso = (now or datetime.now(timezone.utc)).replace(microsecond=0).isoformat()
    rec = state.record_failure(target, kind, str(exc), announced=announce, now_iso=now_iso)
    if announce:
        notice = format_failure_notice(target, kind, rec, hint=hint)
        notifier.notify(f"Peer Review Bot Error ({target})", notice)


def _clear_and_maybe_announce_recovery(
    *,
    state: BotState,
    notifier: NotifierChain,
    target: str,
    log: logging.Logger,
) -> None:
    prior = state.clear_failure(target)
    if prior is not None and prior.last_announced:
        msg = format_recovery_notice(target, prior)
        log.info("Recovered %s after %d %s failure(s).", target, prior.count, prior.kind)
        notifier.notify(f"Peer Review Bot Recovered ({target})", msg)


def _run_validation_for_artifact(
    config: BotConfig,
    key: str,
    artifact_path: Path,
    validate_fn: Optional[Callable[[Path], Dict[str, object]]] = None,
) -> tuple[bool, str, str]:
    """Run read-only validation returning ``(unvalidated_retry_needed, results_path_str, summary_line)``."""
    if not config.validation_enabled or not config.validation_adapter:
        return False, "", ""

    runner_fn = validate_fn or (
        lambda p: invoke_validation_subprocess(
            p,
            adapter_spec=config.validation_adapter,
            dsn=config.validation_dsn,
            python_bin=config.validation_python,
            functions_file=config.validation_functions_file,
            prod_only_schemas=config.validation_prod_only_schemas,
            row_cap=config.validation_row_cap,
            file_timeout_seconds=config.validation_file_timeout_seconds,
            dry_run=False,
        )
    )
    try:
        report = runner_fn(artifact_path)
    except ConnectionError as exc:
        return True, "", f"not run (database unreachable: {exc}; will retry)"
    except Exception as exc:
        # Config/driver issue: report once, do not retry infinitely
        return False, "", f"validation configuration/runner error: {exc}"

    if report.get("unreachable"):
        return True, "", f"not run (database unreachable: {report.get('error', 'unreachable')}; will retry)"

    results_path, summary_line = write_validation_results(artifact_path, key, report)
    return False, str(results_path), summary_line


def run_pass(
    config: BotConfig,
    tracker: Tracker,
    reviewer: Reviewer,
    notifier: NotifierChain,
    dry_run: bool = False,
    baseline: bool = False,
    logger: Optional[logging.Logger] = None,
    wake_check_fn: Optional[Callable[[], WakeDecision]] = None,
    validate_fn: Optional[Callable[[Path], Dict[str, object]]] = None,
    now: Optional[datetime] = None,
) -> PassSummary:
    """Execute one complete bot pass following the documented order of operations."""
    log = logger or logging.getLogger("peer_review_bot")
    state = BotState.load(config.state_file)

    # 1. Poll tracker for items currently awaiting review
    try:
        review_items = tracker.fetch_review_items()
    except Exception as exc:
        if not dry_run:
            _record_and_maybe_announce_failure(
                state=state,
                config=config,
                notifier=notifier,
                target="__pass__",
                service="tracker",
                exc=exc,
                log=log,
                now=now,
            )
            state.save(config.state_file)
        else:
            log.error("[dry-run] Tracker poll failed [%s]: %s", classify_failure(exc), exc)
        return PassSummary(errors=1, dry_run=dry_run)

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

    reviewed_count = 0
    notified_count = 0
    retried_notifications = 0
    validated_count = 0
    retried_validations = 0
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
            state.last_pass_at = _utc_now_iso()
            _clear_and_maybe_announce_recovery(state=state, notifier=notifier, target="__pass__", log=log)
            state.save(config.state_file)
        return PassSummary(
            polled=len(review_items),
            archived=archived_count,
            baselined=baselined_count,
            pruned=len(pruned),
            dry_run=dry_run,
        )

    # 3. Resend owed notifications (cheap step — runs even on dark wake; never repeats review)
    for item in review_items:
        if state.needs_notification(item.key):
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

    # Determine whether any long work (new reviews or validation retries) is queued
    new_items = [item for item in review_items if not state.is_reviewed(item.key)]
    unvalidated_items = [
        item for item in review_items if config.validation_enabled and state.needs_validation(item.key)
    ]

    # 5. Ask about maintenance/dark wake ONLY when there is long work to defer
    if (new_items or unvalidated_items) and not dry_run:
        decision = (
            wake_check_fn()
            if wake_check_fn is not None
            else check_dark_wake(
                skip_check=config.skip_dark_wake_check,
                max_age_seconds=config.dark_wake_max_age_seconds,
                now=now,
            )
        )
        log.info("Wake check: defer=%s reason=%s (%s)", decision.defer, decision.reason, decision.evidence)
        if decision.defer:
            state.last_dark_wake_defer_at = _utc_now_iso()
            state.last_dark_wake_evidence = decision.evidence
            pruned = state.prune_to_active(active_keys)
            state.save(config.state_file)
            return PassSummary(
                polled=len(review_items),
                archived=archived_count,
                notified=notified_count,
                retried_notifications=retried_notifications,
                pruned=len(pruned),
                errors=error_count,
                deferred=True,
                dry_run=False,
            )
        # Awake — clear any prior dark-wake deferral banner
        state.last_dark_wake_defer_at = ""
        state.last_dark_wake_evidence = ""

    # 4. Retry owed validation for items whose DB was unreachable earlier
    for item in unvalidated_items:
        record = state.items[item.key]
        artifact_path = Path(record.artifact_path) if record.artifact_path else (
            config.output_dir / f"{item.key}{config.artifact_extension}"
        )
        if dry_run:
            retried_validations += 1
            log.info("[dry-run] Would retry validation for %s (%s)", item.key, artifact_path.name)
            continue
        if not artifact_path.is_file():
            state.mark_validated(item.key)
            state.save(config.state_file)
            continue
        still_unval, results_path_str, val_summary = _run_validation_for_artifact(
            config, item.key, artifact_path, validate_fn=validate_fn
        )
        if not still_unval:
            state.mark_validated(item.key, results_path=results_path_str)
            state.save(config.state_file)
            retried_validations += 1
            validated_count += 1
            log.info("Validation retry finished for %s: %s", item.key, val_summary)
            notifier.notify(
                f"Validation Ready: {item.key}",
                f":white_check_mark: Read-only validation finished for *{item.key}*: {val_summary}",
            )
        else:
            log.info("Validation still unreachable for %s: %s", item.key, val_summary)

    # 6. Review new items, optionally validate, notify, save state after each item
    for item in new_items:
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
            unval_flag, results_path_str, val_summary = _run_validation_for_artifact(
                config, item.key, artifact_path, validate_fn=validate_fn
            )
            if results_path_str:
                validated_count += 1
            message = format_review_message(item, artifact_path, validation_summary=val_summary)
            # Persist reviewed=True BEFORE notifying so a notification failure never repeats the review
            state.mark_reviewed(
                key=item.key,
                artifact_path=str(artifact_path),
                raw_path=str(raw_path),
                results_path=results_path_str,
                summary=item.summary,
                notification_text=message,
                unvalidated=unval_flag,
            )
            _clear_and_maybe_announce_recovery(state=state, notifier=notifier, target=item.key, log=log)
            state.save(config.state_file)
            reviewed_count += 1
            log.info("Reviewed %s -> %s", item.key, artifact_path.name)
        except Exception as exc:
            error_count += 1
            _record_and_maybe_announce_failure(
                state=state,
                config=config,
                notifier=notifier,
                target=item.key,
                service="reviewer",
                exc=exc,
                log=log,
                now=now,
            )
            state.save(config.state_file)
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

    # 8. Prune state to items still in review so a re-assignment triggers again
    pruned = state.prune_to_active(active_keys)
    if pruned:
        log.info("Pruned %d item(s) no longer in review: %s", len(pruned), ", ".join(pruned))
    if not dry_run:
        state.last_pass_at = _utc_now_iso()
        _clear_and_maybe_announce_recovery(state=state, notifier=notifier, target="__pass__", log=log)
        state.save(config.state_file)

    return PassSummary(
        polled=len(review_items),
        archived=archived_count,
        reviewed=reviewed_count,
        notified=notified_count,
        retried_notifications=retried_notifications,
        validated=validated_count,
        retried_validations=retried_validations,
        pruned=len(pruned),
        errors=error_count,
        dry_run=dry_run,
    )


def run_rereview(
    key: str,
    config: BotConfig,
    tracker: Tracker,
    reviewer: Reviewer,
    notifier: NotifierChain,
    *,
    dry_run: bool = False,
    logger: Optional[logging.Logger] = None,
    wake_check_fn: Optional[Callable[[], WakeDecision]] = None,
    validate_fn: Optional[Callable[[Path], Dict[str, object]]] = None,
) -> int:
    """Re-review one item currently in review, preserving earlier output in Previous/<stamp>/."""
    log = logger or logging.getLogger("peer_review_bot")
    review_items = tracker.fetch_review_items()
    target_item = next((i for i in review_items if i.key.lower() == key.strip().lower()), None)
    if target_item is None:
        print(
            f"Refused --rereview {key}: item is not currently in a review status.",
            file=sys.stderr,
        )
        return 1

    if dry_run:
        print(
            f"[dry-run] Would re-review {target_item.key} ({target_item.summary}), "
            f"move prior files to {config.output_dir / 'Previous'}/<timestamp>/ after reviewer answers, and notify."
        )
        return 0

    decision = (
        wake_check_fn()
        if wake_check_fn is not None
        else check_dark_wake(
            skip_check=config.skip_dark_wake_check,
            max_age_seconds=config.dark_wake_max_age_seconds,
        )
    )
    if decision.defer:
        log.info("Deferring --rereview %s during dark wake (%s)", target_item.key, decision.evidence)
        return 0

    state = BotState.load(config.state_file)

    # Call reviewer FIRST — a failed re-review must move NOTHING.
    try:
        result = reviewer.review(target_item)
    except Exception as exc:
        _record_and_maybe_announce_failure(
            state=state,
            config=config,
            notifier=notifier,
            target=target_item.key,
            service="reviewer",
            exc=exc,
            log=log,
        )
        state.save(config.state_file)
        return 1

    # Reviewer succeeded: forget recorded state, preserve earlier files in Previous/, save new files.
    state.forget_item(target_item.key)
    moved = move_to_previous(
        config.output_dir,
        target_item.key,
        config.artifact_extension,
        dry_run=False,
    )
    for act in moved:
        log.info("Preserved prior file %s -> %s", act.source.name, act.destination)

    artifact_path, raw_path = _save_review_files(
        output_dir=config.output_dir,
        key=target_item.key,
        artifact_extension=config.artifact_extension,
        artifact_text=result.artifact_text,
        raw_response=result.raw_response,
    )
    unval_flag, results_path_str, val_summary = _run_validation_for_artifact(
        config, target_item.key, artifact_path, validate_fn=validate_fn
    )
    message = format_review_message(target_item, artifact_path, validation_summary=val_summary)
    state.mark_reviewed(
        key=target_item.key,
        artifact_path=str(artifact_path),
        raw_path=str(raw_path),
        results_path=results_path_str,
        summary=target_item.summary,
        notification_text=message,
        unvalidated=unval_flag,
    )
    state.save(config.state_file)

    outcome = notifier.notify(f"Peer Review Ready: {target_item.key}", message)
    if outcome.delivered:
        state.mark_notified(target_item.key)
        state.save(config.state_file)
        log.info("Re-reviewed and notified %s -> %s", target_item.key, artifact_path.name)
        return 0

    log.warning("Re-review saved for %s but notification failed; will retry next pass.", target_item.key)
    return 1


def run_validate_command(
    artifact_path: Path,
    config: BotConfig,
    *,
    dry_run: bool = False,
    validate_fn: Optional[Callable[[Path], Dict[str, object]]] = None,
) -> int:
    """Validate any saved SQL artifact on demand (supports --dry-run preview without DB access)."""
    if not artifact_path.is_file():
        print(f"Artifact file not found: {artifact_path}", file=sys.stderr)
        return 2

    sql_text = artifact_path.read_text(encoding="utf-8", errors="replace")
    key = artifact_path.stem

    if dry_run:
        preview = run_validation_on_text(
            sql_text,
            adapter=None,
            functions_file=config.validation_functions_file,
            prod_only_schemas=config.validation_prod_only_schemas,
            row_cap=config.validation_row_cap,
            file_timeout_seconds=config.validation_file_timeout_seconds,
            dry_run=True,
        )
        print(f"=== Validation Dry-Run Preview: {artifact_path.name} ===")
        print(f"Would run ({len(preview['executed'])}):")
        for item in preview["executed"]:
            print(f"  {item['index']}. {item['title']}")
        print(f"Would skip ({len(preview['skipped'])}):")
        for item in preview["skipped"]:
            print(f"  {item['index']}. {item['title']} — {item['reason']}")
        return 0

    if not config.validation_adapter:
        print(
            "Validation error: VALIDATION_ADAPTER is not configured.\n"
            "-> Set VALIDATION_ADAPTER in config.env (see docs/writing-a-database-adapter.md).",
            file=sys.stderr,
        )
        return 2

    with single_instance_lock(config.lock_file) as acquired:
        if not acquired:
            print(f"Another peer-review-bot instance holds {config.lock_file}; try again shortly.", file=sys.stderr)
            return 1
        runner_fn = validate_fn or (
            lambda p: invoke_validation_subprocess(
                p,
                adapter_spec=config.validation_adapter,
                dsn=config.validation_dsn,
                python_bin=config.validation_python,
                functions_file=config.validation_functions_file,
                prod_only_schemas=config.validation_prod_only_schemas,
                row_cap=config.validation_row_cap,
                file_timeout_seconds=config.validation_file_timeout_seconds,
                dry_run=False,
            )
        )
        report = runner_fn(artifact_path)
        if report.get("unreachable"):
            print(f"Validation not run: database unreachable ({report.get('error', 'unknown')})", file=sys.stderr)
            return 1
        results_path, summary_line = write_validation_results(artifact_path, key, report)
        print(f"Validation complete: {summary_line}")
        print(f"Results written (chmod 600): {results_path}")
        return 0


def run_check(
    config: BotConfig,
    tracker: Tracker,
    reviewer: Reviewer,
    notifier: NotifierChain,
    *,
    probe_validation_fn: Optional[Callable[[], str]] = None,
    scheduler_status_fn: Optional[Callable[[], object]] = None,
) -> int:
    """Verify every configured service with actionable '->' fix lines."""
    failures = 0
    checks = [
        ("tracker", tracker.check_connection),
        ("reviewer", reviewer.check_connection),
        ("notifier", notifier.check_configuration),
    ]
    for name, fn in checks:
        try:
            detail = fn()
            print(f"[check] {name:11s}: {detail}")
            if detail.startswith("WARN"):
                print(f"  -> Configure SLACK_BOT_TOKEN+SLACK_CHANNEL, OUTBOX_ENABLED=true, or DESKTOP_NOTIFY=true.")
        except Exception as exc:
            failures += 1
            kind = classify_failure(exc)
            print(f"[check] {name:11s}: FAIL [{kind}] ({exc})", file=sys.stderr)
            print(f"  {remediation_hint(kind, name, exc)}", file=sys.stderr)

    # Probe optional validation whenever configured (warn if off & broken; fail only if enabled)
    if config.validation_adapter:
        prober = probe_validation_fn or (
            lambda: probe_database_readonly(
                config.validation_adapter,
                dsn=config.validation_dsn,
                python_bin=config.validation_python,
            )
        )
        try:
            v_detail = prober()
            mode_note = "enabled" if config.validation_enabled else "configured but disabled"
            print(f"[check] {'validation':11s}: {v_detail} [{mode_note}]")
        except Exception as exc:
            kind = classify_failure(exc)
            if config.validation_enabled:
                failures += 1
                print(f"[check] {'validation':11s}: FAIL [{kind}] ({exc})", file=sys.stderr)
                print(f"  {remediation_hint(kind, 'validation', exc)}", file=sys.stderr)
            else:
                print(f"[check] {'validation':11s}: WARN (disabled, probe failed [{kind}]: {exc})")
                print(f"  {remediation_hint(kind, 'validation', exc)}")
    else:
        print(f"[check] {'validation':11s}: off (not configured)")

    # Report scheduler status & last full pass / dark-wake state
    if scheduler_status_fn is not None:
        sched = scheduler_status_fn()
        print(f"[check] {'scheduler':11s}: {getattr(sched, 'detail', sched)}")
    elif sys.platform == "darwin":
        from scheduler.make_agent import inspect_scheduler_status

        sched = inspect_scheduler_status(REPO_ROOT)
        print(f"[check] {'scheduler':11s}: {sched.detail}")
        if not sched.installed:
            print("  -> Run `./scheduler/install.sh` to install the login-session LaunchAgent.")
        elif not sched.matches_checkout:
            print("  -> Run `./scheduler/install.sh` to point the LaunchAgent at this checkout.")
        if sched.legacy_cron_active:
            print("  -> Remove the older crontab entry with `crontab -e` to prevent duplicate runs.")
    else:
        print(f"[check] {'scheduler':11s}: manual/systemd/cron on {sys.platform}")

    state = BotState.load(config.state_file)
    last_pass = state.last_pass_at or "never (run a pass or --baseline)"
    print(f"[check] {'last_pass':11s}: {last_pass}")
    if state.last_dark_wake_defer_at:
        print(
            f"[check] {'wake_state':11s}: WARN (last pass deferred for dark wake at "
            f"{state.last_dark_wake_defer_at}: {state.last_dark_wake_evidence})"
        )
        print("  -> If the machine is awake and this persists, test with SKIP_DARK_WAKE_CHECK=true.")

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
            skip_dark_wake_check=True,
        )
        tracker = _DemoTracker()
        reviewer = DemoReviewer(fence_lang="sql")
        notifier = NotifierChain(cfg)

        print("=== Peer Review Bot Zero-Credential Demo ===")
        run_check(cfg, tracker, reviewer, notifier, scheduler_status_fn=lambda: "demo (skipped)")

        print("\n--- Pass 1: Review new items & queue outbox ---")
        s1 = run_pass(cfg, tracker, reviewer, notifier)
        print(f"Pass 1 summary: {s1}")

        print("\n--- Validation dry-run preview on DEMO-101.sql ---")
        run_validate_command(cfg.output_dir / "DEMO-101.sql", cfg, dry_run=True)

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
        "--rereview",
        metavar="KEY",
        default=None,
        help="Re-review one item currently in review, moving earlier output into Previous/<timestamp>/ on success.",
    )
    parser.add_argument(
        "--validate",
        type=Path,
        metavar="ARTIFACT",
        default=None,
        help="Run on-demand read-only SQL validation on a saved artifact (combine with --dry-run to preview).",
    )
    parser.add_argument(
        "--setup",
        action="store_true",
        help="Launch guided interactive setup (writes chmod 600 config.env, runs --check, offers --baseline).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify tracker, reviewer, notifier, optional validation, and scheduler without mutating state.",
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

    if args.setup:
        from scheduler.make_agent import install_agent

        def _do_check(cfg_path: Path) -> int:
            c = load_bot_config(config_file=cfg_path)
            t = RestIssueTracker(c)
            r = DemoReviewer(c.artifact_fence_lang) if c.reviewer_mode == "demo" else HttpReviewer(c)
            return run_check(c, t, r, NotifierChain(c))

        def _do_baseline(cfg_path: Path):
            c = load_bot_config(config_file=cfg_path)
            t = RestIssueTracker(c)
            items = t.fetch_review_items()
            first_key = items[0].key if items else None
            r = DemoReviewer(c.artifact_fence_lang) if c.reviewer_mode == "demo" else HttpReviewer(c)
            s = run_pass(c, t, r, NotifierChain(c), baseline=True)
            return s.baselined, first_key

        def _do_test_notify(cfg_path: Path) -> bool:
            c = load_bot_config(config_file=cfg_path)
            out = NotifierChain(c).notify("Peer Review Bot Setup", "Test notification from peer-review-bot --setup.")
            return out.delivered

        return run_guided_setup(
            config_path=args.config,
            check_fn=_do_check,
            baseline_fn=_do_baseline,
            test_notify_fn=_do_test_notify,
            install_scheduler_fn=lambda p: install_agent(REPO_ROOT, p) if sys.platform == "darwin" else 0,
        )

    config_path = args.config
    if config_path is None:
        candidate = default_config_path({})
        if candidate.is_file():
            config_path = candidate

    if args.validate is not None:
        try:
            config = load_bot_config(config_file=config_path)
        except ConfigError as exc:
            print(f"Configuration error: {exc}", file=sys.stderr)
            return 2
        return run_validate_command(args.validate, config, dry_run=args.dry_run)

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

    if args.rereview is not None:
        if args.dry_run:
            return run_rereview(args.rereview, config, tracker, reviewer, notifier, dry_run=True, logger=logger)
        with single_instance_lock(config.lock_file) as acquired:
            if not acquired:
                logger.info("Another peer-review-bot instance holds %s; exiting cleanly.", config.lock_file)
                return 0
            return run_rereview(args.rereview, config, tracker, reviewer, notifier, dry_run=False, logger=logger)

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
