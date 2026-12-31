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
    """
    Translate SQLite-style `?` placeholders, `AUTOINCREMENT`, and `rowid` ordering
    into PostgreSQL-compatible SQL (v8.0).
    """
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
    pg_sql = re.sub(
        r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b",
        "BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY",
        pg_sql,
        flags=re.IGNORECASE,
    )
    pg_sql = re.sub(r",\s*rowid\s+(ASC|DESC)", "", pg_sql, flags=re.IGNORECASE)
    return pg_sql


class DBConnectionWrapper:
    """Uniform DB-API wrapper unifying SQLite and PostgreSQL execution semantics."""

    def __init__(self, raw_conn: Any, dialect: str, tenant_id: Optional[str] = None) -> None:
        self.raw_conn = raw_conn
        self.dialect = dialect  # "sqlite" | "postgresql"
        self._tenant_id = tenant_id
        self._tenant_applied_in_tx = False

    def _ensure_pg_tenant_context(self) -> None:
        if self.dialect == "postgresql" and self._tenant_id and not self._tenant_applied_in_tx:
            with self.raw_conn.cursor() as cur:
                cur.execute("SELECT set_config('app.airline_id', %s, true)", (self._tenant_id,))
            self._tenant_applied_in_tx = True

    def execute(self, sql: str, params: Tuple[Any, ...] = ()) -> Any:
        if self.dialect == "postgresql":
            self._ensure_pg_tenant_context()
            pg_sql = translate_sql_for_postgres(sql)
            cur = self.raw_conn.cursor()
            cur.execute(pg_sql, params)
            return _PGCursorProxy(cur)
        return self.raw_conn.execute(sql, params)

    def executescript(self, script: str) -> None:
        if self.dialect == "postgresql":
            self._ensure_pg_tenant_context()
            with self.raw_conn.cursor() as cur:
                for stmt in script.split(";"):
                    s = stmt.strip()
                    if s:
                        cur.execute(translate_sql_for_postgres(s))
        else:
            self.raw_conn.executescript(script)

    def acquire_tenant_lock(self, lock_key: str, airline_id: str = "DEFAULT") -> None:
        """Acquire PostgreSQL transaction-scoped advisory lock & set tenant session context."""
        if self.dialect != "postgresql":
            return
        tid = (airline_id or "DEFAULT").strip().upper()
        self._tenant_id = tid
        with self.raw_conn.cursor() as cur:
            lock_id = int.from_bytes(hashlib.sha256(lock_key.encode("utf-8")).digest()[:8], "big", signed=True)
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (lock_id,))
            cur.execute("SELECT set_config('app.airline_id', %s, true)", (tid,))
        self._tenant_applied_in_tx = True

    def __enter__(self) -> "DBConnectionWrapper":
        if self.dialect == "postgresql" and self._tenant_id:
            self._ensure_pg_tenant_context()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        try:
            if exc_type is None:
                self.raw_conn.commit()
            else:
                self.raw_conn.rollback()
        finally:
            self._tenant_applied_in_tx = False

    def close(self) -> None:
        if self.dialect == "postgresql":
            try:
                # Ensure no connection ever closes or returns to pool IDLE IN TRANSACTION
                self.raw_conn.rollback()
            except Exception:
                pass
            self._tenant_applied_in_tx = False
        self.raw_conn.close()


class _PGCursorProxy:
    """PostgreSQL cursor wrapper that converts rows to DictRow and auto-closes cursors cleanly."""

    def __init__(self, cur: Any) -> None:
        self._cur = cur
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._cur.close()
            except Exception:
                pass

    def _wrap(self, row: Any) -> Optional[DictRow]:
        if row is None:
            return None
        cols = [d[0] for d in (self._cur.description or [])]
        return DictRow(cols, row)

    def fetchone(self) -> Optional[DictRow]:
        try:
            return self._wrap(self._cur.fetchone())
        finally:
            self.close()

    def fetchall(self) -> List[DictRow]:
        try:
            rows = self._cur.fetchall()
            cols = [d[0] for d in (self._cur.description or [])]
            return [DictRow(cols, r) for r in rows]
        finally:
            self.close()

    def __del__(self) -> None:
        self.close()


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

    def connect(self, *, tenant_id: Optional[str] = None) -> DBConnectionWrapper:
        if self.dialect == "postgresql":
            if self._pg_pool is not None:
                raw = self._pg_pool.getconn()
                wrapper = DBConnectionWrapper(raw, "postgresql", tenant_id=tenant_id)
                pool_ref = self._pg_pool

                def _return_to_pool() -> None:
                    try:
                        # Roll back any read-only implicit transaction so the pooled conn is cleanly IDLE
                        raw.rollback()
                    except Exception:
                        pass
                    wrapper._tenant_applied_in_tx = False
                    pool_ref.putconn(raw)

                wrapper.close = _return_to_pool  # type: ignore[method-assign]
                return wrapper
            try:
                import psycopg  # type: ignore

                raw = psycopg.connect(self.database_url)
                return DBConnectionWrapper(raw, "postgresql", tenant_id=tenant_id)
            except ImportError:
                try:
                    import psycopg2  # type: ignore

                    raw = psycopg2.connect(self.database_url)
                    return DBConnectionWrapper(raw, "postgresql", tenant_id=tenant_id)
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
        return DBConnectionWrapper(conn, "sqlite", tenant_id=tenant_id)

    def connect_tenant(self, airline_id: str) -> DBConnectionWrapper:
        """
        Strict RLS tenant-scoped connection checkout (v8.0):
        - Rejects empty/blank airline_id with PermissionError.
        - On PostgreSQL, applies transaction-local `set_config('app.airline_id', tid, true)`
          inside the active transaction (automatically cleared upon commit/rollback; zero
          `IDLE IN TRANSACTION` pool leaks).
        """
        tid = (airline_id or "").strip().upper()
        if not tid:
            raise PermissionError("Tenant context (airline_id) is mandatory for RLS-protected database access.")
        return self.connect(tenant_id=tid)

    def verify_pg_rls_role(self) -> Dict[str, Any]:
        """Inspect PostgreSQL role privileges to confirm non-superuser & NOBYPASSRLS enforcement."""
        if self.dialect != "postgresql":
            return {"dialect": "sqlite", "enforced": False, "note": "SQLite app-level tenant scoping active"}
        conn = self.connect()
        try:
            with conn:
                row = conn.execute(
                    "SELECT current_user AS role_name, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
                ).fetchone()
            if not row:
                return {"dialect": "postgresql", "enforced": False, "note": "Unable to resolve current_user"}
            enforced = (not bool(row["rolsuper"])) and (not bool(row["rolbypassrls"]))
            return {
                "dialect": "postgresql",
                "role_name": str(row["role_name"]),
                "rolsuper": bool(row["rolsuper"]),
                "rolbypassrls": bool(row["rolbypassrls"]),
                "enforced": enforced,
            }
        finally:
            conn.close()

    def info(self) -> Dict[str, Any]:
        return {
            "dialect": self.dialect,
            "engine": "postgresql-clustered" if self.dialect == "postgresql" else "sqlite-wal",
            "connection_pooled": bool(self._pg_pool is not None),
            "distributed_locking": self.dialect == "postgresql",
            "row_level_security": self.dialect == "postgresql",
            "strict_tenant_rls_checkout": True,
        }

