# Writing a Read-Only Database Adapter

The bot stays standard-library only and holds no database drivers or credentials. When validation runs, the bot invokes `peer_review_bot.validation.runner` in a separate subprocess using `VALIDATION_PYTHON` (the Python interpreter where your database driver is installed) and loads the adapter specified by `VALIDATION_ADAPTER`.

## The `DatabaseAdapter` Contract

Implement two methods on a class accepting `dsn: str = ""`:

```python
class MyDatabaseAdapter:
    def __init__(self, dsn: str = "") -> None:
        self.dsn = dsn

    def read_only_statement(self) -> str:
        # Executed before every query; if it fails, the query is not run.
        return "SET TRANSACTION READ ONLY"

    def connect(self, target: str):
        # `target` is always the constant "nonprod".
        # Return a DB-API 2.0 connection supporting cursor(), rollback(), close().
        # Use a read-only database account whenever your database offers one.
        ...
```

Point `config.env` at your adapter:

```env
VALIDATION_ENABLED=true
VALIDATION_PYTHON=/path/to/venv/bin/python
VALIDATION_ADAPTER=my_adapters.nonprod_db:MyDatabaseAdapter
VALIDATION_DSN=nonprod-readonly-alias
```

## Built-In Examples & Test Fake

- **`peer_review_bot.validation.database:SqliteReadOnlyAdapter`** — Working stdlib example opening a local SQLite database with URI `mode=ro` and `PRAGMA query_only = ON`.
- **`peer_review_bot.validation.database:FakeDatabaseAdapter`** — Used across the unit test suite; records every executed statement, verifies `target == "nonprod"`, verifies `rollback()`, and raises `RuntimeError` if `commit()` is ever called.

## Extending Allowed SQL Functions

If your SQL dialect has additional side-effect-free built-in functions, point `VALIDATION_FUNCTIONS_FILE` at a JSON file containing a list of function names:

```json
["SYS_CONTEXT", "TO_CLOB", "REGEXP_COUNT"]
```

Never add user-defined or package functions that could execute autonomous transactions.
