"""Validation scorecard verdicts, markdown report writer, and summary-only formatter.

Implements the expectation scorecard rules refined against real change packages:
- Verdicts: PASSED, FAILED, REVIEW, BEFORE CHANGE, NO EXPECTATION, ERROR.
- Too few rows is always FAILED; too many rows is FAILED only when the sentence
  counts the WHOLE result (not scoped entity claims like "entity X has one row",
  conditional sentences, or self-contradictory sentences).
- The label before the colon ("Expected for entity X:") scopes the sentence.
- Multi-stage expectations ("after the change: one row; before: none") evaluate
  against the current/pre-change stage.
- Value assertions (`col = VALUE`) check whole-word presence in result rows.
- Results files are written owner-only (chmod 0600); notifications carry only
  the one-line scorecard summary (never query result rows).
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_SUMMARY_MARKER_PREFIX = "-- [peer-review-bot validation]"
_HEADER_SUMMARY_RE = re.compile(r"^\s*--\s*(?:summary|ticket|subject)\s*:\s*(.+)$", re.IGNORECASE)

_WORD_TO_NUM = {
    "zero": 0,
    "none": 0,
    "no": 0,
    "0": 0,
    "one": 1,
    "a single": 1,
    "single": 1,
    "1": 1,
    "two": 2,
    "2": 2,
    "three": 3,
    "3": 3,
    "four": 4,
    "4": 4,
    "five": 5,
    "5": 5,
}
_EXACT_COUNT_RE = re.compile(
    r"\b(?:exactly\s+)?(zero|none|no|one|a single|single|two|three|four|five|\d+)\s+rows?\b",
    re.IGNORECASE,
)
_AT_LEAST_RE = re.compile(
    r"\b(?:at least|minimum of|>=)\s*(one|two|three|four|five|\d+)\s+rows?\b",
    re.IGNORECASE,
)
_VALUE_EQ_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*=\s*'?([A-Za-z0-9_.-]+)'?")
_CONDITIONAL_RE = re.compile(r"\b(?:if|unless|when|depending|may|might|could|should be reviewed)\b", re.IGNORECASE)
_SCOPED_ENTITY_RE = re.compile(
    r"\b(?:for\s+(?:each|every|entity|account|partner|program|user)\b|per\s+[a-z]+|entity\s+[A-Za-z0-9_]+\s+has)\b",
    re.IGNORECASE,
)
_AFTER_ONLY_RE = re.compile(r"\b(?:after\s+(?:the\s+)?change|post[- ]?change|once\s+applied)\b", re.IGNORECASE)
_BEFORE_CLAUSE_RE = re.compile(r"(?:before(?:\s+the\s+change)?|currently|pre[- ]?change)\s*[:\-]\s*([^;.]+)", re.IGNORECASE)


@dataclass(frozen=True)
class QueryVerdict:
    verdict: str  # PASSED, FAILED, REVIEW, BEFORE CHANGE, NO EXPECTATION, ERROR
    detail: str


def _parse_num(token: str) -> Optional[int]:
    low = token.strip().lower()
    if low in _WORD_TO_NUM:
        return _WORD_TO_NUM[low]
    if low.isdigit():
        return int(low)
    return None


def _whole_word_in_rows(target: str, rows: Sequence[Sequence[Any]]) -> bool:
    pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(target)}(?![A-Za-z0-9_])", re.IGNORECASE)
    for row in rows:
        for cell in row:
            if cell is not None and pat.search(str(cell)):
                return True
    return False


def score_expectation(
    expectation: str,
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
    error: str = "",
) -> QueryVerdict:
    """Evaluate a query's returned rows against its stated expectation comment."""
    if error:
        return QueryVerdict("ERROR", error)

    text = (expectation or "").strip()
    if not text:
        return QueryVerdict("NO EXPECTATION", "No expectation stated in comment.")

    # Separate optional prefix label before the first colon ("Expected for entity X: ...")
    prefix_label = ""
    body = text
    if ":" in text:
        prefix_label, body = text.split(":", 1)
        prefix_label = prefix_label.strip()
        body = body.strip()

    scoped = bool(_SCOPED_ENTITY_RE.search(prefix_label) or _SCOPED_ENTITY_RE.search(body))

    # Multi-stage expectations: evaluate against the "before / pre-change" clause when present
    before_m = _BEFORE_CLAUSE_RE.search(body)
    if before_m:
        body = before_m.group(1).strip()
    elif _AFTER_ONLY_RE.search(text):
        return QueryVerdict(
            "BEFORE CHANGE",
            "Expectation describes post-change state; query ran before change was applied.",
        )

    # Check PASS/FAIL status column if returned
    col_lower = [c.strip().lower() for c in columns]
    for status_col in ("status", "verdict", "check_result", "result"):
        if status_col in col_lower and rows:
            c_idx = col_lower.index(status_col)
            vals = {str(r[c_idx]).strip().upper() for r in rows if c_idx < len(r) and r[c_idx] is not None}
            if vals and vals <= {"PASS", "PASSED", "OK", "FAIL", "FAILED"}:
                if any(v in ("FAIL", "FAILED") for v in vals):
                    return QueryVerdict("FAILED", f"Column '{columns[c_idx]}' reported FAIL.")
                return QueryVerdict("PASSED", f"Verified column '{columns[c_idx]}' returned PASS.")

    row_count = len(rows)
    checked_notes: List[str] = []
    unchecked_notes: List[str] = []

    # Value assertions (`col = VALUE`) checked as whole words
    val_matches = list(_VALUE_EQ_RE.finditer(body))
    for vm in val_matches:
        col_name, expected_val = vm.group(1), vm.group(2)
        if not _whole_word_in_rows(expected_val, rows):
            return QueryVerdict(
                "FAILED",
                f"Expected value {col_name}={expected_val!r} not found as a whole word in result.",
            )
        checked_notes.append(f"{col_name}={expected_val}")

    # Row-count assertions
    at_least_m = _AT_LEAST_RE.search(body)
    exact_matches = list(_EXACT_COUNT_RE.finditer(body))

    # Self-contradictory counts (e.g., "0 rows ... 2 rows") -> REVIEW, never false FAIL
    distinct_exact = {_parse_num(m.group(1)) for m in exact_matches if _parse_num(m.group(1)) is not None}
    if len(distinct_exact) > 1:
        return QueryVerdict("REVIEW", "Expectation mentions multiple row counts; requires human review.")

    if at_least_m:
        min_rows = _parse_num(at_least_m.group(1))
        if min_rows is not None:
            if row_count < min_rows:
                return QueryVerdict("FAILED", f"Returned {row_count} row(s); expected at least {min_rows}.")
            checked_notes.append(f"row_count={row_count} >= {min_rows}")
    elif len(distinct_exact) == 1:
        expected_rows = next(iter(distinct_exact))
        if row_count < expected_rows:
            return QueryVerdict("FAILED", f"Returned {row_count} row(s); expected {expected_rows}.")
        if row_count > expected_rows:
            if scoped or _CONDITIONAL_RE.search(body):
                return QueryVerdict(
                    "REVIEW",
                    f"Returned {row_count} row(s) vs scoped/conditional expectation ({expected_rows}); human check needed.",
                )
            return QueryVerdict("FAILED", f"Returned {row_count} row(s); expected {expected_rows}.")
        checked_notes.append(f"row_count={row_count} == {expected_rows}")
    elif re.search(r"\b(?:none|zero|no rows|empty)\b", body, re.IGNORECASE):
        if row_count > 0:
            if scoped or _CONDITIONAL_RE.search(body):
                return QueryVerdict("REVIEW", f"Returned {row_count} row(s) under conditional/scoped rule.")
            return QueryVerdict("FAILED", f"Returned {row_count} row(s); expected 0.")
        checked_notes.append("row_count=0")

    if checked_notes:
        if _CONDITIONAL_RE.search(body) or scoped:
            unchecked_notes.append("narrative/conditional qualifiers not machine-verified")
        detail = f"Checked: {', '.join(checked_notes)}."
        if unchecked_notes:
            detail += f" Not checked: {'; '.join(unchecked_notes)}."
        return QueryVerdict("PASSED", detail)

    return QueryVerdict("REVIEW", "Expectation is narrative-only; human review required.")


def extract_ticket_summary(sql_text: str) -> str:
    """Extract the ticket summary line from the header comments of an artifact."""
    for line in (sql_text or "").splitlines()[:20]:
        m = _HEADER_SUMMARY_RE.match(line)
        if m:
            return m.group(1).strip()
        if line.strip() and not line.strip().startswith("--"):
            break
    return ""


def summarize_validation_report(report: Dict[str, Any]) -> Tuple[str, Dict[str, int]]:
    """Build a concise one-line summary (zero result rows) and verdict counts."""
    if report.get("unreachable"):
        return f"not run (database unreachable: {report.get('error', 'unknown')})", {}

    counts: Dict[str, int] = {
        "PASSED": 0,
        "FAILED": 0,
        "REVIEW": 0,
        "BEFORE CHANGE": 0,
        "NO EXPECTATION": 0,
        "ERROR": 0,
    }
    for entry in report.get("executed", []):
        v = score_expectation(
            entry.get("expectation", ""),
            entry.get("columns", []),
            entry.get("rows", []),
            entry.get("error", ""),
        )
        counts[v.verdict] = counts.get(v.verdict, 0) + 1

    skipped = len(report.get("skipped", []))
    executed = len(report.get("executed", []))
    parts = [f"{executed} ran", f"{skipped} skipped"]
    for label in ("PASSED", "FAILED", "REVIEW", "BEFORE CHANGE", "ERROR"):
        if counts.get(label, 0):
            parts.append(f"{counts[label]} {label}")
    return f"{report.get('target', 'nonprod')}: " + ", ".join(parts), counts


def render_results_markdown(
    key: str,
    artifact_text: str,
    report: Dict[str, Any],
) -> str:
    """Render the human-readable ``<key>_results.md`` scorecard and capped row tables."""
    summary_line, _ = summarize_validation_report(report)
    ticket_summary = extract_ticket_summary(artifact_text)
    lines: List[str] = [f"# Read-Only Validation Results: {key}", ""]
    if ticket_summary:
        lines.append(f"**Ticket summary:** {ticket_summary}")
    lines.append(f"**Target:** `{report.get('target', 'nonprod')}` (read-only, rolled back)")
    lines.append(f"**Summary:** {summary_line}")
    lines.append("")

    # Scorecard table
    executed = report.get("executed", [])
    if executed:
        lines.extend(
            [
                "## Scorecard",
                "",
                "| # | Query | Rows | Verdict | Notes |",
                "|---:|---|---:|---|---|",
            ]
        )
        for item in executed:
            verdict = score_expectation(
                item.get("expectation", ""),
                item.get("columns", []),
                item.get("rows", []),
                item.get("error", ""),
            )
            row_label = f"{len(item.get('rows', []))}{'+' if item.get('truncated') else ''}"
            title = str(item.get("title", "")).replace("|", "\\|")
            detail = verdict.detail.replace("|", "\\|")
            lines.append(f"| {item['index']} | {title} | {row_label} | **{verdict.verdict}** | {detail} |")
        lines.append("")

        lines.append("## Query Output")
        lines.append("")
        for item in executed:
            lines.append(f"### {item['index']}. {item.get('title', 'Query')}")
            if item.get("expectation"):
                lines.append(f"- **Expectation:** {item['expectation']}")
            if item.get("error"):
                lines.append(f"- **Error:** `{item['error']}`")
            else:
                cols = item.get("columns", [])
                rows = item.get("rows", [])
                if cols:
                    lines.append("")
                    lines.append("| " + " | ".join(str(c) for c in cols) + " |")
                    lines.append("| " + " | ".join("---" for _ in cols) + " |")
                    for r in rows:
                        lines.append("| " + " | ".join(str(c).replace("|", "\\|") for c in r) + " |")
                    if item.get("truncated"):
                        lines.append("")
                        lines.append("_Output capped at configured row limit._")
                else:
                    lines.append("_No rows returned._")
            lines.append("")

    skipped = report.get("skipped", [])
    if skipped:
        lines.extend(
            [
                "## Not Run (Refused / Skipped by Guard)",
                "",
                "| # | Statement | Reason |",
                "|---:|---|---|",
            ]
        )
        for item in skipped:
            title = str(item.get("title", "")).replace("|", "\\|")
            reason = str(item.get("reason", "")).replace("|", "\\|")
            lines.append(f"| {item['index']} | `{title}` | {reason} |")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def write_validation_results(
    artifact_path: Path,
    key: str,
    report: Dict[str, Any],
) -> Tuple[Path, str]:
    """Write ``<key>_results.md`` with chmod 0600 and append/replace one-line summary on artifact."""
    artifact_text = artifact_path.read_text(encoding="utf-8", errors="replace")
    summary_line, _ = summarize_validation_report(report)
    md = render_results_markdown(key, artifact_text, report)

    results_path = artifact_path.parent / f"{key}_results.md"
    fd = os.open(str(results_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(md)
    finally:
        try:
            os.chmod(results_path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass

    # Append or replace one-line summary comment at bottom of artifact
    marker_line = f"{_SUMMARY_MARKER_PREFIX} {summary_line} (see {results_path.name})"
    existing_lines = artifact_text.splitlines()
    filtered = [ln for ln in existing_lines if not ln.startswith(_SUMMARY_MARKER_PREFIX)]
    filtered.append(marker_line)
    artifact_path.write_text("\n".join(filtered).rstrip() + "\n", encoding="utf-8")

    return results_path, summary_line
