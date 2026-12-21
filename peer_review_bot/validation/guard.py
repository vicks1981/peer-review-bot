"""Pure, zero-I/O SQL read-only guard, section tracker, and shared query namer.

Design principles (fail-closed):
- Tokenizes SQL properly: single-quoted strings (with '' escapes), alternative
  quoting (q'[...]', $$...$$), double-quoted identifiers, line comments (--),
  and block comments (/* ... */).
- Accepts ONLY a single plain SELECT or WITH ... SELECT statement.
- Refuses DML, DDL, TCL (COMMIT/ROLLBACK/SAVEPOINT), procedural blocks
  (BEGIN/DECLARE/WITH FUNCTION/WITH PROCEDURE), row locks (FOR UPDATE/SHARE),
  sequence advances (NEXTVAL/CURRVAL), database links (@link), JDBC/driver
  escape syntax ({call ...}/{fn ...}), any function call not on the
  side-effect-free allowlist, unfilled template placeholders (even inside string
  literals), and references to configured production-only schemas.
- Tracks section banners across blank lines so post-rollback validation
  sections are skipped cleanly while "rollback baseline" and "precheck"
  sections remain runnable.
- Provides a single ``name_query`` helper used by both dry-run previews and
  final reports so they never disagree.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple

# Default side-effect-free SQL built-in functions (extensible via JSON data file).
DEFAULT_ALLOWED_FUNCTIONS: FrozenSet[str] = frozenset(
    {
        # Aggregates
        "AVG",
        "COUNT",
        "GROUP_CONCAT",
        "LISTAGG",
        "MAX",
        "MIN",
        "STRING_AGG",
        "SUM",
        # Window / analytic
        "DENSE_RANK",
        "FIRST_VALUE",
        "LAG",
        "LAST_VALUE",
        "LEAD",
        "NTILE",
        "RANK",
        "ROW_NUMBER",
        # Null / conditional / conversion
        "CAST",
        "COALESCE",
        "DECODE",
        "GREATEST",
        "IFNULL",
        "LEAST",
        "NULLIF",
        "NVL",
        "NVL2",
        "TO_CHAR",
        "TO_DATE",
        "TO_NUMBER",
        "TO_TIMESTAMP",
        "TYPEOF",
        # String functions
        "CHAR_LENGTH",
        "CONCAT",
        "INITCAP",
        "INSTR",
        "LEFT",
        "LENGTH",
        "LOWER",
        "LPAD",
        "LTRIM",
        "REGEXP_LIKE",
        "REGEXP_REPLACE",
        "REGEXP_SUBSTR",
        "REPLACE",
        "RIGHT",
        "RPAD",
        "RTRIM",
        "SUBSTR",
        "SUBSTRING",
        "TRIM",
        "UPPER",
        # Numeric / math
        "ABS",
        "CEIL",
        "CEILING",
        "FLOOR",
        "MOD",
        "POWER",
        "ROUND",
        "SIGN",
        "TRUNC",
        # Date / time (read-only)
        "ADD_MONTHS",
        "CURRENT_DATE",
        "CURRENT_TIME",
        "CURRENT_TIMESTAMP",
        "DATE",
        "DATETIME",
        "DATE_TRUNC",
        "EXTRACT",
        "JULIANDAY",
        "LAST_DAY",
        "MONTHS_BETWEEN",
        "NOW",
        "STRFTIME",
        "SYSDATE",
        "SYSTIMESTAMP",
        "TIME",
        "TRUNC_DATE",
    }
)

# Keywords that look like `KEYWORD (` in SQL syntax and are NOT function calls.
_SQL_PAREN_KEYWORDS: FrozenSet[str] = frozenset(
    {
        "AND",
        "AS",
        "BETWEEN",
        "BY",
        "CASE",
        "ELSE",
        "EXCEPT",
        "EXISTS",
        "FILTER",
        "FROM",
        "GROUP",
        "HAVING",
        "IN",
        "INTERSECT",
        "JOIN",
        "LIKE",
        "LIMIT",
        "NOT",
        "OFFSET",
        "ON",
        "OR",
        "ORDER",
        "OVER",
        "PARTITION",
        "SELECT",
        "THEN",
        "UNION",
        "USING",
        "VALUES",
        "WHEN",
        "WHERE",
        "WITH",
        "WITHIN",
    }
)

# Unconditionally forbidden SQL keywords (outside strings, comments, quoted names).
FORBIDDEN_KEYWORDS: FrozenSet[str] = frozenset(
    {
        "ALTER",
        "ATTACH",
        "BEGIN",
        "CALL",
        "COMMIT",
        "CREATE",
        "DECLARE",
        "DELETE",
        "DETACH",
        "DO",
        "DROP",
        "EXEC",
        "EXECUTE",
        "GRANT",
        "INSERT",
        "LOCK",
        "MERGE",
        "PRAGMA",
        "PROCEDURE",
        "PURGE",
        "RENAME",
        "REVOKE",
        "ROLLBACK",
        "SAVEPOINT",
        "SET",
        "TRUNCATE",
        "UPDATE",
        "UPSERT",
        "VACUUM",
    }
)

_PLACEHOLDER_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"\{\{[^}]+\}\}"),
    re.compile(r"\$\{[A-Za-z0-9_.-]+\}"),
    re.compile(r"<[A-Z][A-Z0-9_ -]{2,}>"),
    re.compile(r"\[\s*(?:TODO|TBD|INSERT|REPLACE|FILL|YOUR)[^\]]*\]", re.IGNORECASE),
)
_BIND_VAR_RE = re.compile(r"(?<!:):([A-Za-z_][A-Za-z0-9_]*)")
_SUBST_VAR_RE = re.compile(r"&([A-Za-z_][A-Za-z0-9_]*)")

# Section heading rules: narrow match for post-rollback validation, excluding baseline/precheck.
_ROLLBACK_VALIDATION_RE = re.compile(
    r"\b(?:post[- ]?rollback|after[- ]?rollback|rollback\s+(?:validation|verification|check))\b",
    re.IGNORECASE,
)
_ROLLBACK_BASELINE_RE = re.compile(
    r"\b(?:rollback\s+(?:baseline|precheck|pre-check)|pre[- ]?change|baseline)\b",
    re.IGNORECASE,
)
_EXPECTATION_LINE_RE = re.compile(r"^\s*expected(?:\s+[^:]*)?:", re.IGNORECASE)
_SCHEMA_NOTE_RE = re.compile(r"^\s*(?:schema|database|target|env|environment|note)\s*:", re.IGNORECASE)
_SECTION_BANNER_RE = re.compile(
    r"^\s*(?:section|part|step|phase)?\s*\d*[.:)-]?\s*"
    r"(?:pre[- ]?checks?|post[- ]?checks?|validation|verification|change|rollback|queries|summary)\s*$",
    re.IGNORECASE,
)
_LEADING_NUMBER_RE = re.compile(r"^\s*(?:(?:query|check|step)\s*)?#?\d+[.):\-]\s*", re.IGNORECASE)


@dataclass(frozen=True)
class Token:
    kind: str  # WORD, STRING, QUOTED_IDENT, COMMENT, NUMBER, SYMBOL, ESCAPE
    value: str
    upper: str


@dataclass(frozen=True)
class ParsedStatement:
    index: int
    sql: str
    comment_block: str
    section_heading: str
    expectation: str
    tables: Tuple[str, ...]
    title: str


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    reason: str
    statement: str
    title: str
    tables: Tuple[str, ...] = ()
    expectation: str = ""
    section_heading: str = ""


def load_allowed_functions(
    functions_file: Optional[Path] = None,
    extra: Optional[Iterable[str]] = None,
) -> FrozenSet[str]:
    """Build the allowed function set from defaults plus optional JSON file."""
    allowed: Set[str] = set(DEFAULT_ALLOWED_FUNCTIONS)
    if functions_file is not None and functions_file.is_file():
        data = json.loads(functions_file.read_text(encoding="utf-8"))
        if isinstance(data, list):
            allowed.update(str(item).strip().upper() for item in data if str(item).strip())
        elif isinstance(data, dict):
            for vals in data.values():
                if isinstance(vals, list):
                    allowed.update(str(item).strip().upper() for item in vals if str(item).strip())
    if extra:
        allowed.update(str(item).strip().upper() for item in extra if str(item).strip())
    return frozenset(allowed)


def _closing_q_delimiter(opener: str) -> str:
    return {"[": "]", "(": ")", "{": "}", "<": ">"}.get(opener, opener)


def tokenize_sql(sql: str) -> Tuple[List[Token], Optional[str]]:
    """Tokenize SQL cleanly, returning ``(tokens, error_reason)`` (fail-closed on unterminated tokens)."""
    tokens: List[Token] = []
    n = len(sql)
    i = 0

    while i < n:
        ch = sql[i]
        if ch.isspace():
            i += 1
            continue

        # Line comment: -- ...
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            end = sql.find("\n", i + 2)
            if end == -1:
                end = n
            text = sql[i:end]
            tokens.append(Token("COMMENT", text, ""))
            i = end
            continue

        # Block comment: /* ... */
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            if end == -1:
                return [], "unterminated block comment"
            text = sql[i : end + 2]
            tokens.append(Token("COMMENT", text, ""))
            i = end + 2
            continue

        # Alternative quoting: q'[...]' / Q'!...!'
        if ch in ("q", "Q") and i + 2 < n and sql[i + 1] == "'":
            opener = sql[i + 2]
            closer = _closing_q_delimiter(opener)
            end_marker = f"{closer}'"
            end = sql.find(end_marker, i + 3)
            if end == -1:
                return [], "unterminated alternative-quoted string literal"
            text = sql[i : end + 2]
            tokens.append(Token("STRING", text, ""))
            i = end + 2
            continue

        # Dollar-quoted string: $$...$$
        if ch == "$" and i + 1 < n and sql[i + 1] == "$":
            end = sql.find("$$", i + 2)
            if end == -1:
                return [], "unterminated dollar-quoted string literal"
            text = sql[i : end + 2]
            tokens.append(Token("STRING", text, ""))
            i = end + 2
            continue

        # Standard single-quoted string literal
        if ch == "'":
            j = i + 1
            closed = False
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    closed = True
                    j += 1
                    break
                j += 1
            if not closed:
                return [], "unterminated string literal"
            tokens.append(Token("STRING", sql[i:j], ""))
            i = j
            continue

        # Double-quoted identifier
        if ch == '"':
            j = i + 1
            closed = False
            while j < n:
                if sql[j] == '"':
                    if j + 1 < n and sql[j + 1] == '"':
                        j += 2
                        continue
                    closed = True
                    j += 1
                    break
                j += 1
            if not closed:
                return [], "unterminated quoted identifier"
            tokens.append(Token("QUOTED_IDENT", sql[i:j], sql[i + 1 : j - 1].upper()))
            i = j
            continue

        # Driver/JDBC escape syntax: {call ...} / {fn ...} / {...}
        if ch == "{":
            # Distinguish template placeholder {{...}} vs driver escape {...}
            if i + 1 < n and sql[i + 1] == "{":
                end = sql.find("}}", i + 2)
                if end != -1:
                    tokens.append(Token("ESCAPE", sql[i : end + 2], ""))
                    i = end + 2
                    continue
            end = sql.find("}", i + 1)
            if end == -1:
                return [], "unterminated brace escape sequence"
            tokens.append(Token("ESCAPE", sql[i : end + 1], ""))
            i = end + 1
            continue

        # Word / identifier / keyword
        if ch.isalpha() or ch == "_":
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] in ("_", "$", "#")):
                j += 1
            word = sql[i:j]
            tokens.append(Token("WORD", word, word.upper()))
            i = j
            continue

        # Number
        if ch.isdigit():
            j = i + 1
            while j < n and (sql[j].isdigit() or sql[j] == "."):
                j += 1
            tokens.append(Token("NUMBER", sql[i:j], sql[i:j]))
            i = j
            continue

        # Two-char symbols
        if i + 1 < n and sql[i : i + 2] in ("||", "!=", "<>", "<=", ">=", "::", ":="):
            sym = sql[i : i + 2]
            tokens.append(Token("SYMBOL", sym, sym))
            i += 2
            continue

        tokens.append(Token("SYMBOL", ch, ch))
        i += 1

    return tokens, None


def extract_tables(code_tokens: Sequence[Token]) -> Tuple[str, ...]:
    """Extract table names referenced after FROM / JOIN clauses (preserving order)."""
    tables: List[str] = []
    seen: Set[str] = set()
    n = len(code_tokens)
    i = 0
    while i < n:
        tok = code_tokens[i]
        if tok.kind == "WORD" and tok.upper in ("FROM", "JOIN"):
            i += 1
            if i >= n:
                break
            if code_tokens[i].value == "(":
                continue
            parts: List[str] = []
            while i < n and code_tokens[i].kind in ("WORD", "QUOTED_IDENT"):
                parts.append(code_tokens[i].value.strip('"'))
                if i + 1 < n and code_tokens[i + 1].value == ".":
                    i += 2
                else:
                    break
            if parts:
                name = ".".join(parts)
                key = name.lower()
                if key not in seen:
                    seen.add(key)
                    tables.append(name)
        i += 1
    return tuple(tables)


def extract_expectation(comment_block: str) -> str:
    """Extract any 'Expected: ...' line(s) from the comment block above a query."""
    if not comment_block:
        return ""
    lines = _clean_comment_lines(comment_block)
    collected: List[str] = []
    capturing = False
    for line in lines:
        if _EXPECTATION_LINE_RE.match(line):
            capturing = True
            collected.append(line.strip())
        elif capturing and line.strip() and not line.strip().startswith("==="):
            collected.append(line.strip())
        elif capturing:
            break
    return " ".join(collected).strip()


def _clean_comment_lines(comment_block: str) -> List[str]:
    out: List[str] = []
    for raw in comment_block.splitlines():
        line = raw.strip()
        if line.startswith("--"):
            line = line[2:].strip()
        if line.startswith("/*"):
            line = line[2:].strip()
        if line.endswith("*/"):
            line = line[:-2].strip()
        line = line.lstrip("*").strip()
        # Ignore decorative separator lines
        if not line or set(line) <= set("-=*#_~ "):
            continue
        out.append(line)
    return out


def _is_non_descriptive_title(line: str, section_heading: str) -> bool:
    if not line:
        return True
    if _EXPECTATION_LINE_RE.match(line):
        return True
    if _SCHEMA_NOTE_RE.match(line):
        return True
    if _SECTION_BANNER_RE.match(line):
        return True
    if section_heading and line.strip().lower() == section_heading.strip().lower():
        return True
    # Looks like the tail of a wrapped sentence (starts lowercase)
    if line[0].islower():
        return True
    return False


def name_query(
    sql: str,
    comment_block: str = "",
    *,
    section_heading: str = "",
    tables: Optional[Sequence[str]] = None,
    expectation: str = "",
    is_skipped: bool = False,
) -> str:
    """Shared deterministic query naming function used by both previews and reports.

    - Skipped statements are named from their own SQL text, never a stray comment.
    - Runnable queries prefer the descriptive comment directly above them (with
      writer numbering stripped), falling back to the tables read + expectation
      when the comment is only a section banner, expectation, or schema note.
    """
    if is_skipped:
        compact = " ".join(sql.strip().split())
        return compact[:72] + ("..." if len(compact) > 72 else "")

    lines = _clean_comment_lines(comment_block)
    candidate = ""
    for line in lines:
        cleaned = _LEADING_NUMBER_RE.sub("", line).strip()
        if not _is_non_descriptive_title(cleaned, section_heading):
            candidate = cleaned
            break

    if candidate:
        return candidate

    tbls = list(tables) if tables is not None else []
    if not tbls:
        tokens, err = tokenize_sql(sql)
        if not err:
            code_tokens = [t for t in tokens if t.kind != "COMMENT"]
            tbls = list(extract_tables(code_tokens))

    base = f"Query on {', '.join(tbls)}" if tbls else " ".join(sql.strip().split())[:64]
    exp = expectation or extract_expectation(comment_block)
    if exp:
        short_exp = exp if len(exp) <= 60 else exp[:57] + "..."
        return f"{base} ({short_exp})"
    return base


def _contains_placeholder(text: str) -> Optional[str]:
    for pat in _PLACEHOLDER_PATTERNS:
        m = pat.search(text)
        if m:
            return f"unfilled template placeholder {m.group(0)!r}"
    return None


def evaluate_statement(
    sql: str,
    *,
    comment_block: str = "",
    section_heading: str = "",
    allowed_functions: Optional[FrozenSet[str]] = None,
    prod_only_schemas: Sequence[str] = (),
    in_rollback_validation_section: bool = False,
) -> GuardDecision:
    """Evaluate a single SQL statement under strict fail-closed read-only rules."""
    stripped = (sql or "").strip().rstrip(";").strip()
    if not stripped:
        return GuardDecision(False, "empty statement", stripped, "", section_heading=section_heading)

    expectation = extract_expectation(comment_block)
    if in_rollback_validation_section:
        return GuardDecision(
            allowed=False,
            reason="post-rollback validation section (not applicable before change is applied)",
            statement=stripped,
            title=name_query(stripped, is_skipped=True),
            expectation=expectation,
            section_heading=section_heading,
        )

    tokens, tok_err = tokenize_sql(stripped)
    if tok_err:
        return GuardDecision(
            allowed=False,
            reason=f"parse error: {tok_err}",
            statement=stripped,
            title=name_query(stripped, is_skipped=True),
            expectation=expectation,
            section_heading=section_heading,
        )

    code_tokens = [t for t in tokens if t.kind != "COMMENT"]
    if not code_tokens:
        return GuardDecision(False, "comment-only block", stripped, "", section_heading=section_heading)

    # Reject multi-statement smuggling (any internal semicolon in code tokens)
    if any(t.kind == "SYMBOL" and t.value == ";" for t in code_tokens):
        return GuardDecision(
            allowed=False,
            reason="multiple statements in one block are refused",
            statement=stripped,
            title=name_query(stripped, is_skipped=True),
            expectation=expectation,
            section_heading=section_heading,
        )

    # Must start with plain SELECT or WITH
    first = code_tokens[0]
    if first.kind != "WORD" or first.upper not in ("SELECT", "WITH"):
        return GuardDecision(
            allowed=False,
            reason=f"statement starts with {first.value!r}; only plain SELECT/WITH queries are allowed",
            statement=stripped,
            title=name_query(stripped, is_skipped=True),
            expectation=expectation,
            section_heading=section_heading,
        )

    # Check for unfilled placeholders in code AND inside string literals (never comments)
    for tok in code_tokens:
        ph = _contains_placeholder(tok.value)
        if ph:
            return GuardDecision(
                allowed=False,
                reason=ph,
                statement=stripped,
                title=name_query(stripped, is_skipped=True),
                expectation=expectation,
                section_heading=section_heading,
            )

    # Reject driver escape syntax ({call ...}, {fn ...}) and template braces
    for tok in code_tokens:
        if tok.kind == "ESCAPE":
            return GuardDecision(
                allowed=False,
                reason=f"driver escape or template syntax {tok.value!r} is refused",
                statement=stripped,
                title=name_query(stripped, is_skipped=True),
                expectation=expectation,
                section_heading=section_heading,
            )

    # Check bind variables (:var) and substitution variables (&var) directly on tokens
    for idx in range(len(code_tokens) - 1):
        cur_t = code_tokens[idx]
        nxt_t = code_tokens[idx + 1]
        if cur_t.kind == "SYMBOL" and cur_t.value == ":" and nxt_t.kind == "WORD":
            return GuardDecision(
                allowed=False,
                reason=f"unfilled bind variable ':{nxt_t.value}'",
                statement=stripped,
                title=name_query(stripped, is_skipped=True),
                expectation=expectation,
                section_heading=section_heading,
            )
        if cur_t.kind == "SYMBOL" and cur_t.value == "&" and nxt_t.kind == "WORD":
            return GuardDecision(
                allowed=False,
                reason=f"unfilled substitution variable '&{nxt_t.value}'",
                statement=stripped,
                title=name_query(stripped, is_skipped=True),
                expectation=expectation,
                section_heading=section_heading,
            )

    # Balanced parentheses check (fail-closed on malformed syntax)
    depth = 0
    for tok in code_tokens:
        if tok.kind == "SYMBOL" and tok.value == "(":
            depth += 1
        elif tok.kind == "SYMBOL" and tok.value == ")":
            depth -= 1
            if depth < 0:
                return GuardDecision(
                    allowed=False,
                    reason="unbalanced parentheses",
                    statement=stripped,
                    title=name_query(stripped, is_skipped=True),
                    expectation=expectation,
                    section_heading=section_heading,
                )
    if depth != 0:
        return GuardDecision(
            allowed=False,
            reason="unbalanced parentheses",
            statement=stripped,
            title=name_query(stripped, is_skipped=True),
            expectation=expectation,
            section_heading=section_heading,
        )

    # Verify WITH actually leads to a SELECT (and refuses WITH FUNCTION / WITH PROCEDURE)
    if first.upper == "WITH":
        if len(code_tokens) > 1 and code_tokens[1].upper in ("FUNCTION", "PROCEDURE"):
            return GuardDecision(
                allowed=False,
                reason=f"procedural block 'WITH {code_tokens[1].upper}' is refused",
                statement=stripped,
                title=name_query(stripped, is_skipped=True),
                expectation=expectation,
                section_heading=section_heading,
            )
        if not any(t.kind == "WORD" and t.upper == "SELECT" for t in code_tokens):
            return GuardDecision(
                allowed=False,
                reason="WITH clause does not contain a SELECT query",
                statement=stripped,
                title=name_query(stripped, is_skipped=True),
                expectation=expectation,
                section_heading=section_heading,
            )

    allowed_fns = allowed_functions if allowed_functions is not None else DEFAULT_ALLOWED_FUNCTIONS
    prod_schemas_lower = {s.strip().lower() for s in prod_only_schemas if s.strip()}

    # Inspect every code token for forbidden keywords, locks, sequences, DB links, and functions
    n = len(code_tokens)
    for idx, tok in enumerate(code_tokens):
        # Database link (@remote_db)
        if tok.kind == "SYMBOL" and tok.value == "@":
            return GuardDecision(
                allowed=False,
                reason="database link ('@') is refused",
                statement=stripped,
                title=name_query(stripped, is_skipped=True),
                expectation=expectation,
                section_heading=section_heading,
            )

        if tok.kind == "WORD":
            up = tok.upper
            # Forbidden keywords anywhere in code tokens
            if up in FORBIDDEN_KEYWORDS:
                return GuardDecision(
                    allowed=False,
                    reason=f"forbidden SQL keyword '{up}'",
                    statement=stripped,
                    title=name_query(stripped, is_skipped=True),
                    expectation=expectation,
                    section_heading=section_heading,
                )

            # SELECT ... INTO writes to a variable or table
            if up == "INTO":
                return GuardDecision(
                    allowed=False,
                    reason="SELECT INTO is refused",
                    statement=stripped,
                    title=name_query(stripped, is_skipped=True),
                    expectation=expectation,
                    section_heading=section_heading,
                )

            # Procedural declaration inside WITH
            if up == "FUNCTION" and idx > 0 and code_tokens[idx - 1].upper == "WITH":
                return GuardDecision(
                    allowed=False,
                    reason="procedural WITH FUNCTION is refused",
                    statement=stripped,
                    title=name_query(stripped, is_skipped=True),
                    expectation=expectation,
                    section_heading=section_heading,
                )

            # Row locks: FOR UPDATE / FOR SHARE / FOR NO KEY UPDATE / FOR KEY SHARE
            if up == "FOR" and idx + 1 < n and code_tokens[idx + 1].upper in ("UPDATE", "SHARE", "NO", "KEY"):
                return GuardDecision(
                    allowed=False,
                    reason="row-locking FOR UPDATE/SHARE clause is refused",
                    statement=stripped,
                    title=name_query(stripped, is_skipped=True),
                    expectation=expectation,
                    section_heading=section_heading,
                )

            # Sequence advances: NEXTVAL / CURRVAL
            if up in ("NEXTVAL", "CURRVAL"):
                return GuardDecision(
                    allowed=False,
                    reason=f"sequence operation '{up}' is refused",
                    statement=stripped,
                    title=name_query(stripped, is_skipped=True),
                    expectation=expectation,
                    section_heading=section_heading,
                )

            # Function call check: WORD followed by '('
            if idx + 1 < n and code_tokens[idx + 1].kind == "SYMBOL" and code_tokens[idx + 1].value == "(":
                # Qualified call (schema.func(...) or pkg.func(...)) is always refused
                # because user/package functions can execute autonomous transactions.
                if idx > 0 and code_tokens[idx - 1].kind == "SYMBOL" and code_tokens[idx - 1].value == ".":
                    return GuardDecision(
                        allowed=False,
                        reason=f"qualified/user function call '.{tok.value}()' is refused",
                        statement=stripped,
                        title=name_query(stripped, is_skipped=True),
                        expectation=expectation,
                        section_heading=section_heading,
                    )
                # CTE definitions: WITH cte_name(col1, col2) AS (...) are column lists, not function calls
                is_cte_col_list = (
                    idx > 0
                    and code_tokens[idx - 1].upper in ("WITH", "RECURSIVE", ",")
                )
                if not is_cte_col_list and up not in _SQL_PAREN_KEYWORDS and up not in allowed_fns:
                    return GuardDecision(
                        allowed=False,
                        reason=f"function '{tok.value}()' is not on the read-only allowlist",
                        statement=stripped,
                        title=name_query(stripped, is_skipped=True),
                        expectation=expectation,
                        section_heading=section_heading,
                    )

    tables = extract_tables(code_tokens)

    # Reject references to configured production-only schemas
    if prod_schemas_lower:
        for tbl in tables:
            if "." in tbl:
                schema = tbl.split(".", 1)[0].strip().lower()
                if schema in prod_schemas_lower:
                    return GuardDecision(
                        allowed=False,
                        reason=f"references production-only schema '{schema}'",
                        statement=stripped,
                        title=name_query(stripped, is_skipped=True),
                        tables=tables,
                        expectation=expectation,
                        section_heading=section_heading,
                    )

    title = name_query(
        stripped,
        comment_block,
        section_heading=section_heading,
        tables=tables,
        expectation=expectation,
        is_skipped=False,
    )
    return GuardDecision(
        allowed=True,
        reason="allowed read-only SELECT",
        statement=stripped,
        title=title,
        tables=tables,
        expectation=expectation,
        section_heading=section_heading,
    )


def _split_top_level_blocks(script: str) -> List[Tuple[str, str, bool]]:
    """Split a SQL script into ``(comment_block, statement_sql, blank_line_gap_before_stmt)``.

    Also tracks banner comments separated by blank lines so section headings
    can govern multiple following queries.
    """
    results: List[Tuple[str, str, bool]] = []
    n = len(script)
    i = 0

    pending_comments: List[str] = []
    stmt_chars: List[str] = []
    in_stmt = False
    saw_blank_after_comment = False

    while i < n:
        ch = script[i]

        # Track blank lines when between comments and statements
        if not in_stmt and ch == "\n":
            # Check if next non-space-on-line is another newline
            j = i + 1
            while j < n and script[j] in (" ", "\t", "\r"):
                j += 1
            if j < n and script[j] == "\n":
                if pending_comments:
                    saw_blank_after_comment = True
            i += 1
            continue

        if not in_stmt and ch.isspace():
            i += 1
            continue

        # Line comment
        if ch == "-" and i + 1 < n and script[i + 1] == "-":
            end = script.find("\n", i + 2)
            if end == -1:
                end = n
            comment = script[i:end]
            if in_stmt:
                stmt_chars.append(comment)
            else:
                if saw_blank_after_comment and pending_comments:
                    # Emit standalone banner comment block so caller can update section state
                    results.append(("\n".join(pending_comments), "", True))
                    pending_comments = []
                    saw_blank_after_comment = False
                pending_comments.append(comment)
            i = end
            continue

        # Block comment
        if ch == "/" and i + 1 < n and script[i + 1] == "*":
            end = script.find("*/", i + 2)
            if end == -1:
                # Unterminated block comment — attach to statement so guard fails closed
                stmt_chars.append(script[i:])
                in_stmt = True
                i = n
                continue
            comment = script[i : end + 2]
            if in_stmt:
                stmt_chars.append(comment)
            else:
                if saw_blank_after_comment and pending_comments:
                    results.append(("\n".join(pending_comments), "", True))
                    pending_comments = []
                    saw_blank_after_comment = False
                pending_comments.append(comment)
            i = end + 2
            continue

        # Alternative quoting q'[...]' inside statement
        if ch in ("q", "Q") and i + 2 < n and script[i + 1] == "'":
            in_stmt = True
            opener = script[i + 2]
            closer = _closing_q_delimiter(opener)
            end = script.find(f"{closer}'", i + 3)
            if end == -1:
                stmt_chars.append(script[i:])
                i = n
            else:
                stmt_chars.append(script[i : end + 2])
                i = end + 2
            continue

        # Dollar-quoted string $$...$$
        if ch == "$" and i + 1 < n and script[i + 1] == "$":
            in_stmt = True
            end = script.find("$$", i + 2)
            if end == -1:
                stmt_chars.append(script[i:])
                i = n
            else:
                stmt_chars.append(script[i : end + 2])
                i = end + 2
            continue

        # Single-quoted string
        if ch == "'":
            in_stmt = True
            j = i + 1
            while j < n:
                if script[j] == "'":
                    if j + 1 < n and script[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            stmt_chars.append(script[i:j])
            i = j
            continue

        # Double-quoted identifier
        if ch == '"':
            in_stmt = True
            j = i + 1
            while j < n:
                if script[j] == '"':
                    if j + 1 < n and script[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            stmt_chars.append(script[i:j])
            i = j
            continue

        # Statement terminator
        if ch == ";":
            if in_stmt:
                stmt_sql = "".join(stmt_chars).strip()
                results.append(("\n".join(pending_comments), stmt_sql, saw_blank_after_comment))
                pending_comments = []
                stmt_chars = []
                in_stmt = False
                saw_blank_after_comment = False
            i += 1
            continue

        in_stmt = True
        stmt_chars.append(ch)
        i += 1

    if in_stmt and "".join(stmt_chars).strip():
        results.append(("\n".join(pending_comments), "".join(stmt_chars).strip(), saw_blank_after_comment))
    elif pending_comments:
        results.append(("\n".join(pending_comments), "", saw_blank_after_comment))

    return results


def _is_rollback_validation_heading(comment_text: str) -> bool:
    if not comment_text:
        return False
    if _ROLLBACK_BASELINE_RE.search(comment_text):
        return False
    return bool(_ROLLBACK_VALIDATION_RE.search(comment_text))


def _extract_heading_label(comment_text: str) -> str:
    lines = _clean_comment_lines(comment_text)
    return lines[0] if lines else ""


def inspect_sql_script(
    script: str,
    *,
    allowed_functions: Optional[FrozenSet[str]] = None,
    prod_only_schemas: Sequence[str] = (),
) -> List[GuardDecision]:
    """Parse an entire SQL artifact and return an ordered GuardDecision per statement."""
    decisions: List[GuardDecision] = []
    current_section = ""
    in_rollback_validation = False

    for comment_block, stmt_sql, had_blank_gap in _split_top_level_blocks(script):
        if comment_block:
            if _is_rollback_validation_heading(comment_block):
                in_rollback_validation = True
                current_section = _extract_heading_label(comment_block)
            else:
                # Any new comment block ends a rollback-validation section (fail-safe early exit)
                if in_rollback_validation:
                    in_rollback_validation = False
                if had_blank_gap or not stmt_sql:
                    label = _extract_heading_label(comment_block)
                    if label and not _EXPECTATION_LINE_RE.match(label):
                        current_section = label

        if not stmt_sql:
            continue

        # Attached comment belongs to this query unless separated by a blank banner line
        query_comment = "" if had_blank_gap else comment_block
        decision = evaluate_statement(
            stmt_sql,
            comment_block=query_comment,
            section_heading=current_section,
            allowed_functions=allowed_functions,
            prod_only_schemas=prod_only_schemas,
            in_rollback_validation_section=in_rollback_validation,
        )
        decisions.append(decision)

        # Any mutating statement ends a rollback-validation section safely
        if not decision.allowed and not in_rollback_validation:
            pass
        elif not decision.allowed and in_rollback_validation:
            # Check if the statement itself is a write/DDL statement; if so end the section
            toks, err = tokenize_sql(stmt_sql)
            code = [t for t in toks if t.kind != "COMMENT"] if not err else []
            if code and code[0].upper in FORBIDDEN_KEYWORDS:
                in_rollback_validation = False

    return decisions
