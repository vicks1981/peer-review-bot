# Optional Read-Only SQL Validation

When `VALIDATION_ENABLED=true`, Peer Review Bot takes the SQL artifact produced by the reviewer, runs **only** its plain read-only queries against a fixed non-production database, and writes a scorecard + capped row tables beside the artifact as `<KEY>_results.md`.

## Five Layered Read-Only Controls

No single check is trusted on its own:

1. **Pure SQL Guard (`peer_review_bot/validation/guard.py`):** Tokenizes strings, alternative quoting (`q'[...]'`, `$$...$$`), quoted identifiers, and comments. Allows **only** a single plain `SELECT` or `WITH ... SELECT`. Refuses writes, DDL, `COMMIT`/`ROLLBACK`, procedural blocks (`BEGIN`, `DECLARE`, `WITH FUNCTION`), row locks (`FOR UPDATE`/`FOR SHARE`), sequences (`NEXTVAL`/`CURRVAL`), DB links (`@link`), JDBC/driver escapes (`{call ...}`), unknown or schema-qualified functions, unfilled template placeholders (even inside string literals), and configured production-only schemas (`VALIDATION_PROD_ONLY_SCHEMAS`). Fails closed on any parse ambiguity.
2. **Runner Re-Check (`peer_review_bot/validation/runner.py`):** Calls `evaluate_statement` again immediately before executing each query.
3. **Read-Only Transaction:** Runs the adapter's read-only statement (e.g. `SET TRANSACTION READ ONLY` or `PRAGMA query_only = ON`) first. If that fails, the query is never run.
4. **Always Rollback:** Every connection ends in `conn.rollback()`. Nothing in `runner.py` calls `commit()` (verified by an AST test).
5. **Constant Non-Prod Target:** The runner connects exclusively using the module constant `FIXED_NONPROD_TARGET = "nonprod"`. No CLI flag, config key, or environment variable can redirect it to production.

## On-Demand Preview & Execution

Preview which statements will run and which will be skipped (uses the exact same query naming function as the final report, with zero DB access):

```sh
python3 -m peer_review_bot --config ~/.peer-review-bot/config.env --validate output/PROJ-123.sql --dry-run
```

Run validation on demand on any saved artifact (including archived files in `output/Processed/`):

```sh
python3 -m peer_review_bot --config ~/.peer-review-bot/config.env --validate output/PROJ-123.sql
```

## Scorecard Verdicts & Privacy

- Verdicts per query: **`PASSED`**, **`FAILED`**, **`REVIEW`**, **`BEFORE CHANGE`**, **`NO EXPECTATION`**, or **`ERROR`**.
- Queries inside a `Rollback Validation` section are skipped automatically (nothing has been applied or rolled back at review time), while `Rollback Baseline` and `Precheck` queries still run.
- Results are written to `<KEY>_results.md` with owner-only permissions (`chmod 0600`) and archived alongside the artifact into `output/Processed/`.
- **Summary-only notifications:** Query result rows are never placed into Slack or desktop notifications—only the one-line scorecard summary is included.
- **Unreachable database behavior:** If the database is unreachable, the review and notification still go out noting validation was not run; the item stays in `unvalidated` and retries on later passes with a short follow-up summary when it succeeds.
- **Safety limits:** Controlled by `VALIDATION_ROW_CAP` (default `50`), `VALIDATION_QUERY_TIMEOUT_SECONDS` (default `15`), and `VALIDATION_FILE_TIMEOUT_SECONDS` (default `60`).
