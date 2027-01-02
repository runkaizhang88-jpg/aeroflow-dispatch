"""
Multi-Dialect Persistence Backend Adapter (PostgreSQL / Xinchuang Domestic DBs / SQLite WAL) (v10.0).

Supports:
1. PostgreSQL (`postgresql://` / `postgres://`) via psycopg3 / psycopg2:
   - True multi-instance concurrency with row-level locks (`SELECT ... FOR UPDATE`)
   - Transactional advisory locks (`pg_advisory_xact_lock`) & multi-tenant session context
     (`set_config('app.airline_id', ..., true)` + `set_config('app.current_tenant', ..., true)`)
   - Automatic `?` -> `%s` SQL parameter translation & dict-style row access
2. Xinchuang Domestic PG-Wire-Compatible Engines (`xinchuang_compatible=True`):
   - Huawei openGauss / GaussDB (`opengauss://` -> mapped to `postgresql://` for psycopg)
   - KingbaseES PG-Mode (`kingbase://`, `kingbase8://` -> mapped to `postgresql://` for psycopg / ksycopg2)
3. Xinchuang Dameng DM8 (`dm://`, `dm8://`):
   - Dialect detection, metadata, and offline-testable SQL translator (`translate_sql_for_dm8`)
   - Live connection via `dmPython` (raises clear actionable error when `dmPython` is not installed)
4. SQLite WAL (local/single-node default):
   - Thread-locked WAL mode with foreign keys & busy timeout
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlparse


PG_WIRE_DIALECTS = frozenset({"postgresql", "opengauss", "kingbase"})


def is_pg_wire_compatible(dialect: str) -> bool:
    """Return True if the dialect speaks the PostgreSQL wire protocol & RLS/advisory-lock semantics."""
    d = (dialect or "").strip().lower()
    if d in ("postgres", "kingbase8"):
        return True
    return d in PG_WIRE_DIALECTS


def detect_database_dialect(dsn: str) -> Dict[str, Any]:
    """
    Detect database engine dialect, Xinchuang domestic compatibility, wire protocol,
    and normalized connection DSN from a connection string.
    """
    raw = (dsn or "").strip()
    lower = raw.lower()

    if lower.startswith(("postgresql://", "postgres://", "postgresql+psycopg://", "postgresql+psycopg2://")):
        scheme = lower.split("://", 1)[0]
        remainder = raw.split("://", 1)[1]
        normalized = f"postgresql://{remainder}"
        return {
            "dialect": "postgresql",
            "scheme": scheme,
            "engine": "postgresql-clustered",
            "vendor": "PostgreSQL",
            "wire_protocol": "postgresql",
            "pg_wire_compatible": True,
            "xinchuang_compatible": False,
            "driver_candidates": ["psycopg", "psycopg2"],
            "normalized_dsn": normalized,
            "pg_dsn": normalized,
            "supports_rls": True,
            "supports_advisory_lock": True,
            "supports_partitioning": True,
        }

    if lower.startswith("opengauss://"):
        remainder = raw.split("://", 1)[1]
        normalized = f"postgresql://{remainder}"
        return {
            "dialect": "opengauss",
            "scheme": "opengauss",
            "engine": "opengauss-xinchuang",
            "vendor": "Huawei openGauss (PG-Wire)",
            "wire_protocol": "postgresql",
            "pg_wire_compatible": True,
            "xinchuang_compatible": True,
            "driver_candidates": ["psycopg", "psycopg2"],
            "normalized_dsn": normalized,
            "pg_dsn": normalized,
            "supports_rls": True,
            "supports_advisory_lock": True,
            "supports_partitioning": True,
        }

    if lower.startswith(("kingbase://", "kingbase8://")):
        scheme = lower.split("://", 1)[0]
        remainder = raw.split("://", 1)[1]
        normalized = f"postgresql://{remainder}"
        return {
            "dialect": "kingbase",
            "scheme": scheme,
            "engine": "kingbasees-xinchuang",
            "vendor": "KingbaseES (PG-Mode)",
            "wire_protocol": "postgresql",
            "pg_wire_compatible": True,
            "xinchuang_compatible": True,
            "driver_candidates": ["psycopg", "psycopg2", "ksycopg2"],
            "normalized_dsn": normalized,
            "pg_dsn": normalized,
            "supports_rls": True,
            "supports_advisory_lock": True,
            "supports_partitioning": True,
        }

    if lower.startswith(("dm://", "dm8://")):
        scheme = lower.split("://", 1)[0]
        return {
            "dialect": "dm8",
            "scheme": scheme,
            "engine": "dameng-dm8-xinchuang",
            "vendor": "Dameng DM8",
            "wire_protocol": "dm8",
            "pg_wire_compatible": False,
            "xinchuang_compatible": True,
            "driver_candidates": ["dmPython"],
            "normalized_dsn": raw,
            "pg_dsn": None,
            "supports_rls": False,
            "rls_mechanism": "DM8_VPD_OR_APP_TENANT",
            "supports_advisory_lock": False,
            "supports_partitioning": True,
        }

    scheme = "sqlite" if lower.startswith("sqlite://") else ""
    return {
        "dialect": "sqlite",
        "scheme": scheme,
        "engine": "sqlite-wal",
        "vendor": "SQLite",
        "wire_protocol": "sqlite3",
        "pg_wire_compatible": False,
        "xinchuang_compatible": False,
        "driver_candidates": ["sqlite3"],
        "normalized_dsn": raw,
        "pg_dsn": None,
        "supports_rls": False,
        "supports_advisory_lock": False,
        "supports_partitioning": False,
    }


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
    into PostgreSQL / openGauss / KingbaseES PG-mode compatible SQL (v8.0/v10.0).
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


def translate_sql_for_dm8(sql: str) -> str:
    """
    Translate SQLite-style DDL/DML into Dameng DM8 (`dmPython` DB-API) compatible SQL (v10.0).

    - Preserves `?` qmark parameter placeholders (natively supported by `dmPython`)
    - Maps `INTEGER PRIMARY KEY AUTOINCREMENT` -> `BIGINT IDENTITY(1, 1) PRIMARY KEY`
    - Maps unconstrained `TEXT PRIMARY KEY` -> `VARCHAR(128) PRIMARY KEY` (DM8 forbids CLOB/TEXT PKs)
    - Strips SQLite-specific `, rowid ASC|DESC` ordering clauses
    - Maps `BOOLEAN` -> `BIT` where applicable
    """
    dm_sql = re.sub(
        r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b",
        "BIGINT IDENTITY(1, 1) PRIMARY KEY",
        sql,
        flags=re.IGNORECASE,
    )
    dm_sql = re.sub(
        r"\bTEXT\s+PRIMARY\s+KEY\b",
        "VARCHAR(128) PRIMARY KEY",
        dm_sql,
        flags=re.IGNORECASE,
    )
    dm_sql = re.sub(r",\s*rowid\s+(ASC|DESC)", "", dm_sql, flags=re.IGNORECASE)
    dm_sql = re.sub(r"\bBOOLEAN\b", "BIT", dm_sql, flags=re.IGNORECASE)
    return dm_sql


def translate_sql(sql: str, dialect: str) -> str:
    """Dispatch SQL translation according to target database dialect."""
    if is_pg_wire_compatible(dialect):
        return translate_sql_for_postgres(sql)
    if (dialect or "").strip().lower() in ("dm8", "dm"):
        return translate_sql_for_dm8(sql)
    return sql


class DBConnectionWrapper:
    """Uniform DB-API wrapper unifying SQLite, PostgreSQL/openGauss/KingbaseES, and Dameng DM8 semantics."""

    def __init__(self, raw_conn: Any, dialect: str, tenant_id: Optional[str] = None) -> None:
        self.raw_conn = raw_conn
        self.dialect = dialect  # "sqlite" | "postgresql" | "opengauss" | "kingbase" | "dm8"
        self.is_pg_wire = is_pg_wire_compatible(dialect)
        self._tenant_id = tenant_id
        self._tenant_applied_in_tx = False

    def _ensure_pg_tenant_context(self) -> None:
        if self.is_pg_wire and self._tenant_id and not self._tenant_applied_in_tx:
            with self.raw_conn.cursor() as cur:
                cur.execute(
                    "SELECT set_config('app.airline_id', %s, true), set_config('app.current_tenant', %s, true)",
                    (self._tenant_id, self._tenant_id),
                )
            self._tenant_applied_in_tx = True

    def execute(self, sql: str, params: Tuple[Any, ...] = ()) -> Any:
        if self.is_pg_wire:
            self._ensure_pg_tenant_context()
            pg_sql = translate_sql_for_postgres(sql)
            cur = self.raw_conn.cursor()
            cur.execute(pg_sql, params)
            return _PGCursorProxy(cur)
        if self.dialect == "dm8":
            dm_sql = translate_sql_for_dm8(sql)
            cur = self.raw_conn.cursor()
            cur.execute(dm_sql, params)
            return _PGCursorProxy(cur)
        return self.raw_conn.execute(sql, params)

    def executescript(self, script: str) -> None:
        if self.is_pg_wire:
            self._ensure_pg_tenant_context()
            with self.raw_conn.cursor() as cur:
                for stmt in script.split(";"):
                    s = stmt.strip()
                    if s:
                        cur.execute(translate_sql_for_postgres(s))
        elif self.dialect == "dm8":
            cur = self.raw_conn.cursor()
            try:
                for stmt in script.split(";"):
                    s = stmt.strip()
                    if s:
                        cur.execute(translate_sql_for_dm8(s))
            finally:
                try:
                    cur.close()
                except Exception:
                    pass
        else:
            self.raw_conn.executescript(script)

    def acquire_tenant_lock(self, lock_key: str, airline_id: str = "DEFAULT") -> None:
        """Acquire PG-wire transaction-scoped advisory lock & set tenant session context."""
        if not self.is_pg_wire:
            return
        tid = (airline_id or "DEFAULT").strip().upper()
        self._tenant_id = tid
        with self.raw_conn.cursor() as cur:
            lock_id = int.from_bytes(hashlib.sha256(lock_key.encode("utf-8")).digest()[:8], "big", signed=True)
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (lock_id,))
            cur.execute(
                "SELECT set_config('app.airline_id', %s, true), set_config('app.current_tenant', %s, true)",
                (tid, tid),
            )
        self._tenant_applied_in_tx = True

    def __enter__(self) -> "DBConnectionWrapper":
        if self.is_pg_wire and self._tenant_id:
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
        if self.is_pg_wire or self.dialect == "dm8":
            try:
                # Ensure no connection ever closes or returns to pool IDLE IN TRANSACTION
                self.raw_conn.rollback()
            except Exception:
                pass
            self._tenant_applied_in_tx = False
        self.raw_conn.close()


class _PGCursorProxy:
    """DB-API cursor wrapper that converts rows to DictRow and auto-closes cursors cleanly."""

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
        cols = [str(d[0]).lower() if isinstance(d[0], str) else d[0] for d in (self._cur.description or [])]
        return DictRow(cols, row)

    def fetchone(self) -> Optional[DictRow]:
        try:
            return self._wrap(self._cur.fetchone())
        finally:
            self.close()

    def fetchall(self) -> List[DictRow]:
        try:
            rows = self._cur.fetchall()
            cols = [str(d[0]).lower() if isinstance(d[0], str) else d[0] for d in (self._cur.description or [])]
            return [DictRow(cols, r) for r in rows]
        finally:
            self.close()

    def __del__(self) -> None:
        self.close()


class StorageBackend:
    """Factory creating PostgreSQL/openGauss/KingbaseES (pooled), Dameng DM8, or SQLite WAL connections."""

    def __init__(self, db_path: Path, database_url: str = "") -> None:
        self.db_path = Path(db_path)
        self.database_url = (database_url or "").strip()
        self.dialect_info = detect_database_dialect(self.database_url)
        self.dialect = str(self.dialect_info["dialect"])
        self.is_pg_wire = bool(self.dialect_info["pg_wire_compatible"])
        self.effective_dsn = str(self.dialect_info["normalized_dsn"])
        self._pg_pool: Any = None
        if self.dialect == "sqlite":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        elif self.is_pg_wire:
            try:
                from psycopg_pool import ConnectionPool  # type: ignore

                self._pg_pool = ConnectionPool(conninfo=self.effective_dsn, min_size=1, max_size=16, open=True)
            except Exception:
                self._pg_pool = None

    def _connect_dm8(self, *, tenant_id: Optional[str] = None) -> DBConnectionWrapper:
        try:
            import dmPython  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "Dameng DM8 DSN configured (AEROFLOW_DATABASE_URL), but the 'dmPython' driver is not installed. "
                "Install Dameng DM8 client libraries (dmdbms/bin) and 'dmPython' (pip install dmPython) "
                "before opening live DM8 connections."
            ) from exc

        parsed = urlparse(self.database_url)
        kwargs: Dict[str, Any] = {
            "user": unquote(parsed.username or "SYSDBA"),
            "password": unquote(parsed.password or ""),
            "server": parsed.hostname or "127.0.0.1",
            "port": int(parsed.port or 5236),
        }
        schema = parsed.path.lstrip("/")
        if schema:
            kwargs["schema"] = schema
        raw = dmPython.connect(**kwargs)
        return DBConnectionWrapper(raw, "dm8", tenant_id=tenant_id)

    def connect(self, *, tenant_id: Optional[str] = None) -> DBConnectionWrapper:
        if self.is_pg_wire:
            if self._pg_pool is not None:
                raw = self._pg_pool.getconn()
                wrapper = DBConnectionWrapper(raw, self.dialect, tenant_id=tenant_id)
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

                raw = psycopg.connect(self.effective_dsn)
                return DBConnectionWrapper(raw, self.dialect, tenant_id=tenant_id)
            except ImportError:
                try:
                    import psycopg2  # type: ignore

                    raw = psycopg2.connect(self.effective_dsn)
                    return DBConnectionWrapper(raw, self.dialect, tenant_id=tenant_id)
                except ImportError as exc:
                    if self.dialect == "kingbase":
                        try:
                            import ksycopg2  # type: ignore

                            raw = ksycopg2.connect(self.effective_dsn)
                            return DBConnectionWrapper(raw, self.dialect, tenant_id=tenant_id)
                        except ImportError:
                            pass
                    raise RuntimeError(
                        f"{self.dialect_info['vendor']} DSN configured (AEROFLOW_DATABASE_URL), "
                        "but neither 'psycopg' nor 'psycopg2' is installed."
                    ) from exc

        if self.dialect == "dm8":
            return self._connect_dm8(tenant_id=tenant_id)

        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=8000;")
        return DBConnectionWrapper(conn, "sqlite", tenant_id=tenant_id)

    def connect_tenant(self, airline_id: str) -> DBConnectionWrapper:
        """
        Strict RLS tenant-scoped connection checkout (v8.0/v10.0):
        - Rejects empty/blank airline_id with PermissionError.
        - On PostgreSQL / openGauss / KingbaseES, applies transaction-local
          `set_config('app.airline_id', tid, true)` and `set_config('app.current_tenant', tid, true)`
          inside the active transaction (automatically cleared upon commit/rollback; PgBouncer
          transaction-mode safe with zero `IDLE IN TRANSACTION` pool leaks).
        """
        tid = (airline_id or "").strip().upper()
        if not tid:
            raise PermissionError("Tenant context (airline_id) is mandatory for RLS-protected database access.")
        return self.connect(tenant_id=tid)

    def verify_pg_rls_role(self) -> Dict[str, Any]:
        """Inspect PG-wire role privileges to confirm non-superuser & NOBYPASSRLS enforcement."""
        if not self.is_pg_wire:
            if self.dialect == "sqlite":
                return {"dialect": "sqlite", "enforced": False, "note": "SQLite app-level tenant scoping active"}
            return {"dialect": self.dialect, "enforced": False, "note": f"{self.dialect} app-level/VPD tenant scoping active"}
        conn = self.connect()
        try:
            with conn:
                row = conn.execute(
                    "SELECT current_user AS role_name, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
                ).fetchone()
            if not row:
                return {"dialect": self.dialect, "enforced": False, "note": "Unable to resolve current_user"}
            enforced = (not bool(row["rolsuper"])) and (not bool(row["rolbypassrls"]))
            return {
                "dialect": self.dialect,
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
            "engine": self.dialect_info["engine"],
            "vendor": self.dialect_info["vendor"],
            "wire_protocol": self.dialect_info["wire_protocol"],
            "pg_wire_compatible": self.is_pg_wire,
            "xinchuang_compatible": bool(self.dialect_info["xinchuang_compatible"]),
            "connection_pooled": bool(self._pg_pool is not None),
            "distributed_locking": self.is_pg_wire,
            "row_level_security": self.is_pg_wire,
            "strict_tenant_rls_checkout": True,
        }


