"""Pluggable read-only Database adapter interface, SQLite example, and test fake."""

from __future__ import annotations

import importlib
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple


class ReadOnlyCursor(Protocol):
    description: Any

    def execute(self, sql: str) -> Any: ...
    def fetchmany(self, size: int) -> Sequence[Sequence[Any]]: ...
    def close(self) -> None: ...


class ReadOnlyConnection(Protocol):
    def cursor(self) -> ReadOnlyCursor: ...
    def rollback(self) -> None: ...
    def close(self) -> None: ...


class DatabaseAdapter(Protocol):
    """Minimal read-only database adapter contract."""

    def read_only_statement(self) -> str:
        """Return the SQL statement that places the session/transaction into read-only mode."""

    def connect(self, target: str) -> ReadOnlyConnection:
        """Open a connection to the fixed non-production ``target``."""


class SqliteReadOnlyAdapter:
    """Stdlib example adapter opening a SQLite database strictly read-only.

    Uses SQLite URI ``mode=ro`` plus ``PRAGMA query_only = ON`` so even SQLite
    itself refuses any write attempt.
    """

    def __init__(self, dsn: str = "") -> None:
        self.dsn = dsn

    def read_only_statement(self) -> str:
        return "PRAGMA query_only = ON"

    def connect(self, target: str) -> sqlite3.Connection:
        if not self.dsn:
            raise RuntimeError("VALIDATION_DSN (path to SQLite file) is required for SqliteReadOnlyAdapter.")
        db_path = Path(self.dsn).expanduser().resolve()
        if not db_path.is_file():
            raise ConnectionError(f"Database file unreachable: {db_path}")
        uri = f"file:{db_path}?mode=ro"
        return sqlite3.connect(uri, uri=True, timeout=5.0)


class _FakeCursor:
    def __init__(self, conn: "FakeReadOnlyConnection") -> None:
        self._conn = conn
        self.description: List[Tuple[str, ...]] = []
        self._rows: List[Tuple[Any, ...]] = []

    def execute(self, sql: str) -> None:
        self._conn.executed.append(sql)
        if self._conn.fail_read_only and sql == self._conn.ro_statement:
            raise RuntimeError("Failed to enter read-only transaction")
        if sql == self._conn.ro_statement:
            self.description = []
            self._rows = []
            return
        result = self._conn.responses.get(sql)
        if result is None:
            # Fallback by normalized whitespace
            norm = " ".join(sql.split())
            for k, v in self._conn.responses.items():
                if " ".join(k.split()) == norm:
                    result = v
                    break
        if result is not None:
            cols, rows = result
            self.description = [(c,) for c in cols]
            self._rows = list(rows)
        else:
            self.description = [("affected_rows",)]
            self._rows = [(1,)]

    def fetchmany(self, size: int) -> List[Tuple[Any, ...]]:
        out = self._rows[:size]
        self._rows = self._rows[size:]
        return out

    def close(self) -> None:
        pass


class FakeReadOnlyConnection:
    """In-memory connection that records every statement and raises on commit()."""

    def __init__(
        self,
        target: str,
        responses: Optional[Dict[str, Tuple[Sequence[str], Sequence[Tuple[Any, ...]]]]] = None,
        ro_statement: str = "SET TRANSACTION READ ONLY",
        fail_read_only: bool = False,
    ) -> None:
        self.target = target
        self.responses = responses or {}
        self.ro_statement = ro_statement
        self.fail_read_only = fail_read_only
        self.executed: List[str] = []
        self.rollbacks: int = 0
        self.closed: bool = False

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def commit(self) -> None:  # pragma: no cover - must never be called
        raise RuntimeError("SAFETY VIOLATION: commit() must never be called by validation runner")

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True


class FakeDatabaseAdapter:
    """Test adapter recording every connection, target, query, and rollback."""

    def __init__(
        self,
        dsn: str = "",
        responses: Optional[Dict[str, Tuple[Sequence[str], Sequence[Tuple[Any, ...]]]]] = None,
        fail_connect: Optional[Exception] = None,
        fail_read_only: bool = False,
    ) -> None:
        self.dsn = dsn
        self.responses = responses or {}
        self.fail_connect = fail_connect
        self.fail_read_only = fail_read_only
        self.connections: List[FakeReadOnlyConnection] = []

    def read_only_statement(self) -> str:
        return "SET TRANSACTION READ ONLY"

    def connect(self, target: str) -> FakeReadOnlyConnection:
        if self.fail_connect is not None:
            raise self.fail_connect
        conn = FakeReadOnlyConnection(
            target=target,
            responses=self.responses,
            ro_statement=self.read_only_statement(),
            fail_read_only=self.fail_read_only,
        )
        self.connections.append(conn)
        return conn


def load_database_adapter(spec: str, dsn: str = "") -> DatabaseAdapter:
    """Load a DatabaseAdapter class from ``module.path:ClassName``."""
    if ":" not in spec:
        raise ValueError(f"Invalid VALIDATION_ADAPTER {spec!r}; expected 'module.path:ClassName'")
    mod_name, cls_name = spec.split(":", 1)
    module = importlib.import_module(mod_name.strip())
    cls = getattr(module, cls_name.strip())
    return cls(dsn=dsn)
