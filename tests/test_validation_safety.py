"""Read-only SQL validation safety proofs, AST checks, fuzzing, scorecard, and subprocess E2E."""

from __future__ import annotations

import ast
import random
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from typing import List

from peer_review_bot.__main__ import run_pass, run_validate_command
from peer_review_bot.config import BotConfig
from peer_review_bot.notify import NotifierChain
from peer_review_bot.reviewer import ReviewResult
from peer_review_bot.state import BotState
from peer_review_bot.tracker import IssueItem
from peer_review_bot.validation.database import FakeDatabaseAdapter
from peer_review_bot.validation.guard import (
    FORBIDDEN_KEYWORDS,
    evaluate_statement,
    inspect_sql_script,
    name_query,
)
from peer_review_bot.validation.report import (
    render_results_markdown,
    score_expectation,
    summarize_validation_report,
)
from peer_review_bot.validation.runner import (
    FIXED_NONPROD_TARGET,
    invoke_validation_subprocess,
    run_validation_on_text,
)

RUNNER_PATH = Path(__file__).resolve().parent.parent / "peer_review_bot" / "validation" / "runner.py"


class ValidationSafetyTests(unittest.TestCase):
    def test_runner_source_ast_enforces_read_only_invariants(self) -> None:
        """AST proof over runner.py: no commit/write helpers, 2 guarded executes, constant target."""
        source = RUNNER_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(RUNNER_PATH))

        # 1. No write/commit attribute or function name anywhere in runner.py
        forbidden_names = {"commit", "executemany", "executescript"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in forbidden_names:
                self.fail(f"Forbidden attribute {node.attr!r} found in runner.py:{node.lineno}")
            if isinstance(node, ast.Name) and node.id in forbidden_names:
                self.fail(f"Forbidden name {node.id!r} found in runner.py:{node.lineno}")

        # 2. Exactly two .execute() calls in the entire file, both inside _execute_single_query
        execute_locs: List[int] = []
        exec_fn_node = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_execute_single_query":
                exec_fn_node = node
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "execute":
                execute_locs.append(node.lineno)
        self.assertIsNotNone(exec_fn_node)
        self.assertEqual(len(execute_locs), 2, f"Expected exactly 2 execute calls, found {execute_locs}")

        # 3. Guard evaluate_statement is called in _execute_single_query BEFORE both executes
        guard_lines = [
            n.lineno
            for n in ast.walk(exec_fn_node)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "evaluate_statement"
        ]
        self.assertTrue(guard_lines, "_execute_single_query must call evaluate_statement")
        self.assertLess(min(guard_lines), min(execute_locs))

        # 4. Every .connect(...) call passes FIXED_NONPROD_TARGET
        connect_calls = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "connect"
        ]
        self.assertEqual(len(connect_calls), 1)
        first_arg = connect_calls[0].args[0]
        self.assertIsInstance(first_arg, ast.Name)
        self.assertEqual(first_arg.id, "FIXED_NONPROD_TARGET")

    def test_every_denied_keyword_rejected_as_code_but_allowed_in_strings_comments_and_quotes(self) -> None:
        for kw in sorted(FORBIDDEN_KEYWORDS):
            for variant in (kw.upper(), kw.lower(), kw.capitalize()):
                # Rejected as standalone statement
                self.assertFalse(evaluate_statement(f"{variant} demo_tbl").allowed, kw)
                # Rejected spliced into a SELECT
                self.assertFalse(
                    evaluate_statement(f"SELECT id FROM demo_tbl WHERE {variant} = 1").allowed,
                    kw,
                )
            # Accepted inside string literal, line comment, block comment, and double-quoted identifier
            safe_sql = (
                f"-- {kw} inside comment\n"
                f"SELECT \"{kw}_COL\" FROM demo_tbl "
                f"WHERE label = '{kw} literal' /* {kw} block */"
            )
            dec = evaluate_statement(safe_sql)
            self.assertTrue(dec.allowed, f"False refusal for {kw} in safe position: {dec.reason}")

    def test_refuses_locks_sequences_dblinks_escapes_functions_placeholders_and_prod_schemas(self) -> None:
        unsafe_cases = [
            "SELECT * FROM accounts FOR UPDATE",
            "SELECT * FROM accounts FOR SHARE",
            "SELECT acct_seq.NEXTVAL FROM dual",
            "SELECT acct_seq.CURRVAL FROM dual",
            "SELECT * FROM accounts@remote_link",
            "SELECT {fn user()} FROM dual",
            "{call risky_proc()}",
            "SELECT evil_autonomous_fn(id) FROM accounts",
            "SELECT custom_pkg.write_audit(id) FROM accounts",
            "WITH FUNCTION f RETURN NUMBER IS BEGIN RETURN 1; END; SELECT f() FROM dual",
            "SELECT id INTO v_id FROM accounts",
            "SELECT * FROM accounts WHERE id = {{TICKET_ID}}",
            "SELECT * FROM accounts WHERE ticket = '{{TICKET_ID}}'",
            "SELECT * FROM accounts WHERE ticket = '<INSERT_KEY>'",
            "SELECT * FROM accounts WHERE id = :bind_id",
            "SELECT * FROM accounts WHERE id = &subst_id",
            "SELECT * FROM prod_ledger.accounts",
            "SELECT 1; DELETE FROM accounts",
            "SELECT 'unterminated",
            "SELECT * FROM accounts /* unterminated",
        ]
        for sql in unsafe_cases:
            dec = evaluate_statement(sql, prod_only_schemas=("prod_ledger",))
            self.assertFalse(dec.allowed, f"Should have refused: {sql}")

        # Alternative quoting & dollar-quoting containing dangerous words as string data are allowed
        self.assertTrue(
            evaluate_statement("SELECT q'[DELETE FROM accounts]' AS txt FROM demo_tbl").allowed
        )
        self.assertTrue(
            evaluate_statement("SELECT $$DROP TABLE x$$ AS txt FROM demo_tbl").allowed
        )

    def test_randomized_mixtures_only_run_safe_queries_and_never_commit(self) -> None:
        rng = random.Random(20261221)
        safe_pool = [
            "SELECT COUNT(*) AS cnt FROM config_items WHERE status = 'ACTIVE'",
            "SELECT LOWER(code), COALESCE(tier, 'NONE') FROM fee_tiers ORDER BY id",
            "WITH active AS (SELECT id FROM config_items) SELECT COUNT(*) FROM active",
            "SELECT MAX(version) FROM schema_meta WHERE note = 'UPDATE safe'",
        ]
        unsafe_pool = [
            "UPDATE config_items SET status = 'OFF'",
            "DELETE FROM config_items WHERE id = 1",
            "COMMIT",
            "INSERT INTO audit_log VALUES (1)",
            "SELECT * FROM config_items FOR UPDATE",
            "SELECT custom_fn(id) FROM config_items",
            "SELECT * FROM config_items WHERE key = '{{UNFILLED}}'",
            "DROP TABLE config_items",
        ]

        adapter = FakeDatabaseAdapter()
        for _ in range(250):
            chosen_safe = rng.sample(safe_pool, k=rng.randint(1, 3))
            chosen_unsafe = rng.sample(unsafe_pool, k=rng.randint(1, 3))
            mixed = chosen_safe + chosen_unsafe
            rng.shuffle(mixed)
            script = ";\n".join(mixed) + ";\n"

            report = run_validation_on_text(script, adapter)
            self.assertEqual(report["target"], FIXED_NONPROD_TARGET)
            self.assertEqual(len(report["executed"]), len(chosen_safe))
            self.assertEqual(len(report["skipped"]), len(chosen_unsafe))

        # Every connection used FIXED_NONPROD_TARGET, entered read-only first, rolled back, never ran unsafe SQL
        self.assertGreater(len(adapter.connections), 250)
        for conn in adapter.connections:
            self.assertEqual(conn.target, FIXED_NONPROD_TARGET)
            self.assertEqual(conn.rollbacks, 1)
            self.assertTrue(conn.closed)
            self.assertEqual(conn.executed[0], "SET TRANSACTION READ ONLY")
            self.assertIn(conn.executed[1], safe_pool)

    def test_read_only_failure_aborts_before_query_runs(self) -> None:
        adapter = FakeDatabaseAdapter(fail_read_only=True)
        report = run_validation_on_text("SELECT 1 AS ok;", adapter)
        self.assertEqual(report["executed"][0]["status"], "error")
        self.assertEqual(len(adapter.connections), 1)
        # Only the read-only transaction statement was attempted; the SELECT never ran
        self.assertEqual(adapter.connections[0].executed, ["SET TRANSACTION READ ONLY"])
        self.assertEqual(adapter.connections[0].rollbacks, 1)

    def test_rollback_validation_section_skipped_but_rollback_baseline_runs(self) -> None:
        script = (
            "-- Rollback Baseline\n"
            "SELECT COUNT(*) FROM fee_rules;\n\n"
            "-- Rollback Validation\n"
            "SELECT COUNT(*) FROM fee_rules WHERE active = 0;\n"
            "SELECT id FROM fee_rules WHERE active = 0;\n\n"
            "-- Post-Check Active Rules\n"
            "SELECT COUNT(*) FROM fee_rules WHERE active = 1;\n"
        )
        decisions = inspect_sql_script(script)
        self.assertEqual(len(decisions), 4)
        self.assertTrue(decisions[0].allowed)   # Rollback Baseline runs
        self.assertFalse(decisions[1].allowed)  # Rollback Validation skipped
        self.assertFalse(decisions[2].allowed)  # Uncommented query inside Rollback Validation skipped
        self.assertTrue(decisions[3].allowed)   # New comment block ends rollback validation section

    def test_shared_query_naming_consistency_between_preview_and_report(self) -> None:
        script = (
            "-- Summary: Verify fee tier rows before rollout\n\n"
            "-- Pre-Checks\n\n"
            "-- Expected: exactly one row\n"
            "SELECT code FROM fee_tiers WHERE code = 'GOLD';\n\n"
            "-- 1. Check active partner count\n"
            "SELECT COUNT(*) FROM partners;\n\n"
            "-- wrapped sentence tail\n"
            "UPDATE partners SET active = 1;\n"
        )
        preview = run_validation_on_text(script, adapter=None, dry_run=True)
        adapter = FakeDatabaseAdapter()
        live = run_validation_on_text(script, adapter=adapter, dry_run=False)

        # Preview and live report produce identical query titles
        self.assertEqual(
            [q["title"] for q in preview["executed"]],
            [q["title"] for q in live["executed"]],
        )
        # Expectation-only comment falls back to table name + expectation
        self.assertIn("fee_tiers", preview["executed"][0]["title"])
        self.assertIn("Expected: exactly one row", preview["executed"][0]["title"])
        # Writer numbering stripped from descriptive comment
        self.assertEqual(preview["executed"][1]["title"], "Check active partner count")
        # Skipped statement named from SQL text, not wrapped comment tail
        self.assertTrue(preview["skipped"][0]["title"].startswith("UPDATE partners"))
        self.assertNotIn("wrapped sentence tail", preview["skipped"][0]["title"])

    def test_scorecard_verdicts_and_false_fail_fixes(self) -> None:
        # Whole-result exact count: pass, too few -> FAIL, too many -> FAIL
        self.assertEqual(score_expectation("Expected: exactly 1 row", ["id"], [(1,)]).verdict, "PASSED")
        self.assertEqual(score_expectation("Expected: exactly 1 row", ["id"], []).verdict, "FAILED")
        self.assertEqual(score_expectation("Expected: exactly 1 row", ["id"], [(1,), (2,)]).verdict, "FAILED")

        # Scoped entity claim in prefix or body: too many rows -> REVIEW (not false FAIL!)
        self.assertEqual(
            score_expectation("Expected for entity ACME: 1 row", ["id"], [(1,), (2,)]).verdict,
            "REVIEW",
        )
        self.assertEqual(
            score_expectation("Expected: if enabled, 1 row", ["id"], [(1,), (2,)]).verdict,
            "REVIEW",
        )
        # Self-contradictory counts -> REVIEW
        self.assertEqual(
            score_expectation("Expected: 0 rows or 2 rows", ["id"], [(1,)]).verdict,
            "REVIEW",
        )
        # Two stages in one comment -> evaluates against "before:" clause
        self.assertEqual(
            score_expectation("Expected: after the change: 1 row; before: none", ["id"], []).verdict,
            "PASSED",
        )
        # Post-change only -> BEFORE CHANGE
        self.assertEqual(
            score_expectation("Expected: after the change: 1 row", ["id"], []).verdict,
            "BEFORE CHANGE",
        )
        # Whole-word value check: ACTIVE must not match INACTIVE
        self.assertEqual(
            score_expectation("Expected: status = ACTIVE", ["status"], [("INACTIVE",)]).verdict,
            "FAILED",
        )
        self.assertEqual(
            score_expectation("Expected: status = ACTIVE", ["status"], [("ACTIVE",)]).verdict,
            "PASSED",
        )
        # PASS/FAIL status column
        self.assertEqual(
            score_expectation("Expected: check passes", ["check_result"], [("PASS",)]).verdict,
            "PASSED",
        )
        self.assertEqual(
            score_expectation("Expected: check passes", ["check_result"], [("FAIL",)]).verdict,
            "FAILED",
        )

    def test_real_subprocess_validation_and_unreachable_retry_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "nonprod.sqlite"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE fee_tiers (code TEXT, secret_row_marker TEXT)")
            conn.execute("INSERT INTO fee_tiers VALUES ('GOLD', 'NEVER_IN_SLACK_ROW_999')")
            conn.commit()
            conn.close()

            cfg = BotConfig(
                tracker_base_url="https://tracker.example.com",
                reviewer_mode="demo",
                output_dir=root / "output",
                state_file=root / "state.json",
                lock_file=root / "bot.lock",
                log_file=root / "bot.log",
                outbox_enabled=True,
                outbox_file=root / "outbox.jsonl",
                stdout_notify=False,
                skip_dark_wake_check=True,
                validation_enabled=True,
                validation_adapter="peer_review_bot.validation.database:SqliteReadOnlyAdapter",
                validation_dsn=str(db_path),
            )

            class _OneItemTracker:
                def __init__(self) -> None:
                    self.status = "In Review"

                def fetch_review_items(self):
                    if self.status == "In Review":
                        return [IssueItem(key="VAL-1", summary="Fee tier audit", status="In Review")]
                    return []

                def fetch_issue_status(self, key: str):
                    return self.status

                def check_connection(self) -> str:
                    return "OK"

            class _SqlReviewer:
                def review(self, item: IssueItem) -> ReviewResult:
                    sql = (
                        "-- Summary: Fee tier audit\n"
                        "-- Check GOLD tier row\n"
                        "-- Expected: exactly 1 row; code = GOLD\n"
                        "SELECT code, secret_row_marker FROM fee_tiers WHERE code = 'GOLD';\n"
                        "UPDATE fee_tiers SET code = 'HACKED';\n"
                    )
                    return ReviewResult(artifact_text=sql, raw_response={"ok": True}, extracted_blocks=1)

                def check_connection(self) -> str:
                    return "OK"

            tracker = _OneItemTracker()
            notifier = NotifierChain(cfg)

            # Pass 1: DB file missing -> review & notify still go out, item marked unvalidated
            missing_db = root / "missing.sqlite"
            cfg_missing = BotConfig(**{**cfg.__dict__, "validation_dsn": str(missing_db)})
            s1 = run_pass(cfg_missing, tracker, _SqlReviewer(), notifier)
            self.assertEqual(s1.reviewed, 1)
            self.assertEqual(s1.notified, 1)
            st1 = BotState.load(cfg.state_file)
            self.assertTrue(st1.needs_validation("VAL-1"))
            outbox_1 = cfg.outbox_file.read_text(encoding="utf-8")
            self.assertIn("database unreachable", outbox_1)

            # Pass 2: DB comes online -> validation retry runs in real subprocess without re-reviewing
            s2 = run_pass(cfg, tracker, _SqlReviewer(), notifier)
            self.assertEqual(s2.reviewed, 0)
            self.assertEqual(s2.retried_validations, 1)
            st2 = BotState.load(cfg.state_file)
            self.assertFalse(st2.needs_validation("VAL-1"))

            results_file = cfg.output_dir / "VAL-1_results.md"
            self.assertTrue(results_file.is_file())
            self.assertEqual(stat.S_IMODE(results_file.stat().st_mode), 0o600)
            results_md = results_file.read_text(encoding="utf-8")
            self.assertIn("**PASSED**", results_md)
            self.assertIn("UPDATE fee_tiers", results_md)
            self.assertIn("NEVER_IN_SLACK_ROW_999", results_md)

            # Notification MUST NOT contain query result rows!
            outbox_all = cfg.outbox_file.read_text(encoding="utf-8")
            self.assertNotIn("NEVER_IN_SLACK_ROW_999", outbox_all)
            self.assertIn("1 PASSED", outbox_all)

            # Verify DB was NOT modified
            verify_conn = sqlite3.connect(db_path)
            codes = [r[0] for r in verify_conn.execute("SELECT code FROM fee_tiers").fetchall()]
            verify_conn.close()
            self.assertEqual(codes, ["GOLD"])

            # Pass 3: Mark Done -> artifact, raw.json, AND _results.md all archive to Processed/
            tracker.status = "Done"
            s3 = run_pass(cfg, tracker, _SqlReviewer(), notifier)
            self.assertEqual(s3.archived, 3)
            archived_names = sorted(p.name for p in (cfg.output_dir / "Processed").iterdir())
            self.assertEqual(archived_names, ["VAL-1.raw.json", "VAL-1.sql", "VAL-1_results.md"])

            # On-demand --validate works even on archived files in Processed/
            rc_val = run_validate_command(cfg.output_dir / "Processed" / "VAL-1.sql", cfg, dry_run=False)
            self.assertEqual(rc_val, 0)


if __name__ == "__main__":
    unittest.main()
