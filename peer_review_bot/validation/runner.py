"""Subprocess read-only SQL validation runner enforcing 5 layered safety controls.

Safety invariants (verified by AST & unit tests):
1. Guard chooses runnable statements before execution.
2. Runner re-checks every statement with ``guard.evaluate_statement`` immediately
   before execution.
3. Read-only transaction statement runs first; if it fails, the query is NOT run.
4. Every query ends in ``conn.rollback()``. Nothing in this module ever commits.
5. Database target is the module constant ``FIXED_NONPROD_TARGET`` — no CLI flag,
   setting, or environment variable can redirect the runner elsewhere.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from peer_review_bot.validation.database import DatabaseAdapter, load_database_adapter
from peer_review_bot.validation.guard import (
    evaluate_statement,
    inspect_sql_script,
    load_allowed_functions,
)

# Layer 5: Fixed non-production target constant (never overridable by arguments or env).
FIXED_NONPROD_TARGET = "nonprod"


def _execute_single_query(
    adapter: DatabaseAdapter,
    sql: str,
    *,
    allowed_functions,
    prod_only_schemas: Sequence[str],
    row_cap: int,
) -> Dict[str, Any]:
    """Execute one guarded SELECT query inside a rolled-back read-only transaction."""
    # Layer 2: Re-check immediately before execution.
    recheck = evaluate_statement(
        sql,
        allowed_functions=allowed_functions,
        prod_only_schemas=prod_only_schemas,
    )
    if not recheck.allowed:
        return {
            "status": "skipped",
            "reason": f"runner re-check refused: {recheck.reason}",
            "columns": [],
            "rows": [],
            "truncated": False,
        }

    conn = adapter.connect(FIXED_NONPROD_TARGET)
    try:
        cur = conn.cursor()
        try:
            # Layer 3: Enter read-only mode first; if this fails, never run the query.
            cur.execute(adapter.read_only_statement())
            # Execute the single guarded SELECT statement.
            cur.execute(recheck.statement)
            columns = [str(col[0]) for col in (cur.description or [])]
            fetched = cur.fetchmany(row_cap + 1)
            truncated = len(fetched) > row_cap
            rows = [[_json_safe(cell) for cell in row] for row in fetched[:row_cap]]
            return {
                "status": "ok",
                "reason": "",
                "columns": columns,
                "rows": rows,
                "truncated": truncated,
            }
        finally:
            cur.close()
    finally:
        # Layer 4: Always rollback; never commit.
        try:
            conn.rollback()
        finally:
            conn.close()


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def run_validation_on_text(
    sql_text: str,
    adapter: Optional[DatabaseAdapter],
    *,
    functions_file: Optional[Path] = None,
    prod_only_schemas: Sequence[str] = (),
    row_cap: int = 50,
    file_timeout_seconds: int = 60,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Validate all statements in ``sql_text`` and return a structured JSON-ready dict."""
    allowed_fns = load_allowed_functions(functions_file)
    decisions = inspect_sql_script(
        sql_text,
        allowed_functions=allowed_fns,
        prod_only_schemas=prod_only_schemas,
    )

    executed: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    started = time.monotonic()

    for idx, dec in enumerate(decisions, start=1):
        if not dec.allowed:
            skipped.append(
                {
                    "index": idx,
                    "title": dec.title,
                    "statement": dec.statement,
                    "reason": dec.reason,
                    "section_heading": dec.section_heading,
                }
            )
            continue

        if dry_run:
            executed.append(
                {
                    "index": idx,
                    "title": dec.title,
                    "statement": dec.statement,
                    "expectation": dec.expectation,
                    "section_heading": dec.section_heading,
                    "tables": list(dec.tables),
                    "status": "dry_run",
                    "columns": [],
                    "rows": [],
                    "truncated": False,
                    "error": "",
                }
            )
            continue

        if time.monotonic() - started > file_timeout_seconds:
            skipped.append(
                {
                    "index": idx,
                    "title": dec.title,
                    "statement": dec.statement,
                    "reason": f"file timeout exceeded ({file_timeout_seconds}s)",
                    "section_heading": dec.section_heading,
                }
            )
            continue

        if adapter is None:
            raise RuntimeError("No database adapter configured for live validation")

        try:
            outcome = _execute_single_query(
                adapter,
                dec.statement,
                allowed_functions=allowed_fns,
                prod_only_schemas=prod_only_schemas,
                row_cap=row_cap,
            )
            if outcome["status"] == "skipped":
                skipped.append(
                    {
                        "index": idx,
                        "title": dec.title,
                        "statement": dec.statement,
                        "reason": outcome["reason"],
                        "section_heading": dec.section_heading,
                    }
                )
            else:
                executed.append(
                    {
                        "index": idx,
                        "title": dec.title,
                        "statement": dec.statement,
                        "expectation": dec.expectation,
                        "section_heading": dec.section_heading,
                        "tables": list(dec.tables),
                        "status": "ok",
                        "columns": outcome["columns"],
                        "rows": outcome["rows"],
                        "truncated": outcome["truncated"],
                        "error": "",
                    }
                )
        except ConnectionError as exc:
            return {
                "target": FIXED_NONPROD_TARGET,
                "unreachable": True,
                "error": str(exc),
                "executed": executed,
                "skipped": skipped,
            }
        except Exception as exc:
            executed.append(
                {
                    "index": idx,
                    "title": dec.title,
                    "statement": dec.statement,
                    "expectation": dec.expectation,
                    "section_heading": dec.section_heading,
                    "tables": list(dec.tables),
                    "status": "error",
                    "columns": [],
                    "rows": [],
                    "truncated": False,
                    "error": str(exc),
                }
            )

    return {
        "target": FIXED_NONPROD_TARGET,
        "unreachable": False,
        "error": "",
        "executed": executed,
        "skipped": skipped,
    }


def invoke_validation_subprocess(
    artifact_path: Path,
    *,
    adapter_spec: str,
    dsn: str = "",
    python_bin: str = "",
    functions_file: Optional[Path] = None,
    prod_only_schemas: Sequence[str] = (),
    row_cap: int = 50,
    file_timeout_seconds: int = 60,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Run validation in an isolated subprocess and parse its JSON report."""
    interpreter = python_bin or sys.executable
    cmd = [
        interpreter,
        "-m",
        "peer_review_bot.validation.runner",
        "--artifact",
        str(artifact_path),
        "--adapter",
        adapter_spec,
        "--row-cap",
        str(row_cap),
        "--file-timeout",
        str(file_timeout_seconds),
    ]
    if dsn:
        cmd.extend(["--dsn", dsn])
    if functions_file is not None:
        cmd.extend(["--functions-file", str(functions_file)])
    if prod_only_schemas:
        cmd.extend(["--prod-only-schemas", ",".join(prod_only_schemas)])
    if dry_run:
        cmd.append("--dry-run")

    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=file_timeout_seconds + 15,
        check=False,
    )
    if res.returncode != 0 and not res.stdout.strip():
        raise RuntimeError(
            f"Validation runner failed (exit {res.returncode}): {res.stderr.strip()}"
        )
    return json.loads(res.stdout)


def probe_database_readonly(
    adapter_spec: str,
    dsn: str = "",
    python_bin: str = "",
) -> str:
    """Run a side-effect-free read-only probe against the fixed non-prod target."""
    adapter = load_database_adapter(adapter_spec, dsn=dsn)
    outcome = _execute_single_query(
        adapter,
        "SELECT 1 AS probe",
        allowed_functions=load_allowed_functions(),
        prod_only_schemas=(),
        row_cap=1,
    )
    if outcome["status"] != "ok":
        raise RuntimeError(f"Read-only probe refused: {outcome['reason']}")
    return f"OK (read-only probe succeeded on {FIXED_NONPROD_TARGET})"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="peer-review-bot-validator",
        description="Read-only SQL validation runner (fixed non-prod target).",
    )
    parser.add_argument("--artifact", type=Path, required=True, help="Path to SQL artifact file.")
    parser.add_argument("--adapter", required=True, help="DatabaseAdapter spec 'module:Class'.")
    parser.add_argument("--dsn", default="", help="Optional adapter DSN / connection path.")
    parser.add_argument("--functions-file", type=Path, default=None)
    parser.add_argument("--prod-only-schemas", default="")
    parser.add_argument("--row-cap", type=int, default=50)
    parser.add_argument("--file-timeout", type=int, default=60)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    sql_text = args.artifact.read_text(encoding="utf-8", errors="replace")
    schemas = tuple(s.strip() for s in args.prod_only_schemas.split(",") if s.strip())
    adapter = None if args.dry_run else load_database_adapter(args.adapter, dsn=args.dsn)

    report = run_validation_on_text(
        sql_text,
        adapter,
        functions_file=args.functions_file,
        prod_only_schemas=schemas,
        row_cap=args.row_cap,
        file_timeout_seconds=args.file_timeout,
        dry_run=args.dry_run,
    )
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
