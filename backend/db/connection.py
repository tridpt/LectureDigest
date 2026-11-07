"""
Database connection layer — dual-mode SQLite/PostgreSQL.
Provides get_db() which returns a connection wrapper supporting both backends.
"""
import sqlite3
import os
import logging

logger = logging.getLogger("database")

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
USE_POSTGRES = DATABASE_URL.startswith("postgresql://") or DATABASE_URL.startswith("postgres://")

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "lecturedb.sqlite3")


# ══════════════════════════════════════════
# DUAL-MODE CONNECTION WRAPPER
# ══════════════════════════════════════════

if USE_POSTGRES:
    import psycopg2
    import psycopg2.extras
    import psycopg2.pool

    # Use a connection pool to avoid exhausting Supabase connection limit.
    # Build with a clear, actionable error if the DATABASE_URL is wrong, instead
    # of crashing the whole app with a raw psycopg2 traceback at import time.
    try:
        _pg_pool = psycopg2.pool.SimpleConnectionPool(2, 20, DATABASE_URL, connect_timeout=10)
        logger.info("PostgreSQL connection pool initialized")
    except Exception as _pg_err:
        try:
            # Extract host for the hint without leaking the password
            _safe_host = DATABASE_URL.split("@")[-1].split("/")[0]
        except Exception:
            _safe_host = "(unparseable)"
        logger.error("=" * 70)
        logger.error("Could not connect to PostgreSQL at %s", _safe_host)
        logger.error("   psycopg2 error: %s", _pg_err)
        logger.error("   Check your DATABASE_URL environment variable:")
        logger.error("   - Supabase: use the 'Connection pooling' string (Transaction mode),")
        logger.error("     host like aws-0-<region>.pooler.supabase.com, user 'postgres.<project-ref>'")
        logger.error("   - Make sure the project isn't paused and the password is correct")
        logger.error("   - URL-encode special characters in the password (@ : / etc.)")
        logger.error("=" * 70)
        raise RuntimeError(
            f"Failed to connect to PostgreSQL ({_safe_host}). "
            f"Check the DATABASE_URL env var. Original error: {_pg_err}"
        ) from _pg_err

    _UPSERT_CONFLICT_KEYS = {
        "password_reset_tokens": ("token",),
        "blocked_emails": ("email",),
        "analysis_cache": ("cache_key",),
        "history": ("entry_id",),
        "shared_notes": ("share_id",),
        "user_kv_store": ("user_id", "data_key"),
        "chat_room_bans": ("room_id", "user_id"),
        "chat_room_mutes": ("room_id", "user_id"),
        "room_videos": ("room_id", "video_id"),
    }

    def _rewrite_insert_or_replace(sql: str) -> str:
        import re as _re
        sql_out = _re.sub(r"INSERT\s+OR\s+REPLACE\s+INTO", "INSERT INTO", sql, flags=_re.IGNORECASE)
        if "ON CONFLICT" in sql_out.upper():
            return sql_out
        m = _re.search(r"INSERT\s+INTO\s+(\w+)\s*\(([^)]+)\)", sql_out, flags=_re.IGNORECASE)
        if not m:
            return sql_out
        table = m.group(1).strip().lower()
        cols = [c.strip() for c in m.group(2).split(",") if c.strip()]
        pk_cols = _UPSERT_CONFLICT_KEYS.get(table, (cols[0],) if cols else ())
        if not pk_cols:
            return sql_out
        update_cols = [c for c in cols if c.lower() not in {k.lower() for k in pk_cols}]
        base_sql = sql_out.rstrip().rstrip(";")
        if update_cols:
            set_clause = ", ".join(f"{c} = EXCLUDED.{c}" for c in update_cols)
            return f"{base_sql} ON CONFLICT ({', '.join(pk_cols)}) DO UPDATE SET {set_clause}"
        return f"{base_sql} ON CONFLICT ({', '.join(pk_cols)}) DO NOTHING"

    class PgCursorWrapper:
        """Wraps a psycopg2 cursor to behave like sqlite3 cursor (dict access on rows)."""
        def __init__(self, cursor):
            self._cur = cursor
            self.lastrowid = None
            self.rowcount = 0

        def execute(self, sql, params=None):
            # Convert ? to %s
            sql = sql.replace("?", "%s")
            # Convert SQLite-specific INSERT syntax
            if "INSERT OR REPLACE INTO" in sql.upper():
                sql = _rewrite_insert_or_replace(sql)
            if "INSERT OR IGNORE INTO" in sql:
                sql = sql.replace("INSERT OR IGNORE INTO", "INSERT INTO")
                if "ON CONFLICT" not in sql:
                    sql = sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
            try:
                self._cur.execute(sql, params or ())
            except Exception as e:
                # Rollback to clear aborted transaction state
                try:
                    self._cur.connection.rollback()
                except Exception:
                    pass
                raise e
            self.lastrowid = None
            self.rowcount = self._cur.rowcount
            # Get lastrowid for INSERT statements
            if sql.strip().upper().startswith("INSERT") and self._cur.description is None:
                try:
                    # Try to get the last inserted id
                    self._cur.execute("SELECT lastval()")
                    row = self._cur.fetchone()
                    if row:
                        self.lastrowid = list(row.values())[0] if isinstance(row, dict) else row[0]
                except Exception:
                    pass
            return self

        def fetchone(self):
            return self._cur.fetchone()

        def fetchall(self):
            return self._cur.fetchall()

        def close(self):
            self._cur.close()

    class PgConnectionWrapper:
        """Wraps psycopg2 connection to mimic sqlite3 connection API."""
        def __init__(self):
            self._conn = _pg_pool.getconn()
            self._conn.autocommit = True

        def execute(self, sql, params=None):
            cur = self._conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            wrapper = PgCursorWrapper(cur)
            wrapper.execute(sql, params)
            return wrapper

        def executescript(self, sql):
            """Execute multiple SQL statements (for table creation)."""
            sql = sql.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY")
            sql = sql.replace("AUTOINCREMENT", "")
            sql = sql.replace("INSERT OR IGNORE INTO", "INSERT INTO")
            sql = sql.replace("INSERT OR REPLACE INTO", "INSERT INTO")
            import re
            sql = re.sub(r'PRAGMA\s+[^;]+;?', '', sql)
            statements = [s.strip() for s in sql.split(';') if s.strip()]
            for stmt in statements:
                try:
                    cur = self._conn.cursor()
                    cur.execute(stmt)
                    cur.close()
                except Exception as e:
                    logger.warning("executescript FAILED: %s | SQL: %s", str(e)[:80], stmt[:60])

        def commit(self):
            pass  # autocommit mode

        def rollback(self):
            pass  # autocommit mode

        def close(self):
            try:
                _pg_pool.putconn(self._conn)
                self._conn = None
            except Exception as e:
                logger.debug("PG close error: %s", e)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            self.close()
            return False

        def __del__(self):
            if self._conn is not None:
                try:
                    _pg_pool.putconn(self._conn)
                    self._conn = None
                except Exception as e:
                    logger.debug("PG __del__ cleanup error: %s", e)

    def get_db():
        """Get a PostgreSQL connection wrapped to behave like sqlite3."""
        return PgConnectionWrapper()

else:
    class _SqliteConnectionWrapper:
        """Wraps sqlite3 connection to support context manager protocol."""
        def __init__(self):
            self._conn = sqlite3.connect(DB_PATH, timeout=10)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=10000")

        def execute(self, sql, params=None):
            if params:
                return self._conn.execute(sql, params)
            return self._conn.execute(sql)

        def executescript(self, sql):
            return self._conn.executescript(sql)

        def commit(self):
            return self._conn.commit()

        def rollback(self):
            return self._conn.rollback()

        def close(self):
            self._conn.close()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            if exc_type:
                self._conn.rollback()
            self._conn.close()
            return False

        def __del__(self):
            # Safety net: ensure the underlying SQLite handle is released even if
            # a caller forgot to close() (mirrors PgConnectionWrapper.__del__).
            try:
                self._conn.close()
            except Exception:
                pass

    def get_db():
        """Get a SQLite connection with row_factory. Supports context manager."""
        return _SqliteConnectionWrapper()
