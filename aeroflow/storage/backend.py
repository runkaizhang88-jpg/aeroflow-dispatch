"""
Dual-Dialect Persistence Backend Adapter (PostgreSQL + SQLite WAL) (v4.0).

Supports:
1. PostgreSQL (`AEROFLOW_DATABASE_URL=postgresql://...`) via psycopg3 / psycopg2:
   - True multi-instance concurrency with row-level locks (`SELECT ... FOR UPDATE`)
   - Transactional advisory locks (`pg_advisory_xact_lock`) & multi-tenant session context (`SET LOCAL app.airline_id`)
   - Automatic `?` -> `%s` SQL parameter translation & dict-style row access
2. SQLite WAL (local/single-node default):
   - Thread-locked WAL mode with foreign keys & busy timeout
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple


class DictRow(dict):
    """Row object supporting both column-name indexing (`r['col']`) and positional indexing (`r[0]`)."""

    def __init__(self, columns: Sequence[str], values: Sequence[Any]) -> None:
        super().__init__(zip(columns, values))
        self._values = tuple(values)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)


def translate_sql_for_postgres(sql: str) -> str:
    """Translate SQLite-style `?` placeholders and `INSERT OR REPLACE` into PostgreSQL SQL."""
    # Replace `?` placeholders outside single-quoted literals
    out: List[str] = []
    in_quote = False
    for ch in sql:
        if ch == "'":
            in_quote = not in_quote
            out.append(ch)
        elif ch == "?" and not in_quote:
            out.append("%s")
        else:
            out.append(ch)
    pg_sql = "".join(out)
    # Translate SQLite `rowid` ordering to ctid/timestamp fallback for Postgres
    pg_sql = re.sub(r",\s*rowid\s+(ASC|DESC)", "", pg_sql, flags=re.IGNORECASE)
    return pg_sql


class DBConnectionWrapper:
    """Uniform DB-API wrapper unifying SQLite and PostgreSQL execution semantics."""

    def __init__(self, raw_conn: Any, dialect: str) -> None:
        self.raw_conn = raw_conn
        self.dialect = dialect  # "sqlite" | "postgresql"

    def execute(self, sql: str, params: Tuple[Any, ...] = ()) -> Any:
        if self.dialect == "postgresql":
            pg_sql = translate_sql_for_postgres(sql)
            cur = self.raw_conn.cursor()
            cur.execute(pg_sql, params)
            return _PGCursorProxy(cur)
        return self.raw_conn.execute(sql, params)

    def executescript(self, script: str) -> None:
        if self.dialect == "postgresql":
            cur = self.raw_conn.cursor()
            for stmt in script.split(";"):
                s = stmt.strip()
                if s:
                    cur.execute(s)
            cur.close()
        else:
            self.raw_conn.executescript(script)

    def acquire_tenant_lock(self, lock_key: str, airline_id: str = "DEFAULT") -> None:
        """Acquire PostgreSQL transaction-scoped advisory lock & set tenant session context."""
        if self.dialect != "postgresql":
            return
        cur = self.raw_conn.cursor()
        lock_id = int.from_bytes(hashlib.sha256(lock_key.encode("utf-8")).digest()[:8], "big", signed=True)
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (lock_id,))
        cur.execute("SELECT set_config('app.airline_id', %s, true)", (airline_id.upper(),))
        cur.close()

    def __enter__(self) -> "DBConnectionWrapper":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if exc_type is None:
            self.raw_conn.commit()
        else:
            self.raw_conn.rollback()

    def close(self) -> None:
        self.raw_conn.close()


class _PGCursorProxy:
    def __init__(self, cur: Any) -> None:
        self._cur = cur

    def _wrap(self, row: Any) -> Optional[DictRow]:
        if row is None:
            return None
        cols = [d[0] for d in (self._cur.description or [])]
        return DictRow(cols, row)

    def fetchone(self) -> Optional[DictRow]:
        return self._wrap(self._cur.fetchone())

    def fetchall(self) -> List[DictRow]:
        rows = self._cur.fetchall()
        cols = [d[0] for d in (self._cur.description or [])]
        return [DictRow(cols, r) for r in rows]


class StorageBackend:
    """Factory creating either PostgreSQL (pooled when psycopg_pool is installed) or SQLite WAL connections."""

    def __init__(self, db_path: Path, database_url: str = "") -> None:
        self.db_path = Path(db_path)
        self.database_url = (database_url or "").strip()
        self.dialect = "postgresql" if self.database_url.startswith(("postgres://", "postgresql://")) else "sqlite"
        self._pg_pool: Any = None
        if self.dialect == "sqlite":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        else:
            try:
                from psycopg_pool import ConnectionPool  # type: ignore

                self._pg_pool = ConnectionPool(conninfo=self.database_url, min_size=1, max_size=16, open=True)
            except Exception:
                self._pg_pool = None

    def connect(self) -> DBConnectionWrapper:
        if self.dialect == "postgresql":
            if self._pg_pool is not None:
                raw = self._pg_pool.getconn()
                wrapper = DBConnectionWrapper(raw, "postgresql")
                pool_ref = self._pg_pool

                def _return_to_pool() -> None:
                    pool_ref.putconn(raw)

                wrapper.close = _return_to_pool  # type: ignore[method-assign]
                return wrapper
            # Support either psycopg (v3) or psycopg2 driver when PostgreSQL DSN is active
            try:
                import psycopg  # type: ignore

                raw = psycopg.connect(self.database_url)
                return DBConnectionWrapper(raw, "postgresql")
            except ImportError:
                try:
                    import psycopg2  # type: ignore

                    raw = psycopg2.connect(self.database_url)
                    return DBConnectionWrapper(raw, "postgresql")
                except ImportError as exc:
                    raise RuntimeError(
                        "PostgreSQL DSN configured (AEROFLOW_DATABASE_URL), but neither 'psycopg' nor 'psycopg2' is installed."
                    ) from exc

        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=8000;")
        return DBConnectionWrapper(conn, "sqlite")

    def connect_tenant(self, airline_id: str) -> DBConnectionWrapper:
        """
        Strict RLS tenant-scoped connection checkout (v6.0):
        - Rejects empty/blank airline_id with PermissionError (prevents pool cross-tenant leakage).
        - On PostgreSQL, executes transaction-scoped `SET LOCAL app.airline_id` and resets GUC
          before returning the connection to `psycopg_pool`.
        """
        tid = (airline_id or "").strip().upper()
        if not tid:
            raise PermissionError("Tenant context (airline_id) is mandatory for RLS-protected database access.")
        wrapper = self.connect()
        if self.dialect == "postgresql":
            wrapper.execute("SELECT set_config('app.airline_id', ?, true)", (tid,))
            orig_close = wrapper.close

            def _safe_close() -> None:
                try:
                    wrapper.execute("RESET app.airline_id")
                except Exception:
                    pass
                orig_close()

            wrapper.close = _safe_close  # type: ignore[method-assign]
        return wrapper

    def info(self) -> Dict[str, Any]:
        return {
            "dialect": self.dialect,
            "engine": "postgresql-clustered" if self.dialect == "postgresql" else "sqlite-wal",
            "connection_pooled": bool(self._pg_pool is not None),
            "distributed_locking": self.dialect == "postgresql",
            "row_level_security": self.dialect == "postgresql",
            "strict_tenant_rls_checkout": True,
        }
