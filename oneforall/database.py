"""
One For All — unified SQLite database.

Single DB file with module-prefixed tables.  WAL mode for concurrency.
All queries use parameterised statements — never interpolate user input.
"""
import json
import sqlite3
import os
import re
import threading
import datetime as _dt
import decimal as _decimal
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from config import settings

# ── Engine-portable exception types ──────────────────────────────────────────
if settings.is_postgres():
    import psycopg2
    import psycopg2.extras
    import psycopg2.pool
    import psycopg2.extensions
    IntegrityError = psycopg2.IntegrityError
    OperationalError = psycopg2.OperationalError
    # TransactionRollbackError covers DeadlockDetected + SerializationFailure.
    LockError = psycopg2.extensions.TransactionRollbackError
else:
    IntegrityError = sqlite3.IntegrityError
    OperationalError = sqlite3.OperationalError
    LockError = sqlite3.OperationalError

# LIKE operator — ILIKE on PG (case-insensitive), LIKE on SQLite (default ASCII CI)
LIKE_OP: str = "ILIKE" if settings.is_postgres() else "LIKE"

# Resolve DB path relative to this file so it never depends on CWD
_DB_PATH = str(
    (Path(__file__).parent / settings.DB_PATH).resolve()
    if not Path(settings.DB_PATH).is_absolute()
    else Path(settings.DB_PATH)
)

_pg_pool: "psycopg2.pool.ThreadedConnectionPool | None" = None
_pg_pool_lock = threading.Lock()

# Per-request tenant context. Set by tenant middleware after session validation.
# ContextVar is propagated correctly across asyncio tasks unlike thread-local.
_current_tenant: ContextVar = ContextVar("current_tenant", default=None)
_current_org_id: ContextVar = ContextVar("current_org_id", default=None)
_current_is_super: ContextVar = ContextVar("current_is_super", default=False)
_current_user_id: ContextVar = ContextVar("current_user_id", default=None)


def set_current_tenant(slug: str):
    """Set the tenant for the current async context (called by middleware)."""
    _current_tenant.set(slug)


def get_current_tenant() -> str:
    """Return the slug of the current request's tenant, or None for public schema."""
    return _current_tenant.get()


def get_current_org() -> "int | None":
    """Return the org_id bound to the current request context (None outside a request)."""
    return _current_org_id.get()


def get_current_user_id() -> "int | None":
    """The signed-in user of the current request (None in a background job): who an AI call is made for."""
    return _current_user_id.get()


def set_current_org(org_id: "int | None", is_super_admin: bool = False, user_id: "int | None" = None):
    """Set the org context for RLS enforcement in the current async context."""
    _current_org_id.set(org_id)
    _current_is_super.set(is_super_admin)
    _current_user_id.set(user_id)


def list_active_tenants() -> "list[tuple[int, str]]":
    """(org_id, slug) for every active organization -- for a background job
    that must visit every tenant's schema/RLS scope in turn (a scheduler has
    no request to inherit tenant context from; get_db() silently stays on
    the public schema and default RLS scope unless something binds it
    explicitly first). Queries with no tenant bound, which is correct here:
    the organizations registry itself always lives in the shared/public
    schema, never inside a per-tenant one."""
    db = get_db_background()
    try:
        rows = db.execute("SELECT id, slug FROM organizations WHERE status='active'").fetchall()
        return [(r["id"], r["slug"]) for r in rows]
    finally:
        db.close()


@contextmanager
def tenant_context(org_id: "int | None", slug: "str | None", is_super_admin: bool = True):
    """Bind (slug, org_id) as the current tenant context for the duration of
    the with-block, then restore whatever was bound before -- for a
    background job iterating every tenant in turn. A live request already
    gets this once per request from session middleware; this is only for
    code with no request to inherit from. is_super_admin defaults True: a
    background job acting on an org's own data is not a specific
    BU-restricted user, so it should see everything within that one org
    (the schema/org_id binding already limits it to that org; this only
    affects RLS scope *within* it). A no-op on SQLite, which never reads
    these ContextVars (see get_db())."""
    tenant_token = _current_tenant.set(slug)
    org_token = _current_org_id.set(org_id)
    super_token = _current_is_super.set(is_super_admin)
    try:
        yield
    finally:
        _current_tenant.reset(tenant_token)
        _current_org_id.reset(org_token)
        _current_is_super.reset(super_token)


def _ensure_dir():
    Path(_DB_PATH).parent.mkdir(parents=True, exist_ok=True)


def _read_pg_password() -> str:
    """Read PG password from Docker secret file, falling back to PGPASSWORD env var."""
    secret_file = os.environ.get("PGPASSWORD_FILE", "")
    if secret_file and os.path.isfile(secret_file):
        return Path(secret_file).read_text().strip()
    return os.environ.get("PGPASSWORD", "")


def _get_pg_pool() -> "psycopg2.pool.ThreadedConnectionPool":
    """Return (or lazily create) the module-level PostgreSQL connection pool."""
    global _pg_pool
    if _pg_pool is None:
        with _pg_pool_lock:
            if _pg_pool is None:
                import urllib.parse as _up
                dsn = settings.DATABASE_URL
                pw = _read_pg_password()
                if pw:
                    parts = _up.urlsplit(dsn)
                    host_port = parts.hostname + (f":{parts.port}" if parts.port else "")
                    dsn = _up.urlunsplit(parts._replace(
                        netloc=f"{parts.username}:{_up.quote(pw, safe='')}@{host_port}"
                    ))
                _pg_pool = psycopg2.pool.ThreadedConnectionPool(
                    settings.POSTGRES_POOL_MIN,
                    settings.POSTGRES_POOL_MAX,
                    dsn,
                )
    return _pg_pool


def _pg_normalise_value(v):
    """Convert PostgreSQL datetime/date/timedelta to ISO strings, matching SQLite TEXT output, and NUMERIC (Decimal)
    to int or float as SQLite returns them: AVG, ROUND and NUMERIC columns come back as Decimal from psycopg2, which
    the JSON responses cannot serialise (the ERM dashboard answered 500 on PostgreSQL)."""
    if isinstance(v, _dt.datetime):
        return v.isoformat(sep=' ')[:19]
    if isinstance(v, _dt.date):
        return v.isoformat()
    if isinstance(v, _dt.timedelta):
        return str(v)
    if isinstance(v, _decimal.Decimal):
        if not v.is_finite():
            return float(v)
        return int(v) if v.as_tuple().exponent >= 0 else float(v)
    return v


class _NormRow:
    """Wraps a psycopg2 DictRow, coercing datetime/date values to ISO strings.

    Supports both dict-style (row["col"]) and positional (row[0]) access,
    so every existing call site works without modification.
    """
    __slots__ = ('_r',)

    def __init__(self, row):
        self._r = row

    def __getitem__(self, key):
        return _pg_normalise_value(self._r[key])

    def get(self, key, default=None):
        v = self._r.get(key, default)
        return _pg_normalise_value(v)

    def keys(self):
        return self._r.keys()

    def values(self):
        return [_pg_normalise_value(v) for v in self._r.values()]

    def items(self):
        return [(k, _pg_normalise_value(v)) for k, v in self._r.items()]

    def __iter__(self):
        return iter(self._r.keys())

    def __len__(self):
        return len(self._r)

    def __contains__(self, key):
        return key in self._r

    def __repr__(self):
        return repr(dict(self.items()))


class _NormCursor:
    """Cursor wrapper that applies _NormRow to all fetched rows."""

    def __init__(self, cur):
        self._cur = cur

    def fetchone(self):
        r = self._cur.fetchone()
        return _NormRow(r) if r is not None else None

    def fetchall(self):
        return [_NormRow(r) for r in self._cur.fetchall()]

    def __iter__(self):
        for r in self._cur:
            yield _NormRow(r)

    def __getattr__(self, name):
        return getattr(self._cur, name)


def _pg_script_statements(sql: str) -> tuple[str, ...]:
    """Return executable PostgreSQL statements from a schema script.

    Full-line comments and SQLite-only PRAGMAs must be removed *before*
    splitting on semicolons.  Otherwise punctuation inside a comment can turn
    the remainder of that comment into an invalid standalone SQL statement.
    """
    executable_lines = []
    for line in sql.splitlines():
        stripped = line.strip()
        if stripped.upper().startswith("PRAGMA") or stripped.startswith("--"):
            continue
        executable_lines.append(line)
    return tuple(
        statement.strip()
        for statement in "\n".join(executable_lines).split(";")
        if statement.strip()
    )


_SAVEPOINT_STATEMENT = re.compile(
    r"^\s*(?:(SAVEPOINT)|(RELEASE)(?:\s+SAVEPOINT)?|(ROLLBACK)\s+TO(?:\s+SAVEPOINT)?)\s+(\w+)\s*;?\s*$",
    re.IGNORECASE,
)


class _PgConnWrapper:
    """Mimics the sqlite3.Connection interface over a pooled psycopg2 connection.

    Uses DictCursor so rows support both row["col"] and row[0] access,
    matching the sqlite3.Row behaviour all existing call sites rely on.
    """

    def __init__(self, pgconn):
        self._conn = pgconn
        self._savepoints: list[str] = []  # open savepoint names, innermost last

    def _is_alive(self) -> bool:
        """Check whether the pooled connection is still usable."""
        try:
            self._conn.cursor().execute("SELECT 1")
            self._conn.rollback()
            return True
        except Exception:
            return False

    def execute(self, sql: str, params=None):
        cur = self._conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
        savepoint_stmt = _SAVEPOINT_STATEMENT.match(sql) if isinstance(sql, str) else None
        # Pass None (not empty tuple) when no params so psycopg2 skips
        # its % formatter — literal LIKE '%value%' in SQL would otherwise crash.
        try:
            cur.execute(sql, params if params else None)
        except Exception:
            # PostgreSQL marks the whole transaction as aborted after any error.
            # Roll back so subsequent queries on this connection don't all fail
            # with "current transaction is aborted". Re-raise so callers still
            # see the original exception (their try/except blocks still fire).
            # Exception: inside an open savepoint the caller's ROLLBACK TO
            # SAVEPOINT recovers the transaction, and a full rollback here would
            # destroy that savepoint and every uncommitted write before it. A
            # failing savepoint statement itself is never recoverable.
            if savepoint_stmt is not None or not self._savepoints:
                self._savepoints.clear()
                try:
                    self._conn.rollback()
                except Exception:
                    pass
            raise
        if savepoint_stmt is not None:
            self._track_savepoint(savepoint_stmt)
        return _NormCursor(cur)

    def _track_savepoint(self, stmt):
        name = stmt.group(4).lower()
        if stmt.group(1):  # SAVEPOINT name
            self._savepoints.append(name)
            return
        for i in range(len(self._savepoints) - 1, -1, -1):
            if self._savepoints[i] == name:
                # RELEASE drops the named savepoint and all later ones;
                # ROLLBACK TO drops only the later ones.
                del self._savepoints[i + (1 if stmt.group(3) else 0):]
                return

    def executemany(self, sql: str, seq):
        cur = self._conn.cursor()
        cur.executemany(sql, seq)
        return cur

    def executescript(self, sql: str):
        """Execute a multi-statement DDL script, silently skipping PRAGMA lines."""
        cur = self._conn.cursor()
        for stmt in _pg_script_statements(sql):
            cur.execute(stmt)
        return cur

    def set_tenant(self, slug: str):
        """Set search_path for this connection to the tenant's schema.

        slug='public' keeps the default public schema (used by the default org
        so existing data needs no migration). Any other slug resolves to
        tenant_{slug} with public as fallback (for shared tables like users).

        This and the two RLS setters below commit straight away. PostgreSQL
        undoes a SET together with the transaction it ran in, and execute()
        rolls the whole transaction back on any error, so an uncommitted scope
        would silently revert to the pooled connection's previous one and a
        caller that caught the error would carry on in the wrong schema. Work
        already pending in the transaction is committed with them, so bind the
        scope before writing, as get_db() does.
        """
        if slug == "public":
            cur = self._conn.cursor()
            cur.execute("SET search_path TO public")
            self.commit()
            return
        safe = re.sub(r"[^a-z0-9_]", "", slug.lower())
        cur = self._conn.cursor()
        cur.execute(f"SET search_path TO tenant_{safe}, public")
        self.commit()

    def set_rls_context(self, org_id: "int | None", is_super: bool = False):
        """Set session variables used by RLS policies.

        Uses SET (session-level, not LOCAL) and commits at once, so the value
        survives both COMMIT and ROLLBACK within a single handler.
        _clear_rls_context() in close() resets them before the connection
        returns to the pool.
        """
        cur = self._conn.cursor()
        cur.execute("SET app.current_org_id = %s", (str(org_id) if org_id else '',))
        cur.execute("SET app.is_super_admin = %s", ('true' if is_super else 'false',))
        cur.execute("SET app.bypass_rls = 'false'")
        self.commit()

    def set_rls_bypass(self):
        """Grant unrestricted access to RLS-protected tables for this connection."""
        cur = self._conn.cursor()
        cur.execute("SET app.bypass_rls = 'true'")
        cur.execute("SET app.current_org_id = ''")
        cur.execute("SET app.is_super_admin = 'false'")
        self.commit()

    def _clear_rls_context(self):
        """Restore every session-level tenant/security setting.

        These are deliberately session-level (rather than SET LOCAL), so the
        reset must be committed before a pooled connection is handed to a new
        caller.  The caller owns error handling; silently swallowing a failed
        reset would return a cross-tenant-contaminated connection to the pool.
        """
        cur = self._conn.cursor()
        cur.execute("SET search_path TO public")
        cur.execute("SET app.current_org_id = ''")
        cur.execute("SET app.is_super_admin = 'false'")
        cur.execute("SET app.bypass_rls = 'false'")

    def commit(self):
        self._savepoints.clear()
        self._conn.commit()

    def rollback(self):
        self._savepoints.clear()
        self._conn.rollback()

    def close(self):
        pool = _get_pg_pool()
        self._savepoints.clear()
        try:
            # First discard the caller's open/aborted transaction. Then reset
            # all session-level tenant state in a fresh transaction and COMMIT
            # that reset. The previous order issued SETs and immediately rolled
            # them back, leaking search_path/RLS state to the next pool user.
            self._conn.rollback()
            self._clear_rls_context()
            self._conn.commit()
        except Exception:
            try:
                self._conn.rollback()
            except Exception:
                pass
            # A connection whose isolation state could not be proven clean is
            # never safe to reuse for another organization.
            pool.putconn(self._conn, close=True)
            return
        pool.putconn(self._conn)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, _exc_val, _exc_tb):
        if exc_type:
            self.rollback()
        else:
            self.commit()
        self.close()
        return False


# ── SQLite placeholder-rewriting wrapper (Phase G) ────────────────────────────
_STRLIT_RE    = re.compile(r"'(?:''|[^'])*'")   # protect SQL string literals
_PCT_S_RE     = re.compile(r"%s")
_NAMED_PCT_RE = re.compile(r"%\((\w+)\)s")


def _percent_s_to_question(sql: str) -> str:
    """Replace %s with ? and %(name)s with :name outside SQL string literals.

    All SQL strings in the codebase use %s placeholders (psycopg2-style) after
    Phase G.  This rewriter lets sqlite3 receive what it expects while keeping
    every call site engine-agnostic. Named params %(key)s (used by Sentinel's
    _generic_create) become :key for sqlite3's named-parameter support.
    """
    out, last = [], 0
    for m in _STRLIT_RE.finditer(sql):
        seg = sql[last:m.start()]
        seg = _NAMED_PCT_RE.sub(r":\1", seg)
        seg = _PCT_S_RE.sub("?", seg)
        out.append(seg)
        out.append(m.group(0))
        last = m.end()
    seg = sql[last:]
    seg = _NAMED_PCT_RE.sub(r":\1", seg)
    seg = _PCT_S_RE.sub("?", seg)
    out.append(seg)
    return "".join(out)


class _SqliteConnWrapper:
    """Wraps sqlite3.Connection to accept %s placeholders (psycopg2-style).

    After Phase G all SQL strings in the codebase use %s; this wrapper
    silently rewrites them to ? so SQLite continues to work unchanged.
    """

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def execute(self, sql: str, params=None):
        return self._conn.execute(_percent_s_to_question(sql), params or ())

    def executemany(self, sql: str, seq):
        return self._conn.executemany(_percent_s_to_question(sql), seq)

    def executescript(self, sql: str):
        return self._conn.executescript(sql)   # DDL: no placeholders

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, _exc_val, _exc_tb):
        if exc_type:
            self.rollback()
        else:
            self.commit()
        self.close()
        return False


def _pg_get_conn() -> "_PgConnWrapper":
    """Get a live PostgreSQL connection from the pool."""
    pool = _get_pg_pool()
    conn = pool.getconn()
    wrapper = _PgConnWrapper(conn)
    if not wrapper._is_alive():
        pool.putconn(conn, close=True)
        conn = pool.getconn()
        wrapper = _PgConnWrapper(conn)
    conn.autocommit = False
    return wrapper


def get_db(timeout: int = 15):
    """Return a database connection.

    PostgreSQL: returns a _PgConnWrapper from the thread-safe pool.
    SQLite: returns a _SqliteConnWrapper (rewrites %s → ? transparently).
    Waits up to `timeout` seconds for a write lock (SQLite) or raises on pool
    exhaustion (PostgreSQL) before the global lock-error handler returns a 503.
    """
    if settings.is_postgres():
        wrapper = _pg_get_conn()
        slug = _current_tenant.get()
        if slug:
            wrapper.set_tenant(slug)
        org_id = _current_org_id.get()
        is_super = bool(_current_is_super.get())
        if org_id is not None or is_super:
            wrapper.set_rls_context(org_id, is_super)
        return wrapper
    conn = sqlite3.connect(_DB_PATH, timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(f"PRAGMA busy_timeout={timeout * 1000}")
    conn.execute("PRAGMA cache_size=-64000")
    conn.execute("PRAGMA temp_store=MEMORY")
    return _SqliteConnWrapper(conn)


def get_db_background():
    """Return a short-timeout connection for background / scheduler jobs.

    Background jobs must never hold the write queue and block user requests.
    A 3-second timeout means they fail fast and log a warning instead of
    queueing behind a user write.
    """
    return get_db(timeout=3)


def get_db_bypass_rls():
    """Return a connection that bypasses all RLS policies.

    Use ONLY for:
    - Authentication (username lookup before org is known)
    - Session validation (token lookup before org is known)
    - Schema provisioning and migrations
    - Super-admin platform management tasks

    Never use for ordinary user-facing queries.
    """
    if settings.is_postgres():
        wrapper = _pg_get_conn()
        wrapper.set_rls_bypass()
        return wrapper
    return get_db()


def insert_returning_id(db, sql: str, params):
    """Engine-portable INSERT that returns the new row's id.

    SQLite: uses cursor.lastrowid, guarded by rowcount -- confirmed directly
    that sqlite3's lastrowid is *stale* (the previous successful insert's
    id, not None and not this statement's) when ON CONFLICT DO NOTHING
    suppresses the row, so lastrowid alone cannot tell a suppressed insert
    from a real one. rowcount is 0 exactly when nothing was inserted.
    PostgreSQL: appends RETURNING id and reads it back.
    Returns None when ON CONFLICT DO NOTHING suppresses the insert.
    """
    if settings.is_postgres():
        cur = db.execute(sql.rstrip(" ;") + " RETURNING id", params)
        row = cur.fetchone()
        return row["id"] if row else None
    cur = db.execute(sql, params)
    return cur.lastrowid if cur.rowcount != 0 else None


def try_acquire_scheduler_lock(db, lock_name: str, lease_seconds: int) -> bool:
    """Cross-process lease lock backed by the scheduler_locks table (PLAN-35
    T11 review fix). APScheduler's own max_instances=1 only guards one
    process's scheduler against overlapping itself; it does nothing for a
    second Uvicorn worker process running its own separate scheduler
    instance against the same database, which is exactly this
    application's production topology (scripts/deploy.py: --workers 2).

    Returns True and marks the lock held (by this call) until lease_seconds
    from now if no other holder's lease is still valid; False if another
    process's lease has not expired yet, in which case the caller must
    skip this run entirely, not wait for it.

    SQLite uses BEGIN IMMEDIATE (a whole-database write lock). PostgreSQL uses
    one INSERT .. ON CONFLICT .. DO UPDATE .. WHERE .. RETURNING statement so
    both first creation and expired-lease replacement are atomic. The table is
    explicitly public-qualified because scheduler execution has no tenant and
    pooled connections may previously have served any tenant schema.
    """
    from core.timeutils import utcnow
    now_iso = utcnow().isoformat()
    lease_until = (utcnow() + _dt.timedelta(seconds=lease_seconds)).isoformat()
    is_pg = settings.is_postgres()

    if is_pg:
        acquired = db.execute(
            "INSERT INTO public.scheduler_locks AS held (lock_name, locked_until) "
            "VALUES (%s,%s) "
            "ON CONFLICT (lock_name) DO UPDATE "
            "SET locked_until=EXCLUDED.locked_until "
            "WHERE held.locked_until < %s "
            "RETURNING lock_name",
            (lock_name, lease_until, now_iso),
        ).fetchone()
        db.commit()
        return acquired is not None

    db.execute("BEGIN IMMEDIATE")
    row = db.execute(
        "SELECT locked_until FROM scheduler_locks WHERE lock_name=%s",
        (lock_name,),
    ).fetchone()

    if row and row["locked_until"] and row["locked_until"] >= now_iso:
        db.rollback()  # release the BEGIN IMMEDIATE lock; we did not acquire it
        return False

    if row:
        db.execute(
            "UPDATE scheduler_locks SET locked_until=%s WHERE lock_name=%s",
            (lease_until, lock_name),
        )
    else:
        db.execute(
            "INSERT INTO scheduler_locks (lock_name, locked_until) VALUES (%s,%s)",
            (lock_name, lease_until),
        )
    db.commit()
    return True


# ── Engine-portable date/time SQL helpers ─────────────────────────────────────

def sql_now_offset(offset_expr: str) -> str:
    """SQL fragment for NOW() ± interval, cast to text.
    Use only for TEXT columns (e.g. last_sent TEXT).
    For TIMESTAMPTZ columns use sql_now_ts()."""
    if settings.is_postgres():
        sign, qty, unit = offset_expr[0], *offset_expr[1:].strip().split()
        return f"(NOW() {sign} INTERVAL '{qty} {unit}')::text"
    return f"datetime('now', '{offset_expr}')"


def sql_now_ts(offset_expr: str) -> str:
    """SQL fragment for NOW() ± interval returning a native timestamp.
    Use for columns that are TIMESTAMPTZ in PostgreSQL, i.e. those declared
    TEXT DEFAULT (datetime('now')) in the shared schema — _to_pg_schema
    rewrites those to TIMESTAMPTZ DEFAULT NOW()."""
    if settings.is_postgres():
        sign, qty, unit = offset_expr[0], *offset_expr[1:].strip().split()
        return f"(NOW() {sign} INTERVAL '{qty} {unit}')"
    return f"datetime('now', '{offset_expr}')"


def sql_date_offset(offset_expr: str) -> str:
    """SQL fragment for CURRENT_DATE ± interval, cast to text.
    Use only for TEXT date columns.
    For TIMESTAMPTZ or DATE columns use sql_date_ts()."""
    if settings.is_postgres():
        sign, qty, unit = offset_expr[0], *offset_expr[1:].strip().split()
        return f"(CURRENT_DATE {sign} INTERVAL '{qty} {unit}')::text"
    return f"date('now', '{offset_expr}')"


def sql_date_ts(offset_expr: str) -> str:
    """SQL fragment for CURRENT_DATE ± interval returning a native date/timestamp.
    Use for columns that are TIMESTAMPTZ or DATE in PostgreSQL."""
    if settings.is_postgres():
        sign, qty, unit = offset_expr[0], *offset_expr[1:].strip().split()
        return f"(CURRENT_DATE {sign} INTERVAL '{qty} {unit}')"
    return f"date('now', '{offset_expr}')"


def sql_current_date() -> str:
    """Current date as a text-compatible expression for TEXT date columns.

    PostgreSQL CURRENT_DATE is type 'date'; comparing it to a TEXT column
    raises 'operator does not exist: text < date'. Casting to ::text makes
    the comparison work correctly for ISO-format dates stored as TEXT.
    SQLite's date('now') already returns a text string.
    """
    if settings.is_postgres():
        return "CURRENT_DATE::text"
    return "date('now')"


def sql_current_timestamp() -> str:
    """Current datetime as a text-compatible expression for TEXT datetime columns.

    PostgreSQL NOW() is type 'timestamptz'; comparing it to a TEXT column
    raises 'operator does not exist: text < timestamptz'. Casting to ::text
    returns an ISO-format string comparable with datetime('now') values stored
    as TEXT in both SQLite and PostgreSQL.
    """
    if settings.is_postgres():
        return "NOW()::text"
    return "datetime('now')"


def sql_days_between(col1: str, col2: str) -> str:
    """SQL fragment returning the number of days between two date/timestamp cols."""
    if settings.is_postgres():
        return f"EXTRACT(EPOCH FROM ({col1}::timestamptz - {col2}::timestamptz)) / 86400"
    return f"(julianday({col1}) - julianday({col2}))"


# ─────────────────────────────────────────────────────────────────────────────
# Schema creation
# ─────────────────────────────────────────────────────────────────────────────

_SHARED_TABLES = """
-- ── Multi-tenancy: Organisations & Licences ─────────────────────────────────
-- These tables always live in the public schema.
-- Each org's module data lives in its own tenant_{slug} schema.
-- The "public" slug is special: maps to the public schema directly (default org).
CREATE TABLE IF NOT EXISTS organizations (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    slug       TEXT UNIQUE NOT NULL,
    plan       TEXT DEFAULT 'starter',
    status     TEXT DEFAULT 'active',
    created_at TEXT DEFAULT (datetime('now'))
);

-- Group oversight is a registry of explicit relationships and releases, not
-- an implicit permission to read another tenant schema. File bytes stay in
-- the source tenant's canonical evidence_items/version chain.
CREATE TABLE IF NOT EXISTS org_relationships (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_org_id INTEGER NOT NULL REFERENCES organizations(id),
    child_org_id INTEGER NOT NULL REFERENCES organizations(id),
    status TEXT NOT NULL DEFAULT 'proposed' CHECK(status IN ('proposed','active','ended')),
    purpose TEXT NOT NULL,
    child_ack_by INTEGER,
    notice_deemed_at TEXT,
    privacy_review_by INTEGER,
    legal_review_by INTEGER,
    terms_json TEXT NOT NULL DEFAULT '{}',
    effective_at TEXT,
    review_due_at TEXT,
    ended_at TEXT,
    ended_by INTEGER,
    end_reason TEXT,
    created_by INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK(parent_org_id != child_org_id)
);
CREATE INDEX IF NOT EXISTS idx_org_relationships_parent ON org_relationships(parent_org_id, status);
CREATE INDEX IF NOT EXISTS idx_org_relationships_child ON org_relationships(child_org_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS uq_org_relationships_active_child
    ON org_relationships(child_org_id) WHERE status='active';

CREATE TABLE IF NOT EXISTS group_view_grants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    relationship_id INTEGER NOT NULL REFERENCES org_relationships(id),
    source_org_id INTEGER NOT NULL REFERENCES organizations(id),
    viewer_org_id INTEGER NOT NULL REFERENCES organizations(id),
    user_id INTEGER NOT NULL,
    capability TEXT NOT NULL CHECK(capability IN ('document.view','document.download','figure.view','issue.view')),
    expires_at TEXT NOT NULL,
    review_due_at TEXT NOT NULL,
    revoked_at TEXT,
    granted_by INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_group_view_grants_actor ON group_view_grants(viewer_org_id, user_id, capability);

CREATE TABLE IF NOT EXISTS group_document_rights (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_org_id INTEGER NOT NULL REFERENCES organizations(id),
    evidence_id INTEGER NOT NULL,
    file_hash TEXT NOT NULL,
    rights_state TEXT NOT NULL CHECK(rights_state IN ('unknown','owned','licensed')),
    permit_group_view INTEGER NOT NULL DEFAULT 0,
    permit_group_download INTEGER NOT NULL DEFAULT 0,
    basis TEXT NOT NULL,
    reviewed_by INTEGER NOT NULL,
    reviewed_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(source_org_id, evidence_id, file_hash)
);

CREATE TABLE IF NOT EXISTS group_document_publications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    relationship_id INTEGER NOT NULL REFERENCES org_relationships(id),
    source_org_id INTEGER NOT NULL REFERENCES organizations(id),
    viewer_org_id INTEGER NOT NULL REFERENCES organizations(id),
    evidence_id INTEGER NOT NULL,
    version INTEGER NOT NULL,
    file_hash TEXT NOT NULL,
    title TEXT NOT NULL,
    category TEXT NOT NULL,
    classification TEXT NOT NULL,
    purpose TEXT NOT NULL,
    rights_id INTEGER NOT NULL REFERENCES group_document_rights(id),
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    approved_by INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(relationship_id, viewer_org_id, evidence_id)
);
CREATE INDEX IF NOT EXISTS idx_group_document_publications_viewer
    ON group_document_publications(viewer_org_id, relationship_id, revoked_at);

-- How each published figure was made and whether it reconciled (plan 21). Readable only by the organization that
-- published it: the parent receives the figure and the approved explanation, never the lineage.
CREATE TABLE IF NOT EXISTS group_figure_lineage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    source_org_id INTEGER NOT NULL REFERENCES organizations(id),
    measure_key TEXT NOT NULL,
    state TEXT NOT NULL,
    value REAL,
    definition_text TEXT NOT NULL DEFAULT '',
    eligibility_text TEXT NOT NULL DEFAULT '',
    denominator_text TEXT,
    window_text TEXT,
    reconciliation TEXT NOT NULL CHECK(reconciliation IN ('ok','failed')),
    reason TEXT NOT NULL DEFAULT '',
    built_at TEXT NOT NULL,
    snapshot_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_group_figure_lineage_run ON group_figure_lineage(source_org_id, run_id);

-- Frozen figures a tenant publishes about itself for its parent (plan 21). Append only: a newer snapshot replaces
-- nothing, the reader takes the latest per measure and the earlier ones stay as the trend and the audit trail.
CREATE TABLE IF NOT EXISTS group_figure_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_org_id INTEGER NOT NULL REFERENCES organizations(id),
    measure_key TEXT NOT NULL,
    module TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL CHECK(state IN ('measured','partial','not_measured','unavailable','stale')),
    value REAL,
    window_text TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}',
    method_version TEXT NOT NULL,
    as_of TEXT NOT NULL,
    publication_version INTEGER NOT NULL DEFAULT 1,
    content_hash TEXT NOT NULL,
    restates_snapshot_id INTEGER,
    restatement_reason TEXT,
    published_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_group_figure_latest ON group_figure_snapshots(source_org_id, measure_key, id);

-- A group pack (plan 21, slice 6): a manifest of snapshot ids and its hash, signed off by a second person. Once decided
-- the row cannot change (row level security on PostgreSQL).
CREATE TABLE IF NOT EXISTS group_packs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_org_id INTEGER NOT NULL REFERENCES organizations(id),
    title TEXT NOT NULL,
    period_text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'proposed' CHECK(status IN ('proposed','issued','rejected')),
    manifest_json TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    reviewed_by INTEGER,
    reviewed_at TEXT,
    review_note TEXT
);
CREATE INDEX IF NOT EXISTS idx_group_packs_parent ON group_packs(parent_org_id, id);
-- The auditor room (plan 22, C9): a named external auditor of the parent reads the listed items for a limited time.
CREATE TABLE IF NOT EXISTS group_audit_rooms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_org_id INTEGER NOT NULL REFERENCES organizations(id),
    title TEXT NOT NULL,
    auditor_user_id INTEGER NOT NULL,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'proposed' CHECK(status IN ('proposed','open','rejected','closed')),
    proposed_by INTEGER NOT NULL,
    approved_by INTEGER,
    approved_at TEXT,
    decision_reason TEXT,
    closed_by INTEGER,
    closed_at TEXT,
    close_reason TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_group_audit_rooms_parent ON group_audit_rooms(parent_org_id, status, id);
CREATE TABLE IF NOT EXISTS group_audit_room_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id INTEGER NOT NULL REFERENCES group_audit_rooms(id),
    parent_org_id INTEGER NOT NULL REFERENCES organizations(id),
    kind TEXT NOT NULL CHECK(kind IN ('pack','publication')),
    ref_id INTEGER NOT NULL,
    allow_download INTEGER NOT NULL DEFAULT 0 CHECK(allow_download IN (0,1)),
    added_by INTEGER NOT NULL,
    added_at TEXT NOT NULL,
    UNIQUE(room_id, kind, ref_id)
);
CREATE TABLE IF NOT EXISTS group_audit_room_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id INTEGER NOT NULL REFERENCES group_audit_rooms(id),
    parent_org_id INTEGER NOT NULL REFERENCES organizations(id),
    author_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('question','answer')),
    body TEXT NOT NULL,
    cites_json TEXT NOT NULL DEFAULT '[]',
    reply_to INTEGER,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS group_audit_room_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id INTEGER NOT NULL REFERENCES group_audit_rooms(id),
    parent_org_id INTEGER NOT NULL REFERENCES organizations(id),
    actor_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_group_audit_room_events_room ON group_audit_room_events(room_id, id);
-- The issue register runs a pack froze, so the daily pruning keeps them and the pack stays checkable (plan 22, C8).
CREATE TABLE IF NOT EXISTS group_pack_runs (
    pack_id INTEGER NOT NULL REFERENCES group_packs(id),
    parent_org_id INTEGER NOT NULL REFERENCES organizations(id),
    run_id INTEGER NOT NULL,
    PRIMARY KEY (pack_id, run_id)
);
-- How long a pack is kept and whether it is under legal hold. Append only: the latest row is in force. Nothing is ever
-- deleted automatically; the dates tell people what the organization decided.
CREATE TABLE IF NOT EXISTS group_pack_retention (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pack_id INTEGER NOT NULL REFERENCES group_packs(id),
    parent_org_id INTEGER NOT NULL REFERENCES organizations(id),
    retain_until TEXT NOT NULL,
    legal_hold INTEGER NOT NULL DEFAULT 0 CHECK(legal_hold IN (0,1)),
    reason TEXT NOT NULL,
    set_by INTEGER NOT NULL,
    set_at TEXT NOT NULL
);

-- The level-2 issue register (plan 21, slice 5): sanitized rows per record, from the fields the code allows.
CREATE TABLE IF NOT EXISTS group_issue_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_org_id INTEGER NOT NULL REFERENCES organizations(id),
    issue_type TEXT NOT NULL CHECK(issue_type IN ('breach','dsr','dpia','ropa','consent')),
    published_at TEXT NOT NULL,
    row_count INTEGER NOT NULL DEFAULT 0,
    truncated INTEGER NOT NULL DEFAULT 0,
    content_hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_group_issue_runs_source ON group_issue_runs(source_org_id, issue_type, id);
CREATE TABLE IF NOT EXISTS group_issue_rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES group_issue_runs(id),
    source_org_id INTEGER NOT NULL REFERENCES organizations(id),
    issue_type TEXT NOT NULL,
    ref_number TEXT NOT NULL,
    fields_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_group_issue_rows_run ON group_issue_rows(run_id, id);

-- The banded group score (plan 21, slice 4). The publication holds only what a subsidiary may see; the cohort and the
-- exact mean are parent-only; a viewer row says, per subsidiary, whether it may see the band this period.
CREATE TABLE IF NOT EXISTS group_band_publications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_org_id INTEGER NOT NULL REFERENCES organizations(id),
    period_key TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('published','withheld')),
    band INTEGER,
    scale INTEGER NOT NULL DEFAULT 3,
    trend TEXT NOT NULL DEFAULT 'new',
    computed_at TEXT NOT NULL,
    UNIQUE(parent_org_id, period_key)
);
CREATE TABLE IF NOT EXISTS group_band_internal (
    parent_org_id INTEGER NOT NULL REFERENCES organizations(id),
    period_key TEXT NOT NULL,
    cohort_hash TEXT NOT NULL,
    cohort_size INTEGER NOT NULL,
    mean_score REAL,
    PRIMARY KEY(parent_org_id, period_key)
);
CREATE TABLE IF NOT EXISTS group_band_viewers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_org_id INTEGER NOT NULL REFERENCES organizations(id),
    period_key TEXT NOT NULL,
    child_org_id INTEGER NOT NULL REFERENCES organizations(id),
    visible INTEGER NOT NULL DEFAULT 0,
    UNIQUE(parent_org_id, period_key, child_org_id)
);

-- A correction to a published figure: the source proposes, a different person approves, and approval publishes a NEW
-- snapshot that points at the original. Pending proposals are visible to the source only.
CREATE TABLE IF NOT EXISTS group_figure_restatements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_org_id INTEGER NOT NULL REFERENCES organizations(id),
    measure_key TEXT NOT NULL,
    original_snapshot_id INTEGER NOT NULL REFERENCES group_figure_snapshots(id),
    old_value REAL,
    new_value REAL NOT NULL,
    period_text TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'proposed' CHECK(status IN ('proposed','approved','rejected')),
    proposed_by INTEGER NOT NULL,
    reviewed_by INTEGER,
    review_reason TEXT,
    replacement_snapshot_id INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    reviewed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_group_figure_restatements_source ON group_figure_restatements(source_org_id, status, id);

CREATE TABLE IF NOT EXISTS group_access_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    relationship_id INTEGER NOT NULL REFERENCES org_relationships(id),
    source_org_id INTEGER NOT NULL REFERENCES organizations(id),
    viewer_org_id INTEGER NOT NULL REFERENCES organizations(id),
    publication_id INTEGER REFERENCES group_document_publications(id),
    actor_id INTEGER,
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_group_access_events_relationship ON group_access_events(relationship_id, created_at);

-- One reminder per organization, item and stage (plan 22, C2): the daily pass never repeats a nudge.
CREATE TABLE IF NOT EXISTS group_reminders_sent (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    kind TEXT NOT NULL CHECK(kind IN ('grant','request','adoption')),
    ref_id INTEGER NOT NULL,
    stage TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    UNIQUE(org_id, kind, ref_id, stage)
);

-- A requirement-led request names no hidden subsidiary file. The source's
-- internal record mapping is separate and readable only by its own tenant.
CREATE TABLE IF NOT EXISTS group_evidence_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    relationship_id INTEGER NOT NULL REFERENCES org_relationships(id),
    requester_org_id INTEGER NOT NULL REFERENCES organizations(id),
    source_org_id INTEGER NOT NULL REFERENCES organizations(id),
    requested_by INTEGER NOT NULL,
    requirement_ref TEXT NOT NULL,
    purpose TEXT NOT NULL,
    needed_by TEXT NOT NULL,
    period_start TEXT,
    period_end TEXT,
    status TEXT NOT NULL DEFAULT 'requested'
        CHECK(status IN ('requested','clarification','approved','no_proof','declined','fulfilled')),
    decision_reason TEXT,
    reviewed_by INTEGER,
    reviewed_at TEXT,
    publication_id INTEGER REFERENCES group_document_publications(id),
    fulfilled_by INTEGER,
    fulfilled_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_group_requests_source ON group_evidence_requests(source_org_id,status,id);
CREATE INDEX IF NOT EXISTS idx_group_requests_requester ON group_evidence_requests(requester_org_id,requested_by,id);

-- The requesting tenant judges the exact release against its own claim.
-- Returning proof does not edit a source-tenant review or erase its history.
CREATE TABLE IF NOT EXISTS group_request_verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id INTEGER NOT NULL REFERENCES group_evidence_requests(id),
    requester_org_id INTEGER NOT NULL REFERENCES organizations(id),
    publication_id INTEGER NOT NULL REFERENCES group_document_publications(id),
    outcome TEXT NOT NULL CHECK(outcome IN ('accepted','returned')),
    reason TEXT NOT NULL,
    reviewed_by INTEGER NOT NULL,
    reviewed_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(request_id,publication_id)
);
CREATE INDEX IF NOT EXISTS idx_group_request_verdicts_request
    ON group_request_verdicts(request_id,requester_org_id,id);

-- A subsidiary's independent decision about an exact published parent policy.
-- A new publication/version needs a new local review; it cannot inherit this one.
CREATE TABLE IF NOT EXISTS group_policy_adoptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    publication_id INTEGER NOT NULL REFERENCES group_document_publications(id),
    source_org_id INTEGER NOT NULL REFERENCES organizations(id),
    viewer_org_id INTEGER NOT NULL REFERENCES organizations(id),
    proposed_state TEXT NOT NULL CHECK(proposed_state IN
        ('adopted','adapted','exception_requested','declined')),
    state TEXT NOT NULL DEFAULT 'pending_review' CHECK(state IN
        ('pending_review','adopted','adapted','exception_requested','declined','rejected')),
    reason TEXT NOT NULL,
    local_policy_version_id INTEGER,
    effective_at TEXT,
    review_due_at TEXT NOT NULL,
    proposed_by INTEGER NOT NULL,
    proposed_at TEXT NOT NULL DEFAULT (datetime('now')),
    reviewed_by INTEGER,
    reviewed_at TEXT,
    review_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_group_policy_adoptions_viewer
    ON group_policy_adoptions(viewer_org_id,state,review_due_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_group_policy_one_pending
    ON group_policy_adoptions(publication_id) WHERE state='pending_review';

-- The subsidiary's own controls that carry out an adopted parent policy (plan 22, C5). Visible only to it.
CREATE TABLE IF NOT EXISTS group_adoption_controls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    adoption_id INTEGER NOT NULL REFERENCES group_policy_adoptions(id),
    viewer_org_id INTEGER NOT NULL REFERENCES organizations(id),
    module TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id INTEGER NOT NULL,
    linked_by INTEGER NOT NULL,
    linked_at TEXT NOT NULL,
    removed_by INTEGER,
    removed_at TEXT,
    UNIQUE(adoption_id, module, entity_type, entity_id)
);

CREATE TABLE IF NOT EXISTS group_request_mappings (
    request_id INTEGER PRIMARY KEY REFERENCES group_evidence_requests(id),
    source_org_id INTEGER NOT NULL REFERENCES organizations(id),
    module TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id INTEGER NOT NULL,
    mapped_by INTEGER NOT NULL,
    mapped_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- A parent-only coordination record. Children see only their own proof
-- requests, never a case title or another child's participation.
CREATE TABLE IF NOT EXISTS group_cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_org_id INTEGER NOT NULL REFERENCES organizations(id),
    reference TEXT NOT NULL,
    title TEXT NOT NULL,
    position TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','closed','closed_with_gaps')),
    created_by INTEGER NOT NULL,
    closed_by INTEGER,
    closed_at TEXT,
    close_reason TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(parent_org_id,reference)
);
CREATE INDEX IF NOT EXISTS idx_group_cases_parent ON group_cases(parent_org_id,status,id);
CREATE TABLE IF NOT EXISTS group_case_requests (
    case_id INTEGER NOT NULL REFERENCES group_cases(id),
    request_id INTEGER NOT NULL REFERENCES group_evidence_requests(id),
    parent_org_id INTEGER NOT NULL REFERENCES organizations(id),
    linked_by INTEGER NOT NULL,
    linked_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY(case_id,request_id),
    UNIQUE(request_id)
);
CREATE INDEX IF NOT EXISTS idx_group_case_requests_parent ON group_case_requests(parent_org_id,case_id);
CREATE TABLE IF NOT EXISTS group_case_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL REFERENCES group_cases(id),
    parent_org_id INTEGER NOT NULL REFERENCES organizations(id),
    actor_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_group_case_events_parent ON group_case_events(parent_org_id,case_id,id);

CREATE TABLE IF NOT EXISTS licenses (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id      INTEGER NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    module_keys TEXT NOT NULL DEFAULT 'aria,bcm,erm,grid,orm,sentinel',
    seats       INTEGER DEFAULT 10,
    valid_from  TEXT DEFAULT (datetime('now')),
    valid_until TEXT,
    created_at  TEXT DEFAULT (datetime('now'))
);

-- ── Users & Auth ────────────────────────────────────────────────────────────
-- PLAN-36 P09: daily counts of canonical capability states; no user content.
CREATE TABLE IF NOT EXISTS capability_state_daily (
    day TEXT NOT NULL,
    org_id INTEGER NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    area TEXT NOT NULL,
    state TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, org_id, area, state)
);

CREATE TABLE IF NOT EXISTS users (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    username            TEXT UNIQUE NOT NULL,
    email               TEXT UNIQUE NOT NULL,
    full_name           TEXT NOT NULL,
    password_hash       TEXT NOT NULL,
    is_active           INTEGER DEFAULT 1,
    must_change_password INTEGER DEFAULT 0,
    avatar_initials     TEXT,
    last_login          TEXT,
    created_at          TEXT DEFAULT (datetime('now')),
    updated_at          TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS user_roles (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role_key    TEXT NOT NULL,
    granted_by  INTEGER REFERENCES users(id),
    granted_at  TEXT DEFAULT (datetime('now')),
    UNIQUE(user_id, role_key)
);
CREATE INDEX IF NOT EXISTS idx_user_roles_user ON user_roles(user_id);
CREATE INDEX IF NOT EXISTS idx_user_roles_role ON user_roles(role_key);

CREATE TABLE IF NOT EXISTS sessions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    token       TEXT UNIQUE NOT NULL,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    ip_address  TEXT,
    user_agent  TEXT,
    created_at  TEXT DEFAULT (datetime('now')),
    expires_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_token ON sessions(token);
CREATE INDEX IF NOT EXISTS idx_sessions_user  ON sessions(user_id);

-- Self-service password reset (plans/2026-12-holistic-build-and-assurance-plan.md E1). Only a SHA-256 digest of the
-- link's token is stored, with a digest of the address it was sent to: an email change voids the link. used_at is set
-- once, by a conditional update, when the link is used or replaced.
CREATE TABLE IF NOT EXISTS password_reset_tokens (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash  TEXT UNIQUE NOT NULL,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    email_hash  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    used_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_password_reset_user ON password_reset_tokens(user_id, created_at);

-- ── Two-Factor Authentication (TOTP) ────────────────────────────────────────
CREATE TABLE IF NOT EXISTS user_mfa (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER UNIQUE NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    totp_secret   TEXT NOT NULL,
    backup_codes  TEXT NOT NULL DEFAULT '[]',
    is_enabled    INTEGER DEFAULT 0,
    enrolled_at   TEXT,
    last_used_at  TEXT,
    last_accepted_step INTEGER,
    created_at    TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_user_mfa_user ON user_mfa(user_id);

-- ── Platform Audit Log ──────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER REFERENCES users(id),
    username    TEXT,
    module      TEXT,
    action      TEXT NOT NULL,
    entity_type TEXT,
    entity_id   INTEGER,
    details     TEXT,
    ip_address  TEXT,
    created_at  TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_audit_log_module ON audit_log(module);
CREATE INDEX IF NOT EXISTS idx_audit_log_user ON audit_log(user_id);

-- ── Cross-Module Events ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS events (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type          TEXT NOT NULL,
    source_module       TEXT NOT NULL,
    source_entity_type  TEXT,
    source_entity_id    INTEGER,
    payload             TEXT,
    status              TEXT DEFAULT 'pending',
    created_by          INTEGER REFERENCES users(id),
    created_at          TEXT DEFAULT (datetime('now')),
    processed_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_status ON events(status);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(event_type);

-- One row per handler of an event, so a retry runs only the handlers that have not succeeded yet.
CREATE TABLE IF NOT EXISTS event_deliveries (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id    INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    handler     TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT,
    updated_at  TEXT DEFAULT (datetime('now')),
    UNIQUE (event_id, handler)
);

-- ── Notifications ───────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS notifications (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    module      TEXT,
    title       TEXT NOT NULL,
    message     TEXT,
    link        TEXT,
    is_read     INTEGER DEFAULT 0,
    created_at  TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_id, is_read);

-- ── Platform Settings ───────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS settings (
    key     TEXT PRIMARY KEY,
    value   TEXT,
    updated_at TEXT DEFAULT (datetime('now'))
);

-- ── AI usage (AI governance G1c) ────────────────────────────────────────────
-- One row per model call or refusal, written by core/ai_policy.py: who, which feature, which provider, how much.
-- Metadata only; a prompt and a model answer are never stored here.
CREATE TABLE IF NOT EXISTS ai_usage_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id        INTEGER,
    user_id       INTEGER,
    feature       TEXT NOT NULL,
    provider      TEXT,
    model         TEXT,
    status        TEXT NOT NULL,
    reason        TEXT,
    categories    TEXT,
    sources       TEXT,
    input_tokens  INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    duration_ms   INTEGER DEFAULT 0,
    created_at    TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ai_usage_org_created ON ai_usage_log(org_id, created_at);

-- ── Evidence Repository ────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS evidence_companies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    name TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(org_id, name)
);
CREATE INDEX IF NOT EXISTS idx_evidence_companies_org ON evidence_companies(org_id, is_active);
CREATE TABLE IF NOT EXISTS evidence_unit_company_mappings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    business_unit_id INTEGER NOT NULL,
    confirmed_company_id INTEGER REFERENCES evidence_companies(id),
    proposed_company_id INTEGER REFERENCES evidence_companies(id),
    proposed_by INTEGER,
    proposed_reason TEXT,
    reviewed_by INTEGER,
    reviewed_at TEXT,
    review_reason TEXT,
    UNIQUE(org_id, business_unit_id)
);
CREATE TABLE IF NOT EXISTS evidence_unit_company_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id INTEGER NOT NULL,
    business_unit_id INTEGER NOT NULL,
    company_id INTEGER NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('proposed','confirmed','rejected')),
    actor_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_evidence_unit_company_events ON evidence_unit_company_events(org_id,business_unit_id,id);
CREATE TABLE IF NOT EXISTS evidence_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    description     TEXT,
    file_path       TEXT,
    file_name       TEXT,
    file_size       INTEGER,
    file_hash       TEXT,
    mime_type       TEXT,
    category        TEXT DEFAULT 'general',
    tags            TEXT DEFAULT '',
    version         INTEGER DEFAULT 1,
    parent_id       INTEGER REFERENCES evidence_items(id),
    status          TEXT DEFAULT 'current',
    expiry_date     TEXT,
    uploaded_by     INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- A file staged for the batch queue (plan 22, C10): kept on the server outside the Vault until a person files it,
-- so a reload or a lost connection loses nothing. A file that fails a check is quarantined: its bytes are not kept.
CREATE TABLE IF NOT EXISTS evidence_staging (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    filing_scope TEXT NOT NULL,
    file_name TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    file_size INTEGER NOT NULL,
    file_hash TEXT NOT NULL,
    stored_name TEXT,
    status TEXT NOT NULL CHECK(status IN ('staged','quarantined','filed','discarded','expired')),
    reason TEXT,
    evidence_id INTEGER,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evidence_staging_user ON evidence_staging(org_id, user_id, status);

-- Needs attention (plan 24, CISO 01): a reviewer's record that one issue is a false positive or an accepted exception.
-- It names the exact facts it was about (fingerprint); when they change, or the expiry passes, the issue is open
-- again. Append only: the latest row for an issue is the one that counts. The source record is never changed.
CREATE TABLE IF NOT EXISTS assurance_issue_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id INTEGER NOT NULL,
    rule TEXT NOT NULL,
    source_type TEXT NOT NULL,
    source_id INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('false_positive','accepted_exception')),
    reason TEXT NOT NULL,
    expires_on TEXT,
    reviewed_by INTEGER NOT NULL,
    reviewed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_assurance_issue_reviews ON assurance_issue_reviews(org_id, rule, source_type, source_id);

CREATE TABLE IF NOT EXISTS evidence_links (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    evidence_id     INTEGER NOT NULL REFERENCES evidence_items(id) ON DELETE CASCADE,
    module          TEXT NOT NULL,
    entity_type     TEXT NOT NULL,
    entity_id       INTEGER NOT NULL,
    linked_by       INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_evidence_links_evidence ON evidence_links(evidence_id);
CREATE INDEX IF NOT EXISTS idx_evidence_links_entity ON evidence_links(module, entity_type, entity_id);
CREATE TABLE IF NOT EXISTS evidence_company_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id INTEGER NOT NULL,
    evidence_id INTEGER NOT NULL,
    company_id INTEGER REFERENCES evidence_companies(id),
    action TEXT NOT NULL CHECK(action IN ('proposed','confirmed','rejected')),
    actor_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_evidence_company_events_item ON evidence_company_events(org_id,evidence_id,id);
CREATE INDEX IF NOT EXISTS idx_evidence_items_category ON evidence_items(category);
CREATE INDEX IF NOT EXISTS idx_evidence_items_status ON evidence_items(status);
CREATE TABLE IF NOT EXISTS generated_record_documents (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source_module   TEXT NOT NULL,
    source_type     TEXT NOT NULL,
    source_id       INTEGER NOT NULL,
    file_format     TEXT NOT NULL,
    evidence_id     INTEGER NOT NULL UNIQUE REFERENCES evidence_items(id),
    semantic_hash   TEXT NOT NULL,
    sequence        INTEGER NOT NULL,
    created_at      TEXT DEFAULT (datetime('now')),
    UNIQUE(source_module, source_type, source_id, file_format, sequence)
);
CREATE INDEX IF NOT EXISTS idx_generated_record_source
    ON generated_record_documents(source_module, source_type, source_id, file_format, sequence);
CREATE TABLE IF NOT EXISTS evidence_text_index (
    evidence_id       INTEGER PRIMARY KEY REFERENCES evidence_items(id) ON DELETE CASCADE,
    org_id            INTEGER,
    business_unit_id  INTEGER,
    file_hash         TEXT NOT NULL DEFAULT '',
    indexer_version   TEXT NOT NULL,
    status            TEXT NOT NULL,
    content_text      TEXT NOT NULL DEFAULT '',
    segments_json     TEXT NOT NULL DEFAULT '[]',
    error_code        TEXT,
    retry_after       TEXT,
    indexed_at        TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_evidence_text_org_status ON evidence_text_index(org_id, status);
-- idx_evidence_items_hash and idx_evidence_items_parent created in _run_migrations
-- after ALTER TABLE adds the columns to pre-existing databases.

-- ── Cross-Module Risk Register ─────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS risk_register (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    description     TEXT,
    source_module   TEXT,
    source_entity_type TEXT,
    source_entity_id INTEGER,
    category        TEXT DEFAULT 'operational',
    likelihood      INTEGER DEFAULT 3,
    impact          INTEGER DEFAULT 3,
    risk_score      INTEGER GENERATED ALWAYS AS (likelihood * impact) STORED,
    risk_level      TEXT,
    owner_id        INTEGER REFERENCES users(id),
    treatment       TEXT DEFAULT 'mitigate',
    treatment_plan  TEXT,
    status          TEXT DEFAULT 'open',
    review_date     TEXT,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_risk_register_module ON risk_register(source_module);
CREATE INDEX IF NOT EXISTS idx_risk_register_status ON risk_register(status);

-- ── Workflow Engine ────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS workflow_definitions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    description     TEXT,
    trigger_module  TEXT,
    trigger_action  TEXT,
    steps_json      TEXT NOT NULL,
    is_active       INTEGER DEFAULT 1,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS workflow_instances (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    definition_id   INTEGER NOT NULL REFERENCES workflow_definitions(id),
    entity_module   TEXT,
    entity_type     TEXT,
    entity_id       INTEGER,
    current_step    INTEGER DEFAULT 0,
    status          TEXT DEFAULT 'active',
    started_by      INTEGER REFERENCES users(id),
    org_id          INTEGER REFERENCES organizations(id),
    started_at      TEXT DEFAULT (datetime('now')),
    completed_at    TEXT
);

CREATE TABLE IF NOT EXISTS workflow_actions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    instance_id     INTEGER NOT NULL REFERENCES workflow_instances(id),
    step_index      INTEGER NOT NULL,
    action_type     TEXT DEFAULT 'approve',
    assigned_to     INTEGER REFERENCES users(id),
    status          TEXT DEFAULT 'pending',
    comment         TEXT,
    due_at          TEXT,
    acted_at        TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_workflow_instances_status ON workflow_instances(status);
CREATE INDEX IF NOT EXISTS idx_workflow_actions_assigned ON workflow_actions(assigned_to, status);

-- ── SLA Engine ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sla_definitions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    module          TEXT NOT NULL,
    entity_type     TEXT NOT NULL,
    response_hours  INTEGER,
    resolution_hours INTEGER,
    escalation_hours INTEGER,
    priority        TEXT DEFAULT 'normal',
    is_active       INTEGER DEFAULT 1,
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sla_instances (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    definition_id   INTEGER NOT NULL REFERENCES sla_definitions(id),
    org_id          INTEGER REFERENCES organizations(id),
    entity_module   TEXT,
    entity_type     TEXT,
    entity_id       INTEGER,
    started_at      TEXT DEFAULT (datetime('now')),
    response_due    TEXT,
    resolution_due  TEXT,
    escalation_due  TEXT,
    responded_at    TEXT,
    resolved_at     TEXT,
    escalated_at    TEXT,
    status          TEXT DEFAULT 'active',
    breached        INTEGER DEFAULT 0,
    breach_type     TEXT
);

CREATE INDEX IF NOT EXISTS idx_sla_instances_status ON sla_instances(status, breached);

-- ── Communication Templates ────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS comm_templates (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    category        TEXT DEFAULT 'general',
    module          TEXT,
    subject_template TEXT,
    body_template   TEXT NOT NULL,
    variables_json  TEXT,
    version         INTEGER DEFAULT 1,
    is_active       INTEGER DEFAULT 1,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_comm_templates_category ON comm_templates(category, module);

-- ── User Preferences (dashboard layout etc.) ──────────────────────────────
CREATE TABLE IF NOT EXISTS user_preferences (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL REFERENCES users(id),
    pref_key        TEXT NOT NULL,
    pref_value      TEXT,
    updated_at      TEXT DEFAULT (datetime('now')),
    UNIQUE(user_id, pref_key)
);

-- ── Reporting Engine ──────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS report_definitions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    description     TEXT,
    report_type     TEXT NOT NULL DEFAULT 'compliance_summary',
    modules         TEXT,
    parameters_json TEXT,
    schedule        TEXT,
    is_active       INTEGER DEFAULT 1,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS report_runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    definition_id   INTEGER NOT NULL REFERENCES report_definitions(id),
    status          TEXT DEFAULT 'pending',
    progress_stage  TEXT,
    started_at      TEXT DEFAULT (datetime('now')),
    completed_at    TEXT,
    result_json     TEXT,
    file_path       TEXT,
    error           TEXT,
    triggered_by    TEXT DEFAULT 'manual'
);

CREATE INDEX IF NOT EXISTS idx_report_runs_def ON report_runs(definition_id, started_at DESC);

-- A reviewer's note or dispute of one figure of a frozen run. The run is never edited; these rows sit beside it.
CREATE TABLE IF NOT EXISTS report_run_notes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id          INTEGER NOT NULL REFERENCES report_runs(id) ON DELETE CASCADE,
    kind            TEXT NOT NULL DEFAULT 'note',
    figure          TEXT,
    body            TEXT NOT NULL,
    author_id       INTEGER,
    author_name     TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_report_run_notes_run ON report_run_notes(run_id, id);

CREATE TABLE IF NOT EXISTS report_run_shares (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES report_runs(id) ON DELETE CASCADE,
    recipient_user_id INTEGER NOT NULL REFERENCES users(id),
    recipient_scope_key TEXT NOT NULL,
    shared_by INTEGER NOT NULL REFERENCES users(id),
    shared_at TEXT DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    UNIQUE(run_id, recipient_user_id)
);
CREATE INDEX IF NOT EXISTS idx_report_run_shares_recipient ON report_run_shares(recipient_user_id, run_id);

CREATE TABLE IF NOT EXISTS report_run_signoffs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES report_runs(id) ON DELETE CASCADE,
    signer_id INTEGER NOT NULL REFERENCES users(id),
    decision TEXT NOT NULL,
    reason TEXT NOT NULL,
    snapshot_hash TEXT NOT NULL,
    narrative_reviewed INTEGER NOT NULL DEFAULT 0,
    assurance_reviewed INTEGER NOT NULL DEFAULT 0,
    last_note_id INTEGER NOT NULL DEFAULT 0,
    signed_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_report_run_signoffs_run ON report_run_signoffs(run_id, id);

CREATE TABLE IF NOT EXISTS report_run_retention (
    run_id INTEGER PRIMARY KEY REFERENCES report_runs(id) ON DELETE CASCADE,
    delete_after TEXT,
    hold_reason TEXT,
    set_by INTEGER REFERENCES users(id),
    set_at TEXT DEFAULT (datetime('now')),
    purged_at TEXT,
    purged_hash TEXT
);

-- One delivery of one message to one person (core/email_outbox.py). The dedupe key makes asking twice one message, and
-- the state is a fact about mail only. A row holds a reference to the source record and the fields of a template, never
-- the text of a message.
CREATE TABLE IF NOT EXISTS email_outbox (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id            INTEGER,
    dedupe_key        TEXT NOT NULL UNIQUE,
    template_key      TEXT NOT NULL,
    template_version  INTEGER NOT NULL DEFAULT 1,
    priority          TEXT NOT NULL DEFAULT 'action',
    recipient_user_id INTEGER NOT NULL,
    source_module     TEXT NOT NULL,
    source_type       TEXT NOT NULL,
    source_id         INTEGER,
    purpose           TEXT,
    route             TEXT NOT NULL,
    fields_json       TEXT,
    status            TEXT NOT NULL DEFAULT 'queued',
    attempts          INTEGER NOT NULL DEFAULT 0,
    next_attempt_at   TEXT,
    leased_until      TEXT,
    provider          TEXT,
    sent_at           TEXT,
    suppress_reason   TEXT,
    last_error        TEXT,
    created_at        TEXT DEFAULT (datetime('now')),
    updated_at        TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_email_outbox_due ON email_outbox(status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_email_outbox_recipient ON email_outbox(recipient_user_id, status);

-- ── API Keys ──────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS api_keys (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    key_hash        TEXT NOT NULL UNIQUE,
    key_prefix      TEXT NOT NULL,
    scopes          TEXT DEFAULT 'read',
    business_unit_id INTEGER,
    is_active       INTEGER DEFAULT 1,
    last_used_at    TEXT,
    expires_at      TEXT,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_api_keys_hash ON api_keys(key_hash);

-- ── Webhooks ──────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS webhooks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    url             TEXT NOT NULL,
    secret          TEXT,
    events          TEXT NOT NULL,
    is_active       INTEGER DEFAULT 1,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS webhook_logs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    webhook_id      INTEGER NOT NULL REFERENCES webhooks(id),
    event           TEXT NOT NULL,
    payload_json    TEXT,
    response_code   INTEGER,
    response_body   TEXT,
    success         INTEGER DEFAULT 0,
    attempted_at    TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_webhook_logs_wh ON webhook_logs(webhook_id, attempted_at DESC);

-- ── Governance Graph: Business Units (SBU hierarchy, before calendar FK) ──────────────────────
CREATE TABLE IF NOT EXISTS business_units (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    code            TEXT,
    description     TEXT,
    parent_id       INTEGER REFERENCES business_units(id) ON DELETE SET NULL,
    head_user_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
    is_active       INTEGER DEFAULT 1,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bu_parent ON business_units(parent_id);
CREATE INDEX IF NOT EXISTS idx_bu_active ON business_units(is_active);

-- ── Compliance Calendar ───────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS calendar_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    description     TEXT,
    event_type      TEXT NOT NULL,
    module          TEXT,
    entity_type     TEXT,
    entity_id       INTEGER,
    start_date      TEXT NOT NULL,
    end_date        TEXT,
    all_day         INTEGER DEFAULT 1,
    recurrence      TEXT,
    assigned_to     INTEGER REFERENCES users(id),
    status          TEXT DEFAULT 'scheduled',
    created_by      INTEGER REFERENCES users(id),
    org_id          INTEGER REFERENCES organizations(id),
    business_unit_id INTEGER REFERENCES business_units(id),
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_calendar_dates ON calendar_events(start_date, end_date);

-- ── Analytics Snapshots ───────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS analytics_snapshots (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_date   TEXT NOT NULL,
    metric_name     TEXT NOT NULL,
    metric_value    REAL NOT NULL,
    module          TEXT,
    metadata_json   TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_analytics_unique ON analytics_snapshots(snapshot_date, metric_name, module);

-- ── Cross-Module Task Board ───────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS task_board (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    description     TEXT,
    module          TEXT,
    entity_type     TEXT,
    entity_id       INTEGER,
    assigned_to     INTEGER REFERENCES users(id),
    priority        TEXT DEFAULT 'medium',
    status          TEXT DEFAULT 'todo',
    due_date        TEXT,
    tags            TEXT,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_task_board_assigned ON task_board(assigned_to, status);
CREATE INDEX IF NOT EXISTS idx_task_board_due ON task_board(due_date, status);

-- ── Email Reminders (Cross-Module) ──────────────────────────────────────────
CREATE TABLE IF NOT EXISTS email_reminders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    module          TEXT NOT NULL,
    entity_type     TEXT,
    entity_id       INTEGER,
    title           TEXT NOT NULL,
    message         TEXT,
    recipient_id    INTEGER REFERENCES users(id),
    recipient_email TEXT NOT NULL,
    remind_at       TEXT NOT NULL,
    repeat_interval TEXT DEFAULT 'none',
    is_sent         INTEGER DEFAULT 0,
    sent_at         TEXT,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_reminders_pending ON email_reminders(remind_at, is_sent);

-- ── Unified Frameworks ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS frameworks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT UNIQUE NOT NULL,
    description     TEXT,
    color           TEXT DEFAULT '#1E3A5F',
    type            TEXT DEFAULT 'Security',
    relevant_modules TEXT DEFAULT '',
    is_active       INTEGER DEFAULT 1,
    total_controls  INTEGER DEFAULT 0,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_frameworks_active ON frameworks(is_active);

-- ── Unified Controls ───────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS controls (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    framework_id    INTEGER NOT NULL REFERENCES frameworks(id) ON DELETE CASCADE,
    ref             TEXT NOT NULL,
    name            TEXT NOT NULL,
    description     TEXT,
    category        TEXT,
    doc_type        TEXT DEFAULT 'Policy',
    status          TEXT DEFAULT 'Not Started',
    priority        TEXT DEFAULT 'High',
    owner           TEXT DEFAULT '',
    evidence_ref    TEXT DEFAULT '',
    document_title  TEXT DEFAULT '',
    version         TEXT DEFAULT '1.0',
    target_date     TEXT,
    review_date     TEXT,
    last_updated    TEXT DEFAULT (datetime('now')),
    notes           TEXT DEFAULT '',
    UNIQUE(framework_id, ref)
);
CREATE INDEX IF NOT EXISTS idx_controls_framework ON controls(framework_id);
CREATE INDEX IF NOT EXISTS idx_controls_status ON controls(status);

-- ── Cross-module links ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS cross_module_links (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source_module   TEXT NOT NULL,
    source_type     TEXT NOT NULL,
    source_id       INTEGER NOT NULL,
    target_module   TEXT NOT NULL,
    target_type     TEXT NOT NULL,
    target_id       INTEGER NOT NULL,
    relationship    TEXT DEFAULT 'related',
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_xlinks_source ON cross_module_links(source_module, source_type, source_id);
CREATE INDEX IF NOT EXISTS idx_xlinks_target ON cross_module_links(target_module, target_type, target_id);

-- ── People Directory ─────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS people_directory (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    full_name   TEXT NOT NULL,
    email       TEXT,
    phone       TEXT,
    job_title   TEXT,
    department  TEXT,
    manager_id  INTEGER REFERENCES people_directory(id) ON DELETE SET NULL,
    user_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,
    is_active   INTEGER DEFAULT 1,
    notes       TEXT,
    created_at  TEXT DEFAULT (datetime('now')),
    updated_at  TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_people_dept ON people_directory(department);
CREATE INDEX IF NOT EXISTS idx_people_user ON people_directory(user_id);

-- ── Effective-dated user assignment and SBU transfer history ─────────────
-- The current assignment remains on public.users for fast authorization.
-- These tenant-local ledgers preserve where a user was assigned over time
-- and why a controlled move was activated.
CREATE TABLE IF NOT EXISTS user_business_unit_assignments (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id              INTEGER NOT NULL REFERENCES organizations(id),
    user_id             INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    business_unit_id    INTEGER NOT NULL REFERENCES business_units(id),
    assignment_type     TEXT NOT NULL DEFAULT 'primary',
    valid_from          TEXT NOT NULL,
    valid_until         TEXT,
    status              TEXT NOT NULL DEFAULT 'active',
    reason              TEXT,
    requested_by        INTEGER REFERENCES users(id) ON DELETE SET NULL,
    approved_by         INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at          TEXT DEFAULT (datetime('now')),
    updated_at          TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_user_bu_assignments_user
    ON user_business_unit_assignments(org_id, user_id, status);
CREATE INDEX IF NOT EXISTS idx_user_bu_assignments_bu
    ON user_business_unit_assignments(business_unit_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_user_bu_assignments_one_active
    ON user_business_unit_assignments(org_id, user_id, assignment_type)
    WHERE status = 'active';

CREATE TABLE IF NOT EXISTS business_unit_transfers (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id                  INTEGER NOT NULL REFERENCES organizations(id),
    user_id                 INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    from_business_unit_id   INTEGER REFERENCES business_units(id),
    to_business_unit_id     INTEGER NOT NULL REFERENCES business_units(id),
    effective_at            TEXT NOT NULL,
    status                  TEXT NOT NULL DEFAULT 'completed',
    reason                  TEXT NOT NULL,
    requested_by            INTEGER REFERENCES users(id) ON DELETE SET NULL,
    approved_by             INTEGER REFERENCES users(id) ON DELETE SET NULL,
    handover_confirmed      INTEGER NOT NULL DEFAULT 0,
    roles_reviewed          INTEGER NOT NULL DEFAULT 0,
    roles_snapshot          TEXT NOT NULL DEFAULT '[]',
    impact_snapshot         TEXT NOT NULL DEFAULT '{}',
    activated_at            TEXT,
    created_at              TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bu_transfers_user
    ON business_unit_transfers(org_id, user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_bu_transfers_status
    ON business_unit_transfers(status, effective_at);

-- ── Governance Graph: Departments ─────────────────────────────────────────
CREATE TABLE IF NOT EXISTS departments (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    name                TEXT NOT NULL,
    code                TEXT,
    description         TEXT,
    business_unit_id    INTEGER REFERENCES business_units(id) ON DELETE SET NULL,
    head_user_id        INTEGER REFERENCES users(id) ON DELETE SET NULL,
    is_active           INTEGER DEFAULT 1,
    created_at          TEXT DEFAULT (datetime('now')),
    updated_at          TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_dept_bu ON departments(business_unit_id);
CREATE INDEX IF NOT EXISTS idx_dept_active ON departments(is_active);

-- ── Governance Graph: Business Processes ──────────────────────────────────
CREATE TABLE IF NOT EXISTS business_processes (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    name                TEXT NOT NULL,
    code                TEXT,
    description         TEXT,
    business_unit_id    INTEGER REFERENCES business_units(id) ON DELETE SET NULL,
    department_id       INTEGER REFERENCES departments(id) ON DELETE SET NULL,
    owner_user_id       INTEGER REFERENCES users(id) ON DELETE SET NULL,
    criticality         TEXT DEFAULT 'medium',
    rto_hours           REAL,
    rpo_hours           REAL,
    revenue_impact_per_hour REAL,
    is_active           INTEGER DEFAULT 1,
    created_at          TEXT DEFAULT (datetime('now')),
    updated_at          TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bp_bu ON business_processes(business_unit_id);
CREATE INDEX IF NOT EXISTS idx_bp_dept ON business_processes(department_id);
CREATE INDEX IF NOT EXISTS idx_bp_criticality ON business_processes(criticality);

-- ── Governance Graph: Applications ────────────────────────────────────────
CREATE TABLE IF NOT EXISTS applications (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    name                TEXT NOT NULL,
    description         TEXT,
    application_type    TEXT,
    hosting             TEXT,
    vendor_id           INTEGER,
    business_unit_id    INTEGER REFERENCES business_units(id) ON DELETE SET NULL,
    department_id       INTEGER REFERENCES departments(id) ON DELETE SET NULL,
    owner_user_id       INTEGER REFERENCES users(id) ON DELETE SET NULL,
    criticality         TEXT DEFAULT 'medium',
    is_active           INTEGER DEFAULT 1,
    created_at          TEXT DEFAULT (datetime('now')),
    updated_at          TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_app_bu ON applications(business_unit_id);
CREATE INDEX IF NOT EXISTS idx_app_vendor ON applications(vendor_id);

-- ── Governance Graph: Data Assets ─────────────────────────────────────────
CREATE TABLE IF NOT EXISTS data_assets (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    name                    TEXT NOT NULL,
    description             TEXT,
    category                TEXT,
    classification          TEXT DEFAULT 'internal',
    business_unit_id        INTEGER REFERENCES business_units(id) ON DELETE SET NULL,
    application_id          INTEGER REFERENCES applications(id) ON DELETE SET NULL,
    owner_user_id           INTEGER REFERENCES users(id) ON DELETE SET NULL,
    location                TEXT,
    contains_pii            INTEGER DEFAULT 0,
    contains_phi            INTEGER DEFAULT 0,
    contains_financial      INTEGER DEFAULT 0,
    contains_ip             INTEGER DEFAULT 0,
    is_active               INTEGER DEFAULT 1,
    created_at              TEXT DEFAULT (datetime('now')),
    updated_at              TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_da_bu ON data_assets(business_unit_id);
CREATE INDEX IF NOT EXISTS idx_da_app ON data_assets(application_id);
CREATE INDEX IF NOT EXISTS idx_da_classification ON data_assets(classification);

-- ── AI governance (G2): one application, one AI profile ─────────────────────
-- An AI use is an `applications` row with a profile here. The profile owns the stable facts about the use; the
-- AIIA, RoPA and DPIA stay with their own modules and are linked, never copied.
CREATE TABLE IF NOT EXISTS ai_use_profiles (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id        INTEGER NOT NULL UNIQUE REFERENCES applications(id),
    sponsor_user_id       INTEGER REFERENCES users(id) ON DELETE SET NULL,
    purpose               TEXT,
    capability_type       TEXT,
    intended_users        TEXT,
    affected_people       TEXT,
    autonomy              TEXT,
    deployment            TEXT,
    provider_note         TEXT,
    data_categories       TEXT,
    jurisdictions         TEXT,
    external_access       INTEGER,
    affects_decisions     INTEGER,
    human_oversight       TEXT,
    target_launch         TEXT,
    review_cadence_months INTEGER,
    last_reviewed_at      TEXT,
    next_review_at        TEXT,
    provisional_tier      TEXT,
    tier_rule_version     TEXT,
    tier_reasons          TEXT,
    adopted_tier          TEXT,
    adopted_tier_reason   TEXT,
    adopted_by            INTEGER REFERENCES users(id),
    adopted_at            TEXT,
    fingerprint           TEXT,
    material_changed_at   TEXT,
    version               INTEGER NOT NULL DEFAULT 1,
    created_by            INTEGER REFERENCES users(id),
    created_at            TEXT DEFAULT (datetime('now')),
    updated_by            INTEGER REFERENCES users(id),
    updated_at            TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ai_profiles_next_review ON ai_use_profiles(next_review_at);

-- G7: content-neutral human oversight arrangements. Review changes state, while each edit appends a new version.
CREATE TABLE IF NOT EXISTS ai_oversight_heads (
    application_id  INTEGER NOT NULL REFERENCES applications(id),
    track           TEXT NOT NULL CHECK (track IN ('design', 'operation')),
    content_version INTEGER NOT NULL DEFAULT 0,
    revision        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (application_id, track)
);
CREATE TABLE IF NOT EXISTS ai_oversight_versions (
    application_id      INTEGER NOT NULL REFERENCES applications(id),
    track               TEXT NOT NULL CHECK (track IN ('design', 'operation')),
    version             INTEGER NOT NULL,
    profile_version     INTEGER NOT NULL,
    responsible_user_id INTEGER REFERENCES users(id),
    monitoring_method   TEXT NOT NULL DEFAULT '',
    intervention_method TEXT NOT NULL DEFAULT '',
    stop_procedure      TEXT NOT NULL DEFAULT '',
    escalation_path     TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'reviewed')),
    authored_by         INTEGER NOT NULL REFERENCES users(id),
    authored_at         TEXT NOT NULL,
    reviewed_by         INTEGER REFERENCES users(id),
    reviewed_at         TEXT,
    PRIMARY KEY (application_id, track, version),
    FOREIGN KEY (application_id, track) REFERENCES ai_oversight_heads(application_id, track)
);

-- What staff declare before a reviewer promotes it. Staff never write `applications`; the answers stay unconfirmed
-- facts here until a reviewer accepts the request.
CREATE TABLE IF NOT EXISTS ai_use_intake_requests (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id            INTEGER,
    business_unit_id  INTEGER REFERENCES business_units(id),
    submitted_by      INTEGER NOT NULL REFERENCES users(id),
    status            TEXT NOT NULL DEFAULT 'draft',
    payload           TEXT NOT NULL DEFAULT '{}',
    version           INTEGER NOT NULL DEFAULT 1,
    application_id    INTEGER REFERENCES applications(id),
    provisional_tier  TEXT,
    tier_rule_version TEXT,
    review_note       TEXT,
    reviewed_by       INTEGER REFERENCES users(id),
    reviewed_at       TEXT,
    submitted_at      TEXT,
    source_ref        TEXT,
    idempotency_key   TEXT,
    closed_at         TEXT,
    closed_by         INTEGER REFERENCES users(id),
    closure_note      TEXT,
    closure_channel   TEXT,
    closure_reference TEXT,
    created_at        TEXT DEFAULT (datetime('now')),
    updated_at        TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ai_intake_queue ON ai_use_intake_requests(status, business_unit_id);
CREATE INDEX IF NOT EXISTS idx_ai_intake_author ON ai_use_intake_requests(submitted_by, status);
CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_intake_idempotency ON ai_use_intake_requests(submitted_by, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

-- ── AI governance (rework 1B): importing the responses of an external form ──────────────────────────────────
-- A batch is one export, read and previewed by a specialist. While it waits for confirmation it holds the processed
-- rows (and the unmapped columns that were shown); confirming creates the requests and drops what was only shown.
CREATE TABLE IF NOT EXISTS ai_import_batches (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id           INTEGER,
    business_unit_id INTEGER REFERENCES business_units(id),
    source_system    TEXT NOT NULL,
    form_name        TEXT NOT NULL,
    export_date      TEXT,
    mapping          TEXT NOT NULL DEFAULT '{}',
    mapping_version  TEXT,
    date_order       TEXT NOT NULL DEFAULT 'iso',
    file_name        TEXT,
    file_sha256      TEXT NOT NULL,
    file_kind        TEXT,
    row_count        INTEGER NOT NULL DEFAULT 0,
    headers          TEXT NOT NULL DEFAULT '[]',
    status           TEXT NOT NULL DEFAULT 'previewed',
    rows             TEXT NOT NULL DEFAULT '[]',
    counts           TEXT NOT NULL DEFAULT '{}',
    imported_by      INTEGER NOT NULL REFERENCES users(id),
    version          INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT DEFAULT (datetime('now')),
    confirmed_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_ai_import_batches ON ai_import_batches(status, business_unit_id);

-- Reusable column mappings contain labels only, not response rows. Each
-- imported batch retains its own mapping snapshot for historical review.
CREATE TABLE IF NOT EXISTS ai_import_saved_mappings (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id           INTEGER NOT NULL REFERENCES organizations(id),
    name             TEXT NOT NULL,
    source_system    TEXT NOT NULL,
    form_name        TEXT NOT NULL,
    mapping          TEXT NOT NULL,
    mapping_version  TEXT NOT NULL,
    date_order       TEXT NOT NULL,
    headers          TEXT NOT NULL,
    saved_from_batch_id INTEGER REFERENCES ai_import_batches(id),
    created_by       INTEGER NOT NULL REFERENCES users(id),
    created_at       TEXT DEFAULT (datetime('now')),
    archived_at      TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_import_saved_mapping_name
    ON ai_import_saved_mappings(org_id, name) WHERE archived_at IS NULL;

-- A specialist's verdict on a precedent candidate: the same use, a related one, or not related. It links, merges and
-- approves nothing; it only records what a person concluded about two records they could open.
CREATE TABLE IF NOT EXISTS ai_precedent_verdicts (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id                   INTEGER,
    subject_kind             TEXT NOT NULL,
    subject_id               INTEGER NOT NULL,
    candidate_application_id INTEGER NOT NULL REFERENCES applications(id),
    verdict                  TEXT NOT NULL,
    note                     TEXT,
    decided_by               INTEGER REFERENCES users(id),
    decided_at               TEXT,
    UNIQUE (subject_kind, subject_id, candidate_application_id)
);

-- What a specialist needs a requester to answer. The requester has no account: the questions leave as text and the
-- answer is entered by a specialist with where it came from.
CREATE TABLE IF NOT EXISTS ai_request_questions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id        INTEGER,
    intake_id     INTEGER NOT NULL REFERENCES ai_use_intake_requests(id),
    position      INTEGER NOT NULL DEFAULT 1,
    text          TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'open',
    asked_by      INTEGER REFERENCES users(id),
    asked_at      TEXT,
    answer        TEXT,
    answer_source TEXT,
    answered_by   INTEGER REFERENCES users(id),
    answered_at   TEXT,
    version       INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_ai_request_questions ON ai_request_questions(intake_id, status);

-- The response to a requester. A draft is edited freely; approving freezes the content under a hash; an export and the
-- record that it was sent are separate facts, because a download is not a delivery.
CREATE TABLE IF NOT EXISTS ai_external_responses (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id            INTEGER,
    application_id    INTEGER NOT NULL REFERENCES applications(id),
    intake_id         INTEGER REFERENCES ai_use_intake_requests(id),
    business_unit_id  INTEGER REFERENCES business_units(id),
    revision          INTEGER NOT NULL DEFAULT 1,
    supersedes_id     INTEGER,
    status            TEXT NOT NULL DEFAULT 'draft',
    outcome           TEXT NOT NULL,
    decision_id       INTEGER NOT NULL,
    decision_date     TEXT,
    summary           TEXT,
    scope_text        TEXT,
    requester_actions TEXT NOT NULL DEFAULT '[]',
    conditions        TEXT NOT NULL DEFAULT '[]',
    review_due        TEXT,
    response_date     TEXT,
    requester         TEXT NOT NULL DEFAULT '{}',
    source_reference  TEXT,
    content           TEXT,
    content_hash      TEXT,
    drafted_by        INTEGER REFERENCES users(id),
    drafted_at        TEXT,
    approved_by       INTEGER REFERENCES users(id),
    approved_at       TEXT,
    exported_by       INTEGER REFERENCES users(id),
    exported_at       TEXT,
    export_count      INTEGER NOT NULL DEFAULT 0,
    sent_by           INTEGER REFERENCES users(id),
    sent_at           TEXT,
    sent_channel      TEXT,
    sent_reference    TEXT,
    withdrawn_by      INTEGER REFERENCES users(id),
    withdrawn_at      TEXT,
    withdraw_reason   TEXT,
    version           INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT DEFAULT (datetime('now')),
    updated_at        TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ai_external_responses ON ai_external_responses(application_id, revision);

-- A change to a record that other records depend on (an application's criticality, a process's recovery targets, a vendor's
-- risk level, a file replaced by a new version). One row per change; each connected record gets a target row that its owner
-- confirms or dismisses. Nothing here edits the connected record, and no title of the changed record is stored.
CREATE TABLE IF NOT EXISTS change_signals (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id         INTEGER,
    source_module  TEXT NOT NULL,
    source_type    TEXT NOT NULL,
    source_id      INTEGER NOT NULL,
    change_kind    TEXT NOT NULL,
    changes        TEXT NOT NULL,
    changed_by     INTEGER REFERENCES users(id),
    created_at     TEXT,
    dedup_key      TEXT NOT NULL,
    UNIQUE (dedup_key)
);
CREATE INDEX IF NOT EXISTS idx_change_signals_source ON change_signals(source_module, source_type, source_id);
CREATE TABLE IF NOT EXISTS change_signal_targets (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id      INTEGER NOT NULL REFERENCES change_signals(id) ON DELETE CASCADE,
    org_id         INTEGER,
    target_module  TEXT NOT NULL,
    target_type    TEXT NOT NULL,
    target_id      INTEGER NOT NULL,
    status         TEXT NOT NULL DEFAULT 'open',
    decided_by     INTEGER REFERENCES users(id),
    decided_at     TEXT,
    reason         TEXT,
    task_id        INTEGER,
    UNIQUE (signal_id, target_module, target_type, target_id)
);
CREATE INDEX IF NOT EXISTS idx_change_targets_open ON change_signal_targets(status, target_module, target_type, target_id);

-- ── AI governance (G3): guidance, judgements and dismissals ─────────────────
-- A reviewer's judgement that a required step does not apply, with the facts it was judged against. Stored beside the
-- rule version so a later change to the use, or to the rules, shows it as out of date instead of silently standing.
CREATE TABLE IF NOT EXISTS ai_use_step_overrides (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id  INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
    step_key        TEXT NOT NULL,
    reason          TEXT NOT NULL,
    rule_version    TEXT,
    fingerprint     TEXT,
    set_by          INTEGER REFERENCES users(id),
    set_at          TEXT DEFAULT (datetime('now')),
    UNIQUE (application_id, step_key)
);

-- A quality finding a reviewer set aside, with why. It applies only while the finding's fingerprint is unchanged and
-- it has not expired; it never changes the record the finding is about.
CREATE TABLE IF NOT EXISTS ai_use_finding_dismissals (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id  INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
    finding_key     TEXT NOT NULL,
    fingerprint     TEXT NOT NULL,
    reason          TEXT NOT NULL,
    dismissed_by    INTEGER REFERENCES users(id),
    dismissed_at    TEXT DEFAULT (datetime('now')),
    expires_at      TEXT,
    UNIQUE (application_id, finding_key)
);

-- ── AI governance (G4): decisions on an AI use ──────────────────────────────
-- One row per request for a decision. The request is written first; the outcome is set once (the status, who, why, and
-- the frozen manifest of what it was signed on), and a revocation once. A later change to the use never edits a row: the
-- state is derived by comparing the row with the use as it is. At most one request is open for an application.
CREATE TABLE IF NOT EXISTS ai_use_decisions (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id       INTEGER NOT NULL REFERENCES applications(id),
    status               TEXT NOT NULL DEFAULT 'proposed',
    requested_by         INTEGER REFERENCES users(id),
    requested_at         TEXT,
    request_note         TEXT,
    business_unit_id     INTEGER REFERENCES business_units(id),
    decided_by           INTEGER REFERENCES users(id),
    decided_at           TEXT,
    rationale            TEXT,
    expires_at           TEXT,
    profile_version      INTEGER,
    profile_fingerprint  TEXT,
    tier                 TEXT,
    rule_version         TEXT,
    manifest             TEXT,
    manifest_hash        TEXT,
    override_reason      TEXT,
    separation_enforced  INTEGER NOT NULL DEFAULT 1,
    revoked_at           TEXT,
    revoked_by           INTEGER REFERENCES users(id),
    revoked_reason       TEXT,
    version              INTEGER NOT NULL DEFAULT 1,
    created_at           TEXT DEFAULT (datetime('now')),
    updated_at           TEXT DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_decision_open ON ai_use_decisions(application_id) WHERE status = 'proposed';
CREATE INDEX IF NOT EXISTS idx_ai_decisions_application ON ai_use_decisions(application_id, id);
CREATE INDEX IF NOT EXISTS idx_ai_decisions_queue ON ai_use_decisions(status, business_unit_id);

-- The named conditions of an approval. The decision keeps the text as signed; whether a condition was met is tracked here.
CREATE TABLE IF NOT EXISTS ai_use_decision_conditions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id  INTEGER NOT NULL REFERENCES ai_use_decisions(id) ON DELETE CASCADE,
    position     INTEGER NOT NULL DEFAULT 1,
    text         TEXT NOT NULL,
    due_date     TEXT,
    status       TEXT NOT NULL DEFAULT 'open',
    met_by       INTEGER REFERENCES users(id),
    met_at       TEXT,
    note         TEXT
);
CREATE INDEX IF NOT EXISTS idx_ai_decision_conditions ON ai_use_decision_conditions(decision_id);

-- ── Regulatory Inbox (T4.2-lite): manually posted regulatory updates ──────
CREATE TABLE IF NOT EXISTS regulatory_updates (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    framework_name      TEXT NOT NULL,
    title               TEXT NOT NULL,
    summary             TEXT,
    source_url          TEXT,
    effective_date      TEXT,
    affected_refs       TEXT,
    severity            TEXT DEFAULT 'info',
    status              TEXT DEFAULT 'open',
    ai_summary          TEXT,
    matched_count       INTEGER,
    processed_at        TEXT,
    created_by          INTEGER,
    created_at          TEXT DEFAULT (datetime('now')),
    updated_at          TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_regupd_status ON regulatory_updates(status);

CREATE TABLE IF NOT EXISTS regulatory_ai_reviews (
    update_id INTEGER PRIMARY KEY REFERENCES regulatory_updates(id) ON DELETE CASCADE,
    summary_hash TEXT NOT NULL,
    decision TEXT NOT NULL,
    reason TEXT NOT NULL,
    reviewed_by INTEGER NOT NULL REFERENCES users(id),
    reviewed_at TEXT DEFAULT (datetime('now'))
);

-- ── AI governance (G5): evaluation records and regulatory impact ────────────
-- A recorded evaluation run. ThemisIQ does not run the evaluation and keeps no prompts or answers: it keeps what was
-- evaluated, against what, by whom, the numbers, and a reading of them computed when the run was recorded.
CREATE TABLE IF NOT EXISTS ai_evaluation_runs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id    INTEGER NOT NULL REFERENCES applications(id),
    business_unit_id  INTEGER REFERENCES business_units(id),
    name              TEXT NOT NULL,
    test_set_name     TEXT,
    test_set_version  TEXT,
    rubric_version    TEXT,
    subject_version   TEXT NOT NULL,
    evaluator         TEXT NOT NULL,
    status            TEXT NOT NULL,
    result_state      TEXT NOT NULL,
    started_at        TEXT,
    finished_at       TEXT,
    thresholds        TEXT,
    scores            TEXT,
    cases_total       INTEGER,
    cases_failed      INTEGER,
    retention         TEXT NOT NULL DEFAULT 'none',
    artifact_id       INTEGER,
    notes             TEXT,
    recorded_by       INTEGER REFERENCES users(id),
    recorded_at       TEXT,
    review_outcome    TEXT,
    reviewed_by       INTEGER REFERENCES users(id),
    reviewed_at       TEXT,
    review_note       TEXT,
    review_task_id    INTEGER,
    version           INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT DEFAULT (datetime('now')),
    updated_at        TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ai_evaluation_application ON ai_evaluation_runs(application_id, recorded_at);

-- A change in the Regulatory Inbox proposed as relevant to an AI use, and what a person decided about it.
CREATE TABLE IF NOT EXISTS ai_regulatory_impacts (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    update_id           INTEGER NOT NULL REFERENCES regulatory_updates(id) ON DELETE CASCADE,
    application_id      INTEGER NOT NULL REFERENCES applications(id),
    business_unit_id    INTEGER REFERENCES business_units(id),
    status              TEXT NOT NULL DEFAULT 'candidate',
    basis               TEXT,
    update_fingerprint  TEXT,
    reviewed_by         INTEGER REFERENCES users(id),
    reviewed_at         TEXT,
    review_note         TEXT,
    task_id             INTEGER,
    version             INTEGER NOT NULL DEFAULT 1,
    created_at          TEXT DEFAULT (datetime('now')),
    updated_at          TEXT DEFAULT (datetime('now')),
    UNIQUE (update_id, application_id)
);
CREATE INDEX IF NOT EXISTS idx_ai_regulatory_queue ON ai_regulatory_impacts(status, business_unit_id);

-- ── AI governance (G6): review packs and retained literacy history ──────────
-- A frozen, named, read-only account of one AI use, issued to one signed-in person with an expiry. The manifest is the
-- account; its hash is checked on every open. People's names and free text are in it only when the author chose so.
CREATE TABLE IF NOT EXISTS ai_review_packs (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id     INTEGER NOT NULL REFERENCES applications(id),
    application_name   TEXT NOT NULL,
    business_unit_id   INTEGER REFERENCES business_units(id),
    name               TEXT NOT NULL,
    purpose            TEXT,
    status             TEXT NOT NULL DEFAULT 'issued',
    recipient_user_id  INTEGER NOT NULL REFERENCES users(id),
    allow_download     INTEGER NOT NULL DEFAULT 0,
    include_people     INTEGER NOT NULL DEFAULT 0,
    include_notes      INTEGER NOT NULL DEFAULT 0,
    expires_at         TEXT NOT NULL,
    manifest           TEXT NOT NULL,
    manifest_hash      TEXT NOT NULL,
    generated_at       TEXT NOT NULL,
    issued_by          INTEGER REFERENCES users(id),
    issued_at          TEXT NOT NULL,
    revoked_by         INTEGER REFERENCES users(id),
    revoked_at         TEXT,
    revoke_reason      TEXT,
    version            INTEGER NOT NULL DEFAULT 1,
    created_at         TEXT DEFAULT (datetime('now')),
    updated_at         TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ai_pack_application ON ai_review_packs(application_id, issued_at);
CREATE INDEX IF NOT EXISTS idx_ai_pack_recipient ON ai_review_packs(recipient_user_id, status);
CREATE TABLE IF NOT EXISTS ai_review_pack_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    pack_id     INTEGER NOT NULL REFERENCES ai_review_packs(id) ON DELETE CASCADE,
    user_id     INTEGER REFERENCES users(id),
    action      TEXT NOT NULL,
    reason      TEXT,
    created_at  TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ai_pack_events ON ai_review_pack_events(pack_id, created_at);

-- Retained historical AI literacy records. No application routes write these tables; do not drop old completions.
-- A course working copy (body, questions, pass mark) was edited freely; publishing copied it into an
-- immutable version row, and a completion belongs to one version.
CREATE TABLE IF NOT EXISTS ai_literacy_courses (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    title              TEXT NOT NULL,
    summary            TEXT,
    body               TEXT,
    questions          TEXT,
    pass_mark          INTEGER,
    audience_roles     TEXT,
    audience_owners    INTEGER NOT NULL DEFAULT 0,
    business_unit_id   INTEGER REFERENCES business_units(id),
    renewal_months     INTEGER NOT NULL DEFAULT 12,
    due_days           INTEGER NOT NULL DEFAULT 30,
    status             TEXT NOT NULL DEFAULT 'draft',
    current_version    INTEGER NOT NULL DEFAULT 0,
    retake_from        INTEGER NOT NULL DEFAULT 0,
    published_at       TEXT,
    created_by         INTEGER REFERENCES users(id),
    version            INTEGER NOT NULL DEFAULT 1,
    created_at         TEXT DEFAULT (datetime('now')),
    updated_at         TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS ai_literacy_versions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id     INTEGER NOT NULL REFERENCES ai_literacy_courses(id) ON DELETE CASCADE,
    version       INTEGER NOT NULL,
    title         TEXT NOT NULL,
    body          TEXT NOT NULL,
    questions     TEXT,
    pass_mark     INTEGER,
    retake        INTEGER NOT NULL DEFAULT 1,
    published_by  INTEGER REFERENCES users(id),
    published_at  TEXT,
    UNIQUE (course_id, version)
);
CREATE TABLE IF NOT EXISTS ai_literacy_completions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id         INTEGER NOT NULL REFERENCES ai_literacy_courses(id) ON DELETE CASCADE,
    course_version    INTEGER NOT NULL,
    user_id           INTEGER NOT NULL REFERENCES users(id),
    business_unit_id  INTEGER REFERENCES business_units(id),
    outcome           TEXT NOT NULL,
    score             INTEGER,
    completed_at      TEXT NOT NULL,
    expires_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_ai_literacy_completions_user ON ai_literacy_completions(user_id, course_id);
CREATE INDEX IF NOT EXISTS idx_ai_literacy_completions_course ON ai_literacy_completions(course_id, course_version, user_id);

-- ── Rate Limit Attempts ──────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS rate_limit_attempts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    key          TEXT NOT NULL,
    attempted_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_rl_key_time ON rate_limit_attempts(key, attempted_at);

-- ── Governance Advisories (proactive daily briefing) ──────────────────────
CREATE TABLE IF NOT EXISTS governance_advisories (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    briefing_date   TEXT NOT NULL,
    severity        TEXT DEFAULT 'info',
    signal_key      TEXT NOT NULL,
    title           TEXT NOT NULL,
    detail          TEXT,
    link            TEXT,
    ai_narrative    TEXT,
    acknowledged_by INTEGER,
    acknowledged_at TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    UNIQUE(briefing_date, signal_key)
);
CREATE INDEX IF NOT EXISTS idx_advisories_date ON governance_advisories(briefing_date);

-- ── Demo Requests ────────────────────────────────────────────────────────────
-- Platform-level only, never replicated into tenant schemas.
CREATE TABLE IF NOT EXISTS demo_requests (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT NOT NULL,
    email        TEXT NOT NULL,
    company      TEXT,
    plan         TEXT,
    ip_address   TEXT,
    contacted    INTEGER DEFAULT 0,
    contacted_at TEXT,
    notes        TEXT,
    created_at   TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_demo_requests_email   ON demo_requests(email);
CREATE INDEX IF NOT EXISTS idx_demo_requests_created ON demo_requests(created_at);

-- Operator notes on ThemisIQ's own AI call sites. Shared/public only.
-- Tenant schemas must not hold independent copies of this oversight record.
CREATE TABLE IF NOT EXISTS platform_ai_features (
    feature_key        TEXT PRIMARY KEY,
    owner              TEXT,
    provider_note      TEXT,
    known_limitations  TEXT,
    incident_path      TEXT,
    deployment         TEXT NOT NULL DEFAULT 'in_service',
    review_due         TEXT,
    last_reviewed_at   TEXT,
    last_reviewed_by   INTEGER REFERENCES users(id),
    version            INTEGER NOT NULL DEFAULT 1,
    updated_at         TEXT DEFAULT (datetime('now'))
);

-- Provider-free synthetic checks of first-party AI feature contracts.
-- Public/operator only; no prompt, answer or tenant source text is stored.
CREATE TABLE IF NOT EXISTS platform_ai_evaluation_runs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    feature_key       TEXT NOT NULL,
    test_set          TEXT NOT NULL,
    test_set_version  TEXT NOT NULL,
    rubric_version    TEXT NOT NULL,
    source_hash       TEXT NOT NULL,
    status            TEXT NOT NULL,
    checks_total      INTEGER NOT NULL,
    checks_failed     INTEGER NOT NULL,
    results_json      TEXT NOT NULL,
    run_by            INTEGER NOT NULL REFERENCES users(id),
    ran_at            TEXT NOT NULL,
    reviewed_by       INTEGER REFERENCES users(id),
    reviewed_at       TEXT,
    review_outcome    TEXT,
    version           INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_platform_ai_eval_feature ON platform_ai_evaluation_runs(feature_key, id);

"""

# Per-tenant platform tables: created in every tenant schema by provision_tenant_schema().
# These tables hold org-specific data. The global/public schema also gets them via
# init_db() (for the default org), but new orgs get isolated copies in tenant_{slug}.
_PLATFORM_TABLES = """
-- A company label is navigation metadata inside the source tenant. It never
-- changes evidence_items.org_id or business_unit_id authorization.
CREATE TABLE IF NOT EXISTS evidence_companies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    name TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(org_id, name)
);
CREATE INDEX IF NOT EXISTS idx_evidence_companies_org ON evidence_companies(org_id, is_active);
CREATE TABLE IF NOT EXISTS evidence_unit_company_mappings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id INTEGER NOT NULL REFERENCES organizations(id),
    business_unit_id INTEGER NOT NULL,
    confirmed_company_id INTEGER REFERENCES evidence_companies(id),
    proposed_company_id INTEGER REFERENCES evidence_companies(id),
    proposed_by INTEGER,
    proposed_reason TEXT,
    reviewed_by INTEGER,
    reviewed_at TEXT,
    review_reason TEXT,
    UNIQUE(org_id, business_unit_id)
);
CREATE TABLE IF NOT EXISTS evidence_unit_company_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id INTEGER NOT NULL,
    business_unit_id INTEGER NOT NULL,
    company_id INTEGER NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('proposed','confirmed','rejected')),
    actor_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_evidence_unit_company_events ON evidence_unit_company_events(org_id,business_unit_id,id);
-- ── Notifications ───────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS notifications (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    module      TEXT,
    title       TEXT NOT NULL,
    message     TEXT,
    link        TEXT,
    is_read     INTEGER DEFAULT 0,
    created_at  TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_id, is_read);

-- ── Platform Settings ───────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS settings (
    key     TEXT PRIMARY KEY,
    value   TEXT,
    updated_at TEXT DEFAULT (datetime('now'))
);

-- ── AI usage (AI governance G1c) ────────────────────────────────────────────
-- One row per model call or refusal, written by core/ai_policy.py: who, which feature, which provider, how much.
-- Metadata only; a prompt and a model answer are never stored here.
CREATE TABLE IF NOT EXISTS ai_usage_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id        INTEGER,
    user_id       INTEGER,
    feature       TEXT NOT NULL,
    provider      TEXT,
    model         TEXT,
    status        TEXT NOT NULL,
    reason        TEXT,
    categories    TEXT,
    sources       TEXT,
    input_tokens  INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    duration_ms   INTEGER DEFAULT 0,
    created_at    TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ai_usage_org_created ON ai_usage_log(org_id, created_at);

-- ── Evidence Repository ────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS evidence_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    description     TEXT,
    file_path       TEXT,
    file_name       TEXT,
    file_size       INTEGER,
    file_hash       TEXT,
    mime_type       TEXT,
    category        TEXT DEFAULT 'general',
    tags            TEXT DEFAULT '',
    version         INTEGER DEFAULT 1,
    parent_id       INTEGER REFERENCES evidence_items(id),
    status          TEXT DEFAULT 'current',
    expiry_date     TEXT,
    uploaded_by     INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS evidence_links (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    evidence_id     INTEGER NOT NULL REFERENCES evidence_items(id) ON DELETE CASCADE,
    module          TEXT NOT NULL,
    entity_type     TEXT NOT NULL,
    entity_id       INTEGER NOT NULL,
    linked_by       INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_evidence_links_evidence ON evidence_links(evidence_id);
CREATE INDEX IF NOT EXISTS idx_evidence_links_entity ON evidence_links(module, entity_type, entity_id);
CREATE TABLE IF NOT EXISTS evidence_company_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id INTEGER NOT NULL,
    evidence_id INTEGER NOT NULL,
    company_id INTEGER REFERENCES evidence_companies(id),
    action TEXT NOT NULL CHECK(action IN ('proposed','confirmed','rejected')),
    actor_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_evidence_company_events_item ON evidence_company_events(org_id,evidence_id,id);
CREATE INDEX IF NOT EXISTS idx_evidence_items_category ON evidence_items(category);
CREATE INDEX IF NOT EXISTS idx_evidence_items_status ON evidence_items(status);
CREATE TABLE IF NOT EXISTS generated_record_documents (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source_module   TEXT NOT NULL,
    source_type     TEXT NOT NULL,
    source_id       INTEGER NOT NULL,
    file_format     TEXT NOT NULL,
    evidence_id     INTEGER NOT NULL UNIQUE REFERENCES evidence_items(id),
    semantic_hash   TEXT NOT NULL,
    sequence        INTEGER NOT NULL,
    created_at      TEXT DEFAULT (datetime('now')),
    UNIQUE(source_module, source_type, source_id, file_format, sequence)
);
CREATE INDEX IF NOT EXISTS idx_generated_record_source
    ON generated_record_documents(source_module, source_type, source_id, file_format, sequence);
CREATE TABLE IF NOT EXISTS evidence_text_index (
    evidence_id       INTEGER PRIMARY KEY REFERENCES evidence_items(id) ON DELETE CASCADE,
    org_id            INTEGER,
    business_unit_id  INTEGER,
    file_hash         TEXT NOT NULL DEFAULT '',
    indexer_version   TEXT NOT NULL,
    status            TEXT NOT NULL,
    content_text      TEXT NOT NULL DEFAULT '',
    segments_json     TEXT NOT NULL DEFAULT '[]',
    error_code        TEXT,
    retry_after       TEXT,
    indexed_at        TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_evidence_text_org_status ON evidence_text_index(org_id, status);

-- ── Cross-Module Risk Register ─────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS risk_register (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    description     TEXT,
    source_module   TEXT,
    source_entity_type TEXT,
    source_entity_id INTEGER,
    category        TEXT DEFAULT 'operational',
    likelihood      INTEGER DEFAULT 3,
    impact          INTEGER DEFAULT 3,
    risk_score      INTEGER GENERATED ALWAYS AS (likelihood * impact) STORED,
    risk_level      TEXT,
    owner_id        INTEGER REFERENCES users(id),
    treatment       TEXT DEFAULT 'mitigate',
    treatment_plan  TEXT,
    status          TEXT DEFAULT 'open',
    review_date     TEXT,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_risk_register_module ON risk_register(source_module);
CREATE INDEX IF NOT EXISTS idx_risk_register_status ON risk_register(status);

-- ── Workflow Engine ────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS workflow_definitions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    description     TEXT,
    trigger_module  TEXT,
    trigger_action  TEXT,
    steps_json      TEXT NOT NULL,
    is_active       INTEGER DEFAULT 1,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS workflow_instances (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    definition_id   INTEGER NOT NULL REFERENCES workflow_definitions(id),
    entity_module   TEXT,
    entity_type     TEXT,
    entity_id       INTEGER,
    current_step    INTEGER DEFAULT 0,
    status          TEXT DEFAULT 'active',
    started_by      INTEGER REFERENCES users(id),
    org_id          INTEGER REFERENCES organizations(id),
    started_at      TEXT DEFAULT (datetime('now')),
    completed_at    TEXT
);

CREATE TABLE IF NOT EXISTS workflow_actions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    instance_id     INTEGER NOT NULL REFERENCES workflow_instances(id),
    step_index      INTEGER NOT NULL,
    action_type     TEXT DEFAULT 'approve',
    assigned_to     INTEGER REFERENCES users(id),
    status          TEXT DEFAULT 'pending',
    comment         TEXT,
    due_at          TEXT,
    acted_at        TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_workflow_instances_status ON workflow_instances(status);
CREATE INDEX IF NOT EXISTS idx_workflow_actions_assigned ON workflow_actions(assigned_to, status);

-- ── SLA Engine ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sla_definitions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    module          TEXT NOT NULL,
    entity_type     TEXT NOT NULL,
    response_hours  INTEGER,
    resolution_hours INTEGER,
    escalation_hours INTEGER,
    priority        TEXT DEFAULT 'normal',
    is_active       INTEGER DEFAULT 1,
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sla_instances (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    definition_id   INTEGER NOT NULL REFERENCES sla_definitions(id),
    org_id          INTEGER REFERENCES organizations(id),
    entity_module   TEXT,
    entity_type     TEXT,
    entity_id       INTEGER,
    started_at      TEXT DEFAULT (datetime('now')),
    response_due    TEXT,
    resolution_due  TEXT,
    escalation_due  TEXT,
    responded_at    TEXT,
    resolved_at     TEXT,
    escalated_at    TEXT,
    status          TEXT DEFAULT 'active',
    breached        INTEGER DEFAULT 0,
    breach_type     TEXT
);

CREATE INDEX IF NOT EXISTS idx_sla_instances_status ON sla_instances(status, breached);

-- ── Communication Templates ────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS comm_templates (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    category        TEXT DEFAULT 'general',
    module          TEXT,
    subject_template TEXT,
    body_template   TEXT NOT NULL,
    variables_json  TEXT,
    version         INTEGER DEFAULT 1,
    is_active       INTEGER DEFAULT 1,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_comm_templates_category ON comm_templates(category, module);

-- ── User Preferences ──────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS user_preferences (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL REFERENCES users(id),
    pref_key        TEXT NOT NULL,
    pref_value      TEXT,
    updated_at      TEXT DEFAULT (datetime('now')),
    UNIQUE(user_id, pref_key)
);

-- ── Reporting Engine ──────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS report_definitions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    description     TEXT,
    report_type     TEXT NOT NULL DEFAULT 'compliance_summary',
    modules         TEXT,
    parameters_json TEXT,
    schedule        TEXT,
    is_active       INTEGER DEFAULT 1,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS report_runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    definition_id   INTEGER NOT NULL REFERENCES report_definitions(id),
    status          TEXT DEFAULT 'pending',
    progress_stage  TEXT,
    started_at      TEXT DEFAULT (datetime('now')),
    completed_at    TEXT,
    result_json     TEXT,
    file_path       TEXT,
    error           TEXT,
    triggered_by    TEXT DEFAULT 'manual'
);

CREATE INDEX IF NOT EXISTS idx_report_runs_def ON report_runs(definition_id, started_at DESC);

-- A reviewer's note or dispute of one figure of a frozen run. The run is never edited; these rows sit beside it.
CREATE TABLE IF NOT EXISTS report_run_notes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id          INTEGER NOT NULL REFERENCES report_runs(id) ON DELETE CASCADE,
    kind            TEXT NOT NULL DEFAULT 'note',
    figure          TEXT,
    body            TEXT NOT NULL,
    author_id       INTEGER,
    author_name     TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_report_run_notes_run ON report_run_notes(run_id, id);

CREATE TABLE IF NOT EXISTS report_run_shares (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES report_runs(id) ON DELETE CASCADE,
    recipient_user_id INTEGER NOT NULL REFERENCES users(id),
    recipient_scope_key TEXT NOT NULL,
    shared_by INTEGER NOT NULL REFERENCES users(id),
    shared_at TEXT DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    UNIQUE(run_id, recipient_user_id)
);
CREATE INDEX IF NOT EXISTS idx_report_run_shares_recipient ON report_run_shares(recipient_user_id, run_id);

CREATE TABLE IF NOT EXISTS report_run_signoffs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES report_runs(id) ON DELETE CASCADE,
    signer_id INTEGER NOT NULL REFERENCES users(id),
    decision TEXT NOT NULL,
    reason TEXT NOT NULL,
    snapshot_hash TEXT NOT NULL,
    narrative_reviewed INTEGER NOT NULL DEFAULT 0,
    assurance_reviewed INTEGER NOT NULL DEFAULT 0,
    last_note_id INTEGER NOT NULL DEFAULT 0,
    signed_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_report_run_signoffs_run ON report_run_signoffs(run_id, id);

CREATE TABLE IF NOT EXISTS report_run_retention (
    run_id INTEGER PRIMARY KEY REFERENCES report_runs(id) ON DELETE CASCADE,
    delete_after TEXT,
    hold_reason TEXT,
    set_by INTEGER REFERENCES users(id),
    set_at TEXT DEFAULT (datetime('now')),
    purged_at TEXT,
    purged_hash TEXT
);

-- One delivery of one message to one person (core/email_outbox.py). The dedupe key makes asking twice one message, and
-- the state is a fact about mail only. A row holds a reference to the source record and the fields of a template, never
-- the text of a message.
CREATE TABLE IF NOT EXISTS email_outbox (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id            INTEGER,
    dedupe_key        TEXT NOT NULL UNIQUE,
    template_key      TEXT NOT NULL,
    template_version  INTEGER NOT NULL DEFAULT 1,
    priority          TEXT NOT NULL DEFAULT 'action',
    recipient_user_id INTEGER NOT NULL,
    source_module     TEXT NOT NULL,
    source_type       TEXT NOT NULL,
    source_id         INTEGER,
    purpose           TEXT,
    route             TEXT NOT NULL,
    fields_json       TEXT,
    status            TEXT NOT NULL DEFAULT 'queued',
    attempts          INTEGER NOT NULL DEFAULT 0,
    next_attempt_at   TEXT,
    leased_until      TEXT,
    provider          TEXT,
    sent_at           TEXT,
    suppress_reason   TEXT,
    last_error        TEXT,
    created_at        TEXT DEFAULT (datetime('now')),
    updated_at        TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_email_outbox_due ON email_outbox(status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_email_outbox_recipient ON email_outbox(recipient_user_id, status);

-- ── Webhooks ──────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS webhooks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    url             TEXT NOT NULL,
    secret          TEXT,
    events          TEXT NOT NULL,
    is_active       INTEGER DEFAULT 1,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS webhook_logs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    webhook_id      INTEGER NOT NULL REFERENCES webhooks(id),
    event           TEXT NOT NULL,
    payload_json    TEXT,
    response_code   INTEGER,
    response_body   TEXT,
    success         INTEGER DEFAULT 0,
    attempted_at    TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_webhook_logs_wh ON webhook_logs(webhook_id, attempted_at DESC);

-- ── Governance Graph: Business Units (SBU hierarchy) ──────────────────────
CREATE TABLE IF NOT EXISTS business_units (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    code            TEXT,
    description     TEXT,
    parent_id       INTEGER REFERENCES business_units(id) ON DELETE SET NULL,
    head_user_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
    is_active       INTEGER DEFAULT 1,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bu_parent ON business_units(parent_id);
CREATE INDEX IF NOT EXISTS idx_bu_active ON business_units(is_active);

-- ── Compliance Calendar ───────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS calendar_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    description     TEXT,
    event_type      TEXT NOT NULL,
    module          TEXT,
    entity_type     TEXT,
    entity_id       INTEGER,
    start_date      TEXT NOT NULL,
    end_date        TEXT,
    all_day         INTEGER DEFAULT 1,
    recurrence      TEXT,
    assigned_to     INTEGER REFERENCES users(id),
    status          TEXT DEFAULT 'scheduled',
    created_by      INTEGER REFERENCES users(id),
    org_id          INTEGER REFERENCES organizations(id),
    business_unit_id INTEGER REFERENCES business_units(id),
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_calendar_dates ON calendar_events(start_date, end_date);

-- ── Analytics Snapshots ───────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS analytics_snapshots (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_date   TEXT NOT NULL,
    metric_name     TEXT NOT NULL,
    metric_value    REAL NOT NULL,
    module          TEXT,
    metadata_json   TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_analytics_unique ON analytics_snapshots(snapshot_date, metric_name, module);

-- ── Cross-Module Task Board ───────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS task_board (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    description     TEXT,
    module          TEXT,
    entity_type     TEXT,
    entity_id       INTEGER,
    assigned_to     INTEGER REFERENCES users(id),
    priority        TEXT DEFAULT 'medium',
    status          TEXT DEFAULT 'todo',
    due_date        TEXT,
    tags            TEXT,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_task_board_assigned ON task_board(assigned_to, status);
CREATE INDEX IF NOT EXISTS idx_task_board_due ON task_board(due_date, status);

-- ── Email Reminders ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS email_reminders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    module          TEXT NOT NULL,
    entity_type     TEXT,
    entity_id       INTEGER,
    title           TEXT NOT NULL,
    message         TEXT,
    recipient_id    INTEGER REFERENCES users(id),
    recipient_email TEXT NOT NULL,
    remind_at       TEXT NOT NULL,
    repeat_interval TEXT DEFAULT 'none',
    is_sent         INTEGER DEFAULT 0,
    sent_at         TEXT,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_reminders_pending ON email_reminders(remind_at, is_sent);

-- ── Unified Frameworks ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS frameworks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT UNIQUE NOT NULL,
    description     TEXT,
    color           TEXT DEFAULT '#1E3A5F',
    type            TEXT DEFAULT 'Security',
    relevant_modules TEXT DEFAULT '',
    is_active       INTEGER DEFAULT 1,
    total_controls  INTEGER DEFAULT 0,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_frameworks_active ON frameworks(is_active);

-- ── Unified Controls ───────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS controls (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    framework_id    INTEGER NOT NULL REFERENCES frameworks(id) ON DELETE CASCADE,
    ref             TEXT NOT NULL,
    name            TEXT NOT NULL,
    description     TEXT,
    category        TEXT,
    doc_type        TEXT DEFAULT 'Policy',
    status          TEXT DEFAULT 'Not Started',
    priority        TEXT DEFAULT 'High',
    owner           TEXT DEFAULT '',
    evidence_ref    TEXT DEFAULT '',
    document_title  TEXT DEFAULT '',
    version         TEXT DEFAULT '1.0',
    target_date     TEXT,
    review_date     TEXT,
    last_updated    TEXT DEFAULT (datetime('now')),
    notes           TEXT DEFAULT '',
    UNIQUE(framework_id, ref)
);
CREATE INDEX IF NOT EXISTS idx_controls_framework ON controls(framework_id);
CREATE INDEX IF NOT EXISTS idx_controls_status ON controls(status);

-- ── Cross-module links ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS cross_module_links (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source_module   TEXT NOT NULL,
    source_type     TEXT NOT NULL,
    source_id       INTEGER NOT NULL,
    target_module   TEXT NOT NULL,
    target_type     TEXT NOT NULL,
    target_id       INTEGER NOT NULL,
    relationship    TEXT DEFAULT 'related',
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_xlinks_source ON cross_module_links(source_module, source_type, source_id);
CREATE INDEX IF NOT EXISTS idx_xlinks_target ON cross_module_links(target_module, target_type, target_id);

-- ── People Directory ─────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS people_directory (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    full_name   TEXT NOT NULL,
    email       TEXT,
    phone       TEXT,
    job_title   TEXT,
    department  TEXT,
    manager_id  INTEGER REFERENCES people_directory(id) ON DELETE SET NULL,
    user_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,
    is_active   INTEGER DEFAULT 1,
    notes       TEXT,
    created_at  TEXT DEFAULT (datetime('now')),
    updated_at  TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_people_dept ON people_directory(department);
CREATE INDEX IF NOT EXISTS idx_people_user ON people_directory(user_id);

-- ── Effective-dated user assignment and SBU transfer history ─────────────
-- The current assignment remains on public.users for fast authorization.
-- These tenant-local ledgers preserve where a user was assigned over time
-- and why a controlled move was activated.
CREATE TABLE IF NOT EXISTS user_business_unit_assignments (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id              INTEGER NOT NULL REFERENCES organizations(id),
    user_id             INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    business_unit_id    INTEGER NOT NULL REFERENCES business_units(id),
    assignment_type     TEXT NOT NULL DEFAULT 'primary',
    valid_from          TEXT NOT NULL,
    valid_until         TEXT,
    status              TEXT NOT NULL DEFAULT 'active',
    reason              TEXT,
    requested_by        INTEGER REFERENCES users(id) ON DELETE SET NULL,
    approved_by         INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at          TEXT DEFAULT (datetime('now')),
    updated_at          TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_user_bu_assignments_user
    ON user_business_unit_assignments(org_id, user_id, status);
CREATE INDEX IF NOT EXISTS idx_user_bu_assignments_bu
    ON user_business_unit_assignments(business_unit_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_user_bu_assignments_one_active
    ON user_business_unit_assignments(org_id, user_id, assignment_type)
    WHERE status = 'active';

CREATE TABLE IF NOT EXISTS business_unit_transfers (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id                  INTEGER NOT NULL REFERENCES organizations(id),
    user_id                 INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    from_business_unit_id   INTEGER REFERENCES business_units(id),
    to_business_unit_id     INTEGER NOT NULL REFERENCES business_units(id),
    effective_at            TEXT NOT NULL,
    status                  TEXT NOT NULL DEFAULT 'completed',
    reason                  TEXT NOT NULL,
    requested_by            INTEGER REFERENCES users(id) ON DELETE SET NULL,
    approved_by             INTEGER REFERENCES users(id) ON DELETE SET NULL,
    handover_confirmed      INTEGER NOT NULL DEFAULT 0,
    roles_reviewed          INTEGER NOT NULL DEFAULT 0,
    roles_snapshot          TEXT NOT NULL DEFAULT '[]',
    impact_snapshot         TEXT NOT NULL DEFAULT '{}',
    activated_at            TEXT,
    created_at              TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bu_transfers_user
    ON business_unit_transfers(org_id, user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_bu_transfers_status
    ON business_unit_transfers(status, effective_at);

-- ── Governance Graph: Departments ─────────────────────────────────────────
CREATE TABLE IF NOT EXISTS departments (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    name                TEXT NOT NULL,
    code                TEXT,
    description         TEXT,
    business_unit_id    INTEGER REFERENCES business_units(id) ON DELETE SET NULL,
    head_user_id        INTEGER REFERENCES users(id) ON DELETE SET NULL,
    is_active           INTEGER DEFAULT 1,
    created_at          TEXT DEFAULT (datetime('now')),
    updated_at          TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_dept_bu ON departments(business_unit_id);
CREATE INDEX IF NOT EXISTS idx_dept_active ON departments(is_active);

-- ── Governance Graph: Business Processes ──────────────────────────────────
CREATE TABLE IF NOT EXISTS business_processes (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    name                TEXT NOT NULL,
    code                TEXT,
    description         TEXT,
    business_unit_id    INTEGER REFERENCES business_units(id) ON DELETE SET NULL,
    department_id       INTEGER REFERENCES departments(id) ON DELETE SET NULL,
    owner_user_id       INTEGER REFERENCES users(id) ON DELETE SET NULL,
    criticality         TEXT DEFAULT 'medium',
    rto_hours           REAL,
    rpo_hours           REAL,
    revenue_impact_per_hour REAL,
    is_active           INTEGER DEFAULT 1,
    created_at          TEXT DEFAULT (datetime('now')),
    updated_at          TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bp_bu ON business_processes(business_unit_id);
CREATE INDEX IF NOT EXISTS idx_bp_dept ON business_processes(department_id);
CREATE INDEX IF NOT EXISTS idx_bp_criticality ON business_processes(criticality);

-- ── Governance Graph: Applications ────────────────────────────────────────
CREATE TABLE IF NOT EXISTS applications (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    name                TEXT NOT NULL,
    description         TEXT,
    application_type    TEXT,
    hosting             TEXT,
    vendor_id           INTEGER,
    business_unit_id    INTEGER REFERENCES business_units(id) ON DELETE SET NULL,
    department_id       INTEGER REFERENCES departments(id) ON DELETE SET NULL,
    owner_user_id       INTEGER REFERENCES users(id) ON DELETE SET NULL,
    criticality         TEXT DEFAULT 'medium',
    is_active           INTEGER DEFAULT 1,
    created_at          TEXT DEFAULT (datetime('now')),
    updated_at          TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_app_bu ON applications(business_unit_id);
CREATE INDEX IF NOT EXISTS idx_app_vendor ON applications(vendor_id);

-- ── Governance Graph: Data Assets ─────────────────────────────────────────
CREATE TABLE IF NOT EXISTS data_assets (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    name                    TEXT NOT NULL,
    description             TEXT,
    category                TEXT,
    classification          TEXT DEFAULT 'internal',
    business_unit_id        INTEGER REFERENCES business_units(id) ON DELETE SET NULL,
    application_id          INTEGER REFERENCES applications(id) ON DELETE SET NULL,
    owner_user_id           INTEGER REFERENCES users(id) ON DELETE SET NULL,
    location                TEXT,
    contains_pii            INTEGER DEFAULT 0,
    contains_phi            INTEGER DEFAULT 0,
    contains_financial      INTEGER DEFAULT 0,
    contains_ip             INTEGER DEFAULT 0,
    is_active               INTEGER DEFAULT 1,
    created_at              TEXT DEFAULT (datetime('now')),
    updated_at              TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_da_bu ON data_assets(business_unit_id);
CREATE INDEX IF NOT EXISTS idx_da_app ON data_assets(application_id);
CREATE INDEX IF NOT EXISTS idx_da_classification ON data_assets(classification);

-- ── AI governance (G2): one application, one AI profile ─────────────────────
-- An AI use is an `applications` row with a profile here. The profile owns the stable facts about the use; the
-- AIIA, RoPA and DPIA stay with their own modules and are linked, never copied.
CREATE TABLE IF NOT EXISTS ai_use_profiles (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id        INTEGER NOT NULL UNIQUE REFERENCES applications(id),
    sponsor_user_id       INTEGER REFERENCES users(id) ON DELETE SET NULL,
    purpose               TEXT,
    capability_type       TEXT,
    intended_users        TEXT,
    affected_people       TEXT,
    autonomy              TEXT,
    deployment            TEXT,
    provider_note         TEXT,
    data_categories       TEXT,
    jurisdictions         TEXT,
    external_access       INTEGER,
    affects_decisions     INTEGER,
    human_oversight       TEXT,
    target_launch         TEXT,
    review_cadence_months INTEGER,
    last_reviewed_at      TEXT,
    next_review_at        TEXT,
    provisional_tier      TEXT,
    tier_rule_version     TEXT,
    tier_reasons          TEXT,
    adopted_tier          TEXT,
    adopted_tier_reason   TEXT,
    adopted_by            INTEGER REFERENCES users(id),
    adopted_at            TEXT,
    fingerprint           TEXT,
    material_changed_at   TEXT,
    version               INTEGER NOT NULL DEFAULT 1,
    created_by            INTEGER REFERENCES users(id),
    created_at            TEXT DEFAULT (datetime('now')),
    updated_by            INTEGER REFERENCES users(id),
    updated_at            TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ai_profiles_next_review ON ai_use_profiles(next_review_at);

-- G7: content-neutral human oversight arrangements. Review changes state, while each edit appends a new version.
CREATE TABLE IF NOT EXISTS ai_oversight_heads (
    application_id  INTEGER NOT NULL REFERENCES applications(id),
    track           TEXT NOT NULL CHECK (track IN ('design', 'operation')),
    content_version INTEGER NOT NULL DEFAULT 0,
    revision        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (application_id, track)
);
CREATE TABLE IF NOT EXISTS ai_oversight_versions (
    application_id      INTEGER NOT NULL REFERENCES applications(id),
    track               TEXT NOT NULL CHECK (track IN ('design', 'operation')),
    version             INTEGER NOT NULL,
    profile_version     INTEGER NOT NULL,
    responsible_user_id INTEGER REFERENCES users(id),
    monitoring_method   TEXT NOT NULL DEFAULT '',
    intervention_method TEXT NOT NULL DEFAULT '',
    stop_procedure      TEXT NOT NULL DEFAULT '',
    escalation_path     TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'reviewed')),
    authored_by         INTEGER NOT NULL REFERENCES users(id),
    authored_at         TEXT NOT NULL,
    reviewed_by         INTEGER REFERENCES users(id),
    reviewed_at         TEXT,
    PRIMARY KEY (application_id, track, version),
    FOREIGN KEY (application_id, track) REFERENCES ai_oversight_heads(application_id, track)
);

-- What staff declare before a reviewer promotes it. Staff never write `applications`; the answers stay unconfirmed
-- facts here until a reviewer accepts the request.
CREATE TABLE IF NOT EXISTS ai_use_intake_requests (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id            INTEGER,
    business_unit_id  INTEGER REFERENCES business_units(id),
    submitted_by      INTEGER NOT NULL REFERENCES users(id),
    status            TEXT NOT NULL DEFAULT 'draft',
    payload           TEXT NOT NULL DEFAULT '{}',
    version           INTEGER NOT NULL DEFAULT 1,
    application_id    INTEGER REFERENCES applications(id),
    provisional_tier  TEXT,
    tier_rule_version TEXT,
    review_note       TEXT,
    reviewed_by       INTEGER REFERENCES users(id),
    reviewed_at       TEXT,
    submitted_at      TEXT,
    source_ref        TEXT,
    idempotency_key   TEXT,
    closed_at         TEXT,
    closed_by         INTEGER REFERENCES users(id),
    closure_note      TEXT,
    closure_channel   TEXT,
    closure_reference TEXT,
    created_at        TEXT DEFAULT (datetime('now')),
    updated_at        TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ai_intake_queue ON ai_use_intake_requests(status, business_unit_id);
CREATE INDEX IF NOT EXISTS idx_ai_intake_author ON ai_use_intake_requests(submitted_by, status);
CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_intake_idempotency ON ai_use_intake_requests(submitted_by, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

-- ── AI governance (rework 1B): importing the responses of an external form ──────────────────────────────────
-- A batch is one export, read and previewed by a specialist. While it waits for confirmation it holds the processed
-- rows (and the unmapped columns that were shown); confirming creates the requests and drops what was only shown.
CREATE TABLE IF NOT EXISTS ai_import_batches (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id           INTEGER,
    business_unit_id INTEGER REFERENCES business_units(id),
    source_system    TEXT NOT NULL,
    form_name        TEXT NOT NULL,
    export_date      TEXT,
    mapping          TEXT NOT NULL DEFAULT '{}',
    mapping_version  TEXT,
    date_order       TEXT NOT NULL DEFAULT 'iso',
    file_name        TEXT,
    file_sha256      TEXT NOT NULL,
    file_kind        TEXT,
    row_count        INTEGER NOT NULL DEFAULT 0,
    headers          TEXT NOT NULL DEFAULT '[]',
    status           TEXT NOT NULL DEFAULT 'previewed',
    rows             TEXT NOT NULL DEFAULT '[]',
    counts           TEXT NOT NULL DEFAULT '{}',
    imported_by      INTEGER NOT NULL REFERENCES users(id),
    version          INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT DEFAULT (datetime('now')),
    confirmed_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_ai_import_batches ON ai_import_batches(status, business_unit_id);

-- Reusable column mappings contain labels only, not response rows. Each
-- imported batch retains its own mapping snapshot for historical review.
CREATE TABLE IF NOT EXISTS ai_import_saved_mappings (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id           INTEGER NOT NULL REFERENCES organizations(id),
    name             TEXT NOT NULL,
    source_system    TEXT NOT NULL,
    form_name        TEXT NOT NULL,
    mapping          TEXT NOT NULL,
    mapping_version  TEXT NOT NULL,
    date_order       TEXT NOT NULL,
    headers          TEXT NOT NULL,
    saved_from_batch_id INTEGER REFERENCES ai_import_batches(id),
    created_by       INTEGER NOT NULL REFERENCES users(id),
    created_at       TEXT DEFAULT (datetime('now')),
    archived_at      TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_import_saved_mapping_name
    ON ai_import_saved_mappings(org_id, name) WHERE archived_at IS NULL;

-- A specialist's verdict on a precedent candidate: the same use, a related one, or not related. It links, merges and
-- approves nothing; it only records what a person concluded about two records they could open.
CREATE TABLE IF NOT EXISTS ai_precedent_verdicts (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id                   INTEGER,
    subject_kind             TEXT NOT NULL,
    subject_id               INTEGER NOT NULL,
    candidate_application_id INTEGER NOT NULL REFERENCES applications(id),
    verdict                  TEXT NOT NULL,
    note                     TEXT,
    decided_by               INTEGER REFERENCES users(id),
    decided_at               TEXT,
    UNIQUE (subject_kind, subject_id, candidate_application_id)
);

-- What a specialist needs a requester to answer. The requester has no account: the questions leave as text and the
-- answer is entered by a specialist with where it came from.
CREATE TABLE IF NOT EXISTS ai_request_questions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id        INTEGER,
    intake_id     INTEGER NOT NULL REFERENCES ai_use_intake_requests(id),
    position      INTEGER NOT NULL DEFAULT 1,
    text          TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'open',
    asked_by      INTEGER REFERENCES users(id),
    asked_at      TEXT,
    answer        TEXT,
    answer_source TEXT,
    answered_by   INTEGER REFERENCES users(id),
    answered_at   TEXT,
    version       INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_ai_request_questions ON ai_request_questions(intake_id, status);

-- The response to a requester. A draft is edited freely; approving freezes the content under a hash; an export and the
-- record that it was sent are separate facts, because a download is not a delivery.
CREATE TABLE IF NOT EXISTS ai_external_responses (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id            INTEGER,
    application_id    INTEGER NOT NULL REFERENCES applications(id),
    intake_id         INTEGER REFERENCES ai_use_intake_requests(id),
    business_unit_id  INTEGER REFERENCES business_units(id),
    revision          INTEGER NOT NULL DEFAULT 1,
    supersedes_id     INTEGER,
    status            TEXT NOT NULL DEFAULT 'draft',
    outcome           TEXT NOT NULL,
    decision_id       INTEGER NOT NULL,
    decision_date     TEXT,
    summary           TEXT,
    scope_text        TEXT,
    requester_actions TEXT NOT NULL DEFAULT '[]',
    conditions        TEXT NOT NULL DEFAULT '[]',
    review_due        TEXT,
    response_date     TEXT,
    requester         TEXT NOT NULL DEFAULT '{}',
    source_reference  TEXT,
    content           TEXT,
    content_hash      TEXT,
    drafted_by        INTEGER REFERENCES users(id),
    drafted_at        TEXT,
    approved_by       INTEGER REFERENCES users(id),
    approved_at       TEXT,
    exported_by       INTEGER REFERENCES users(id),
    exported_at       TEXT,
    export_count      INTEGER NOT NULL DEFAULT 0,
    sent_by           INTEGER REFERENCES users(id),
    sent_at           TEXT,
    sent_channel      TEXT,
    sent_reference    TEXT,
    withdrawn_by      INTEGER REFERENCES users(id),
    withdrawn_at      TEXT,
    withdraw_reason   TEXT,
    version           INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT DEFAULT (datetime('now')),
    updated_at        TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ai_external_responses ON ai_external_responses(application_id, revision);

-- A change to a record that other records depend on (an application's criticality, a process's recovery targets, a vendor's
-- risk level, a file replaced by a new version). One row per change; each connected record gets a target row that its owner
-- confirms or dismisses. Nothing here edits the connected record, and no title of the changed record is stored.
CREATE TABLE IF NOT EXISTS change_signals (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id         INTEGER,
    source_module  TEXT NOT NULL,
    source_type    TEXT NOT NULL,
    source_id      INTEGER NOT NULL,
    change_kind    TEXT NOT NULL,
    changes        TEXT NOT NULL,
    changed_by     INTEGER REFERENCES users(id),
    created_at     TEXT,
    dedup_key      TEXT NOT NULL,
    UNIQUE (dedup_key)
);
CREATE INDEX IF NOT EXISTS idx_change_signals_source ON change_signals(source_module, source_type, source_id);
CREATE TABLE IF NOT EXISTS change_signal_targets (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id      INTEGER NOT NULL REFERENCES change_signals(id) ON DELETE CASCADE,
    org_id         INTEGER,
    target_module  TEXT NOT NULL,
    target_type    TEXT NOT NULL,
    target_id      INTEGER NOT NULL,
    status         TEXT NOT NULL DEFAULT 'open',
    decided_by     INTEGER REFERENCES users(id),
    decided_at     TEXT,
    reason         TEXT,
    task_id        INTEGER,
    UNIQUE (signal_id, target_module, target_type, target_id)
);
CREATE INDEX IF NOT EXISTS idx_change_targets_open ON change_signal_targets(status, target_module, target_type, target_id);

-- ── AI governance (G3): guidance, judgements and dismissals ─────────────────
-- A reviewer's judgement that a required step does not apply, with the facts it was judged against. Stored beside the
-- rule version so a later change to the use, or to the rules, shows it as out of date instead of silently standing.
CREATE TABLE IF NOT EXISTS ai_use_step_overrides (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id  INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
    step_key        TEXT NOT NULL,
    reason          TEXT NOT NULL,
    rule_version    TEXT,
    fingerprint     TEXT,
    set_by          INTEGER REFERENCES users(id),
    set_at          TEXT DEFAULT (datetime('now')),
    UNIQUE (application_id, step_key)
);

-- A quality finding a reviewer set aside, with why. It applies only while the finding's fingerprint is unchanged and
-- it has not expired; it never changes the record the finding is about.
CREATE TABLE IF NOT EXISTS ai_use_finding_dismissals (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id  INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
    finding_key     TEXT NOT NULL,
    fingerprint     TEXT NOT NULL,
    reason          TEXT NOT NULL,
    dismissed_by    INTEGER REFERENCES users(id),
    dismissed_at    TEXT DEFAULT (datetime('now')),
    expires_at      TEXT,
    UNIQUE (application_id, finding_key)
);

-- ── AI governance (G4): decisions on an AI use ──────────────────────────────
-- One row per request for a decision. The request is written first; the outcome is set once (the status, who, why, and
-- the frozen manifest of what it was signed on), and a revocation once. A later change to the use never edits a row: the
-- state is derived by comparing the row with the use as it is. At most one request is open for an application.
CREATE TABLE IF NOT EXISTS ai_use_decisions (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id       INTEGER NOT NULL REFERENCES applications(id),
    status               TEXT NOT NULL DEFAULT 'proposed',
    requested_by         INTEGER REFERENCES users(id),
    requested_at         TEXT,
    request_note         TEXT,
    business_unit_id     INTEGER REFERENCES business_units(id),
    decided_by           INTEGER REFERENCES users(id),
    decided_at           TEXT,
    rationale            TEXT,
    expires_at           TEXT,
    profile_version      INTEGER,
    profile_fingerprint  TEXT,
    tier                 TEXT,
    rule_version         TEXT,
    manifest             TEXT,
    manifest_hash        TEXT,
    override_reason      TEXT,
    separation_enforced  INTEGER NOT NULL DEFAULT 1,
    revoked_at           TEXT,
    revoked_by           INTEGER REFERENCES users(id),
    revoked_reason       TEXT,
    version              INTEGER NOT NULL DEFAULT 1,
    created_at           TEXT DEFAULT (datetime('now')),
    updated_at           TEXT DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_decision_open ON ai_use_decisions(application_id) WHERE status = 'proposed';
CREATE INDEX IF NOT EXISTS idx_ai_decisions_application ON ai_use_decisions(application_id, id);
CREATE INDEX IF NOT EXISTS idx_ai_decisions_queue ON ai_use_decisions(status, business_unit_id);

-- The named conditions of an approval. The decision keeps the text as signed; whether a condition was met is tracked here.
CREATE TABLE IF NOT EXISTS ai_use_decision_conditions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id  INTEGER NOT NULL REFERENCES ai_use_decisions(id) ON DELETE CASCADE,
    position     INTEGER NOT NULL DEFAULT 1,
    text         TEXT NOT NULL,
    due_date     TEXT,
    status       TEXT NOT NULL DEFAULT 'open',
    met_by       INTEGER REFERENCES users(id),
    met_at       TEXT,
    note         TEXT
);
CREATE INDEX IF NOT EXISTS idx_ai_decision_conditions ON ai_use_decision_conditions(decision_id);

-- ── Regulatory Inbox (T4.2-lite): manually posted regulatory updates ──────
CREATE TABLE IF NOT EXISTS regulatory_updates (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    framework_name      TEXT NOT NULL,
    title               TEXT NOT NULL,
    summary             TEXT,
    source_url          TEXT,
    effective_date      TEXT,
    affected_refs       TEXT,
    severity            TEXT DEFAULT 'info',
    status              TEXT DEFAULT 'open',
    ai_summary          TEXT,
    matched_count       INTEGER,
    processed_at        TEXT,
    created_by          INTEGER,
    created_at          TEXT DEFAULT (datetime('now')),
    updated_at          TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_regupd_status ON regulatory_updates(status);

CREATE TABLE IF NOT EXISTS regulatory_ai_reviews (
    update_id INTEGER PRIMARY KEY REFERENCES regulatory_updates(id) ON DELETE CASCADE,
    summary_hash TEXT NOT NULL,
    decision TEXT NOT NULL,
    reason TEXT NOT NULL,
    reviewed_by INTEGER NOT NULL REFERENCES users(id),
    reviewed_at TEXT DEFAULT (datetime('now'))
);

-- ── AI governance (G5): evaluation records and regulatory impact ────────────
-- A recorded evaluation run. ThemisIQ does not run the evaluation and keeps no prompts or answers: it keeps what was
-- evaluated, against what, by whom, the numbers, and a reading of them computed when the run was recorded.
CREATE TABLE IF NOT EXISTS ai_evaluation_runs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id    INTEGER NOT NULL REFERENCES applications(id),
    business_unit_id  INTEGER REFERENCES business_units(id),
    name              TEXT NOT NULL,
    test_set_name     TEXT,
    test_set_version  TEXT,
    rubric_version    TEXT,
    subject_version   TEXT NOT NULL,
    evaluator         TEXT NOT NULL,
    status            TEXT NOT NULL,
    result_state      TEXT NOT NULL,
    started_at        TEXT,
    finished_at       TEXT,
    thresholds        TEXT,
    scores            TEXT,
    cases_total       INTEGER,
    cases_failed      INTEGER,
    retention         TEXT NOT NULL DEFAULT 'none',
    artifact_id       INTEGER,
    notes             TEXT,
    recorded_by       INTEGER REFERENCES users(id),
    recorded_at       TEXT,
    review_outcome    TEXT,
    reviewed_by       INTEGER REFERENCES users(id),
    reviewed_at       TEXT,
    review_note       TEXT,
    review_task_id    INTEGER,
    version           INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT DEFAULT (datetime('now')),
    updated_at        TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ai_evaluation_application ON ai_evaluation_runs(application_id, recorded_at);

-- A change in the Regulatory Inbox proposed as relevant to an AI use, and what a person decided about it.
CREATE TABLE IF NOT EXISTS ai_regulatory_impacts (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    update_id           INTEGER NOT NULL REFERENCES regulatory_updates(id) ON DELETE CASCADE,
    application_id      INTEGER NOT NULL REFERENCES applications(id),
    business_unit_id    INTEGER REFERENCES business_units(id),
    status              TEXT NOT NULL DEFAULT 'candidate',
    basis               TEXT,
    update_fingerprint  TEXT,
    reviewed_by         INTEGER REFERENCES users(id),
    reviewed_at         TEXT,
    review_note         TEXT,
    task_id             INTEGER,
    version             INTEGER NOT NULL DEFAULT 1,
    created_at          TEXT DEFAULT (datetime('now')),
    updated_at          TEXT DEFAULT (datetime('now')),
    UNIQUE (update_id, application_id)
);
CREATE INDEX IF NOT EXISTS idx_ai_regulatory_queue ON ai_regulatory_impacts(status, business_unit_id);

-- ── AI governance (G6): review packs and retained literacy history ──────────
-- A frozen, named, read-only account of one AI use, issued to one signed-in person with an expiry. The manifest is the
-- account; its hash is checked on every open. People's names and free text are in it only when the author chose so.
CREATE TABLE IF NOT EXISTS ai_review_packs (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id     INTEGER NOT NULL REFERENCES applications(id),
    application_name   TEXT NOT NULL,
    business_unit_id   INTEGER REFERENCES business_units(id),
    name               TEXT NOT NULL,
    purpose            TEXT,
    status             TEXT NOT NULL DEFAULT 'issued',
    recipient_user_id  INTEGER NOT NULL REFERENCES users(id),
    allow_download     INTEGER NOT NULL DEFAULT 0,
    include_people     INTEGER NOT NULL DEFAULT 0,
    include_notes      INTEGER NOT NULL DEFAULT 0,
    expires_at         TEXT NOT NULL,
    manifest           TEXT NOT NULL,
    manifest_hash      TEXT NOT NULL,
    generated_at       TEXT NOT NULL,
    issued_by          INTEGER REFERENCES users(id),
    issued_at          TEXT NOT NULL,
    revoked_by         INTEGER REFERENCES users(id),
    revoked_at         TEXT,
    revoke_reason      TEXT,
    version            INTEGER NOT NULL DEFAULT 1,
    created_at         TEXT DEFAULT (datetime('now')),
    updated_at         TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ai_pack_application ON ai_review_packs(application_id, issued_at);
CREATE INDEX IF NOT EXISTS idx_ai_pack_recipient ON ai_review_packs(recipient_user_id, status);
CREATE TABLE IF NOT EXISTS ai_review_pack_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    pack_id     INTEGER NOT NULL REFERENCES ai_review_packs(id) ON DELETE CASCADE,
    user_id     INTEGER REFERENCES users(id),
    action      TEXT NOT NULL,
    reason      TEXT,
    created_at  TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ai_pack_events ON ai_review_pack_events(pack_id, created_at);

-- Retained historical AI literacy records. No application routes write these tables; do not drop old completions.
-- A course working copy (body, questions, pass mark) was edited freely; publishing copied it into an
-- immutable version row, and a completion belongs to one version.
CREATE TABLE IF NOT EXISTS ai_literacy_courses (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    title              TEXT NOT NULL,
    summary            TEXT,
    body               TEXT,
    questions          TEXT,
    pass_mark          INTEGER,
    audience_roles     TEXT,
    audience_owners    INTEGER NOT NULL DEFAULT 0,
    business_unit_id   INTEGER REFERENCES business_units(id),
    renewal_months     INTEGER NOT NULL DEFAULT 12,
    due_days           INTEGER NOT NULL DEFAULT 30,
    status             TEXT NOT NULL DEFAULT 'draft',
    current_version    INTEGER NOT NULL DEFAULT 0,
    retake_from        INTEGER NOT NULL DEFAULT 0,
    published_at       TEXT,
    created_by         INTEGER REFERENCES users(id),
    version            INTEGER NOT NULL DEFAULT 1,
    created_at         TEXT DEFAULT (datetime('now')),
    updated_at         TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS ai_literacy_versions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id     INTEGER NOT NULL REFERENCES ai_literacy_courses(id) ON DELETE CASCADE,
    version       INTEGER NOT NULL,
    title         TEXT NOT NULL,
    body          TEXT NOT NULL,
    questions     TEXT,
    pass_mark     INTEGER,
    retake        INTEGER NOT NULL DEFAULT 1,
    published_by  INTEGER REFERENCES users(id),
    published_at  TEXT,
    UNIQUE (course_id, version)
);
CREATE TABLE IF NOT EXISTS ai_literacy_completions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id         INTEGER NOT NULL REFERENCES ai_literacy_courses(id) ON DELETE CASCADE,
    course_version    INTEGER NOT NULL,
    user_id           INTEGER NOT NULL REFERENCES users(id),
    business_unit_id  INTEGER REFERENCES business_units(id),
    outcome           TEXT NOT NULL,
    score             INTEGER,
    completed_at      TEXT NOT NULL,
    expires_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_ai_literacy_completions_user ON ai_literacy_completions(user_id, course_id);
CREATE INDEX IF NOT EXISTS idx_ai_literacy_completions_course ON ai_literacy_completions(course_id, course_version, user_id);

"""

_ARIA_TABLES = """
-- ── ARIA: Frameworks ────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS aria_frameworks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT UNIQUE NOT NULL,
    description     TEXT,
    color           TEXT DEFAULT '#1A2744',
    total_controls  INTEGER DEFAULT 0,
    is_active       INTEGER DEFAULT 1,
    relevant_modules TEXT DEFAULT ''
);

-- ── ARIA: Controls ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS aria_controls (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    framework_id    INTEGER NOT NULL REFERENCES aria_frameworks(id),
    ref             TEXT NOT NULL,
    name            TEXT NOT NULL,
    description     TEXT,
    doc_type        TEXT DEFAULT 'Policy',
    category        TEXT,
    status          TEXT DEFAULT 'Not Started',
    priority        TEXT DEFAULT 'High',
    owner           TEXT DEFAULT '',
    document_title  TEXT DEFAULT '',
    version         TEXT DEFAULT '1.0',
    target_date     TEXT,
    review_date     TEXT,
    last_updated    TEXT,
    notes           TEXT DEFAULT '',
    evidence_ref    TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_aria_controls_fw ON aria_controls(framework_id);

-- ── ARIA: Documents (Policies/Procedures) ───────────────────────────────────
CREATE TABLE IF NOT EXISTS aria_documents (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id          TEXT UNIQUE NOT NULL,
    framework       TEXT NOT NULL,
    control_ref     TEXT,
    title           TEXT NOT NULL,
    doc_type        TEXT DEFAULT 'Policy',
    version         TEXT DEFAULT '1.0',
    status          TEXT DEFAULT 'Draft',
    owner           TEXT DEFAULT '',
    approver        TEXT DEFAULT '',
    effective_date  TEXT,
    review_date     TEXT,
    location        TEXT DEFAULT '',
    comments        TEXT DEFAULT '',
    body            TEXT DEFAULT '',
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- ── ARIA: Document Templates (branding) ────────────────────────────────────
CREATE TABLE IF NOT EXISTS aria_doc_templates (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    description     TEXT DEFAULT '',
    doc_type        TEXT DEFAULT 'Policy',
    file_path       TEXT NOT NULL,
    file_name       TEXT NOT NULL,
    file_size       INTEGER DEFAULT 0,
    logo_path       TEXT,
    is_default      INTEGER DEFAULT 0,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ARIA: an organization's logo library. Clean PNG files named by their SHA-256 live under the template folder;
-- every member of the organization may pick one for a template (plans/2026-11-aria-template-build-ledger.md, D10).
CREATE TABLE IF NOT EXISTS aria_logos (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id          INTEGER NOT NULL REFERENCES organizations(id),
    sha256          TEXT NOT NULL,
    name            TEXT NOT NULL,
    source          TEXT NOT NULL DEFAULT 'uploaded' CHECK(source IN ('uploaded','template')),
    width_mm        INTEGER NOT NULL DEFAULT 40,
    is_active       INTEGER NOT NULL DEFAULT 1,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now')),
    UNIQUE(org_id, sha256)
);

-- ── ARIA: Document Revisions (version chain) ──────────────────────────────
CREATE TABLE IF NOT EXISTS aria_doc_revisions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id     INTEGER NOT NULL REFERENCES aria_documents(id) ON DELETE CASCADE,
    version         TEXT NOT NULL,
    file_path       TEXT,
    file_name       TEXT,
    file_size       INTEGER DEFAULT 0,
    revision_type   TEXT DEFAULT 'manual',
    notes           TEXT,
    uploaded_by     INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_aria_revisions_doc ON aria_doc_revisions(document_id);

-- ── ARIA: Risks ─────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS aria_risks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    risk_id         TEXT UNIQUE NOT NULL,
    framework       TEXT NOT NULL,
    control_ref     TEXT,
    description     TEXT NOT NULL,
    category        TEXT,
    likelihood      INTEGER DEFAULT 3,
    impact          INTEGER DEFAULT 3,
    owner           TEXT DEFAULT '',
    mitigation      TEXT DEFAULT '',
    status          TEXT DEFAULT 'Open',
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- ── ARIA: Ask ARIA (FTS5 search index + Q&A log) ──────────────────────────
CREATE TABLE IF NOT EXISTS aria_ask_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER,
    username    TEXT,
    question    TEXT,
    answer      TEXT,
    covered     INTEGER DEFAULT 1,
    citations   TEXT,
    latency_ms  INTEGER,
    created_at  TEXT DEFAULT CURRENT_TIMESTAMP
);

-- ── ARIA: Cross-Framework Control Mappings (IMS) ────────────────────────────
-- Links equivalent controls across different frameworks so that evidence or
-- policies generated for one can be reused to satisfy the other (IMS concept).
CREATE TABLE IF NOT EXISTS aria_control_mappings (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    source_framework_id INTEGER NOT NULL REFERENCES frameworks(id) ON DELETE CASCADE,
    source_control_id   INTEGER NOT NULL REFERENCES controls(id)   ON DELETE CASCADE,
    target_framework_id INTEGER NOT NULL REFERENCES frameworks(id) ON DELETE CASCADE,
    target_control_id   INTEGER NOT NULL REFERENCES controls(id)   ON DELETE CASCADE,
    mapping_type        TEXT DEFAULT 'equivalent',
    notes               TEXT,
    confidence          REAL DEFAULT 1.0,
    created_by          INTEGER REFERENCES users(id),
    created_at          TEXT DEFAULT (datetime('now')),
    UNIQUE(source_control_id, target_control_id)
);
CREATE INDEX IF NOT EXISTS idx_acm_source ON aria_control_mappings(source_framework_id, source_control_id);
CREATE INDEX IF NOT EXISTS idx_acm_target ON aria_control_mappings(target_framework_id, target_control_id);

-- ── Governance Advisories (proactive daily briefing) ──────────────────────
CREATE TABLE IF NOT EXISTS governance_advisories (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    briefing_date   TEXT NOT NULL,
    severity        TEXT DEFAULT 'info',
    signal_key      TEXT NOT NULL,
    title           TEXT NOT NULL,
    detail          TEXT,
    link            TEXT,
    ai_narrative    TEXT,
    acknowledged_by INTEGER,
    acknowledged_at TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    UNIQUE(briefing_date, signal_key)
);
CREATE INDEX IF NOT EXISTS idx_advisories_date ON governance_advisories(briefing_date);

-- ── PLAN-35: ARIA policy authoring — drafts, immutable versions, approvals ──
-- Draft IDs are server-generated UUID strings (TEXT PK), not autoincrement:
-- they are addressed by clients before any integer identity would exist.
CREATE TABLE IF NOT EXISTS aria_policy_drafts (
    id                      TEXT PRIMARY KEY,
    org_id                  INTEGER NOT NULL REFERENCES organizations(id),
    business_unit_id        INTEGER REFERENCES business_units(id),
    owner_user_id           INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_by              INTEGER REFERENCES users(id) ON DELETE SET NULL,
    last_edited_by          INTEGER REFERENCES users(id) ON DELETE SET NULL,
    source_document_id      INTEGER REFERENCES aria_documents(id),
    base_version_id         INTEGER REFERENCES aria_policy_versions(id),
    copied_from_version_id  INTEGER REFERENCES aria_policy_versions(id),
    reserved_doc_id         TEXT,
    version_major           INTEGER CHECK(version_major IS NULL OR version_major >= 0),
    version_minor           INTEGER CHECK(version_minor IS NULL OR version_minor >= 0),
    content_kind            TEXT NOT NULL DEFAULT 'markdown' CHECK(content_kind IN ('markdown','uploaded_docx')),
    body                    TEXT,
    uploaded_source_path    TEXT,
    uploaded_source_sha256  TEXT,
    metadata_json           TEXT,
    author_user_ids_json    TEXT,
    identity_json           TEXT,
    state                   TEXT NOT NULL DEFAULT 'editing' CHECK(state IN ('editing','ready','committed','discarded','expired')),
    lock_version            INTEGER NOT NULL DEFAULT 1,
    body_sha256             TEXT,
    input_sha256            TEXT,
    template_id             INTEGER REFERENCES aria_doc_templates(id),
    build_id                TEXT,
    build_input_sha256      TEXT,
    template_sha256         TEXT,
    source_path             TEXT,
    branded_path            TEXT,
    preview_path            TEXT,
    template_snapshot_path  TEXT,
    source_sha256           TEXT,
    branded_sha256          TEXT,
    preview_sha256          TEXT,
    renderer_manifest_json  TEXT,
    renderer_manifest_sha256 TEXT,
    generation_request_id   TEXT,
    created_at              TEXT DEFAULT (datetime('now')),
    updated_at              TEXT DEFAULT (datetime('now')),
    expires_at              TEXT,
    committed_version_id    INTEGER REFERENCES aria_policy_versions(id),
    discarded_at            TEXT
);
CREATE INDEX IF NOT EXISTS idx_aria_drafts_owner_state ON aria_policy_drafts(org_id, owner_user_id, state, updated_at);
CREATE INDEX IF NOT EXISTS idx_aria_drafts_expiry ON aria_policy_drafts(state, expires_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_aria_drafts_generation_request ON aria_policy_drafts(org_id, created_by, generation_request_id) WHERE generation_request_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_aria_drafts_open_revision ON aria_policy_drafts(org_id, source_document_id) WHERE source_document_id IS NOT NULL AND state IN ('editing','ready');

-- Immutable content/artifact snapshot created once per confirmation. No
-- version-body update path exists at the service/API layer by design.
CREATE TABLE IF NOT EXISTS aria_policy_versions (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id                  INTEGER NOT NULL REFERENCES organizations(id),
    business_unit_id        INTEGER REFERENCES business_units(id),
    document_id             INTEGER NOT NULL REFERENCES aria_documents(id) ON DELETE RESTRICT,
    draft_id                TEXT UNIQUE REFERENCES aria_policy_drafts(id),
    base_version_id         INTEGER REFERENCES aria_policy_versions(id),
    version_major           INTEGER NOT NULL,
    version_minor           INTEGER NOT NULL,
    version                 TEXT NOT NULL,
    state                   TEXT NOT NULL CHECK(state IN ('draft','pending','approved','rejected','withdrawn','legacy')),
    origin                  TEXT NOT NULL CHECK(origin IN ('authored','uploaded','legacy')),
    body                    TEXT,
    metadata_json           TEXT,
    identity_json           TEXT,
    author_user_ids_json    TEXT,
    input_sha256            TEXT,
    source_sha256           TEXT,
    branded_sha256          TEXT,
    preview_sha256          TEXT,
    template_sha256         TEXT,
    build_id                TEXT,
    source_path             TEXT,
    branded_path            TEXT,
    preview_path            TEXT,
    template_snapshot_path  TEXT,
    template_id             INTEGER REFERENCES aria_doc_templates(id),
    renderer_manifest_json  TEXT,
    renderer_manifest_sha256 TEXT,
    created_by              INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at              TEXT DEFAULT (datetime('now')),
    approved_by             INTEGER REFERENCES users(id) ON DELETE SET NULL,
    approved_at             TEXT,
    lock_version            INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_aria_versions_doc_version ON aria_policy_versions(document_id, version);
CREATE INDEX IF NOT EXISTS idx_aria_versions_doc_created ON aria_policy_versions(org_id, document_id, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_aria_versions_open_candidate ON aria_policy_versions(document_id) WHERE state IN ('draft','pending');

-- Existing-policy intake keeps the submitted bytes and review decisions separate
-- from a policy's internal approval history. A suggestion is never coverage.
CREATE TABLE IF NOT EXISTS aria_policy_imports (
    id                    TEXT PRIMARY KEY,
    org_id                INTEGER NOT NULL REFERENCES organizations(id),
    business_unit_id      INTEGER REFERENCES business_units(id),
    uploaded_by           INTEGER NOT NULL REFERENCES users(id),
    file_name             TEXT NOT NULL,
    stored_path           TEXT NOT NULL,
    file_hash             TEXT NOT NULL,
    file_size             INTEGER NOT NULL,
    mime_type             TEXT NOT NULL,
    state                 TEXT NOT NULL DEFAULT 'needs_review' CHECK(state IN ('needs_review','registered','failed')),
    extracted_json        TEXT NOT NULL DEFAULT '{}',
    reviewed_json         TEXT,
    document_id           INTEGER REFERENCES aria_documents(id),
    policy_version_id     INTEGER REFERENCES aria_policy_versions(id),
    evidence_id           INTEGER REFERENCES evidence_items(id),
    external_status       TEXT NOT NULL DEFAULT 'unverified' CHECK(external_status IN ('unverified','verified')),
    external_approver     TEXT,
    external_approved_at  TEXT,
    external_proof        TEXT,
    external_source_sha256 TEXT,
    external_verified_by  INTEGER REFERENCES users(id),
    external_verified_at  TEXT,
    created_at            TEXT DEFAULT (datetime('now')),
    updated_at            TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_aria_policy_imports_scope ON aria_policy_imports(org_id, business_unit_id, state, created_at);
CREATE INDEX IF NOT EXISTS idx_aria_policy_imports_hash ON aria_policy_imports(org_id, file_hash);
DROP INDEX IF EXISTS uq_aria_policy_imports_document;
CREATE INDEX IF NOT EXISTS idx_aria_policy_imports_document ON aria_policy_imports(document_id) WHERE document_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS aria_policy_clause_links (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    import_id        TEXT NOT NULL REFERENCES aria_policy_imports(id) ON DELETE CASCADE,
    org_id           INTEGER NOT NULL REFERENCES organizations(id),
    control_id       INTEGER NOT NULL REFERENCES controls(id),
    anchor           TEXT NOT NULL,
    excerpt          TEXT NOT NULL,
    relationship     TEXT NOT NULL DEFAULT 'related' CHECK(relationship IN ('addresses','partially_addresses','related')),
    match_method     TEXT NOT NULL DEFAULT 'exact_reference' CHECK(match_method IN ('exact_reference','keyword_overlap','manual')),
    confidence       REAL NOT NULL DEFAULT 1.0,
    state            TEXT NOT NULL DEFAULT 'candidate' CHECK(state IN ('candidate','confirmed','rejected')),
    decided_by       INTEGER REFERENCES users(id),
    decided_at       TEXT,
    created_at       TEXT DEFAULT (datetime('now')),
    UNIQUE(import_id, control_id, anchor)
);
CREATE INDEX IF NOT EXISTS idx_aria_policy_clause_control ON aria_policy_clause_links(control_id, state);
CREATE TABLE IF NOT EXISTS aria_policy_renditions (
    id                    TEXT PRIMARY KEY,
    org_id                INTEGER NOT NULL REFERENCES organizations(id),
    business_unit_id      INTEGER REFERENCES business_units(id),
    import_id             TEXT NOT NULL REFERENCES aria_policy_imports(id),
    source_version_id     INTEGER NOT NULL REFERENCES aria_policy_versions(id),
    output_path           TEXT NOT NULL,
    output_sha256         TEXT NOT NULL,
    retained_pages_sha256 TEXT NOT NULL,
    first_body_page       INTEGER NOT NULL,
    state                 TEXT NOT NULL DEFAULT 'pending_review' CHECK(state IN ('pending_review','approved','rejected')),
    prepared_by           INTEGER NOT NULL REFERENCES users(id),
    reviewed_by           INTEGER REFERENCES users(id),
    reviewed_at           TEXT,
    review_note           TEXT,
    evidence_id           INTEGER REFERENCES evidence_items(id),
    created_at            TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_aria_policy_renditions_import ON aria_policy_renditions(org_id,import_id,created_at);

-- Named, per-round approval. A pending row is the live decision surface;
-- approved/rejected/withdrawn rows are permanent history, never reset.
CREATE TABLE IF NOT EXISTS aria_document_approvals (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id                   INTEGER NOT NULL REFERENCES organizations(id),
    business_unit_id         INTEGER REFERENCES business_units(id),
    document_id              INTEGER NOT NULL REFERENCES aria_documents(id) ON DELETE RESTRICT,
    policy_version_id        INTEGER NOT NULL REFERENCES aria_policy_versions(id) ON DELETE RESTRICT,
    round_number             INTEGER NOT NULL,
    approver_id              INTEGER REFERENCES users(id) ON DELETE SET NULL,
    requested_by             INTEGER REFERENCES users(id) ON DELETE SET NULL,
    approver_identity_json   TEXT,
    requester_identity_json  TEXT,
    status                   TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected','withdrawn')),
    submitted_version        TEXT,
    submitted_input_sha256   TEXT,
    submitted_branded_sha256 TEXT,
    submitted_preview_sha256 TEXT,
    request_note             TEXT,
    requested_at             TEXT DEFAULT (datetime('now')),
    decision_by              INTEGER REFERENCES users(id) ON DELETE SET NULL,
    decision_identity_json   TEXT,
    decided_at               TEXT,
    comments                 TEXT DEFAULT '',
    request_id               TEXT NOT NULL,
    lock_version             INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_aria_approvals_request ON aria_document_approvals(org_id, requested_by, request_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_aria_approvals_round ON aria_document_approvals(policy_version_id, round_number);
CREATE UNIQUE INDEX IF NOT EXISTS uq_aria_approvals_one_pending ON aria_document_approvals(document_id) WHERE status='pending';
CREATE INDEX IF NOT EXISTS idx_aria_approvals_approver ON aria_document_approvals(org_id, approver_id, status);
CREATE INDEX IF NOT EXISTS idx_aria_approvals_document ON aria_document_approvals(document_id, requested_at);

-- Singleton document-number allocator. No org/BU field: it is infrastructure
-- shared by every document-creation path, replacing MAX()+1 races.
CREATE TABLE IF NOT EXISTS aria_document_number_sequence (
    id          INTEGER PRIMARY KEY CHECK(id=1),
    next_value  INTEGER NOT NULL
);

-- Retryable, lease-claimed publication of an approved version into
-- Evidence Vault / GRID / search. Created once per approval, never reused.
CREATE TABLE IF NOT EXISTS aria_policy_publication_jobs (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id             INTEGER NOT NULL REFERENCES organizations(id),
    business_unit_id   INTEGER REFERENCES business_units(id),
    policy_version_id  INTEGER NOT NULL UNIQUE REFERENCES aria_policy_versions(id) ON DELETE RESTRICT,
    document_id        INTEGER NOT NULL REFERENCES aria_documents(id) ON DELETE RESTRICT,
    publication_key    TEXT NOT NULL UNIQUE,
    state              TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','running','complete','failed')),
    attempts           INTEGER NOT NULL DEFAULT 0,
    next_attempt_at    TEXT,
    lease_until        TEXT,
    lease_token        TEXT,
    last_error         TEXT,
    event_id           INTEGER,
    created_at         TEXT DEFAULT (datetime('now')),
    updated_at         TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_aria_publication_jobs_due ON aria_policy_publication_jobs(state, next_attempt_at);

-- PLAN-35 T11 review fix: a small, generic, cross-process lease lock.
-- The production systemd unit runs multiple Uvicorn workers
-- (scripts/deploy.py), each starting its own APScheduler instance;
-- max_instances=1 on a job only prevents that ONE process's scheduler
-- from overlapping a slow run with its own next tick, not from another
-- worker's separate scheduler running the same job at the same time.
-- ARIA's retention sweep (modules/aria/scheduler.py) is the first and
-- only adopter today, but the table and helper (database.py's
-- try_acquire_scheduler_lock) are deliberately not ARIA-specific, so the
-- other nine module schedulers sharing this exact multi-worker exposure
-- can adopt the same lock later without a new table.
CREATE TABLE IF NOT EXISTS scheduler_locks (
    lock_name     TEXT PRIMARY KEY,
    locked_until  TEXT NOT NULL,
    locked_by     TEXT
);
"""

_GRID_TABLES = """
-- ── GRID: Audits ────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS grid_audits (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    framework_id    INTEGER,
    audit_type      TEXT DEFAULT 'External',
    auditor         TEXT,
    lead_id         INTEGER REFERENCES users(id),
    start_date      TEXT,
    end_date        TEXT,
    audit_date      TEXT,
    status          TEXT DEFAULT 'Planning',
    scope           TEXT DEFAULT '',
    objective       TEXT DEFAULT '',
    criteria        TEXT DEFAULT '',
    methodology     TEXT DEFAULT '',
    conclusion      TEXT DEFAULT '',
    first_signed_at TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── GRID: Controls ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS grid_controls (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    audit_id        INTEGER NOT NULL REFERENCES grid_audits(id),
    framework_id    INTEGER,
    control_id      TEXT,
    name            TEXT NOT NULL,
    description     TEXT,
    risk_level      TEXT DEFAULT 'Medium',
    status          TEXT DEFAULT 'Not Started',
    assignee_id     INTEGER REFERENCES users(id),
    due_date        TEXT,
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── GRID: Evidence Items ────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS grid_evidence_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    control_id      INTEGER NOT NULL REFERENCES grid_controls(id),
    name            TEXT NOT NULL,
    description     TEXT,
    required        INTEGER DEFAULT 1
);

-- ── GRID: Evidence Files ────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS grid_evidence_files (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    evidence_item_id INTEGER REFERENCES grid_evidence_items(id),
    control_id      INTEGER NOT NULL REFERENCES grid_controls(id),
    filename        TEXT NOT NULL,
    original_name   TEXT NOT NULL,
    file_path       TEXT NOT NULL,
    file_size       INTEGER,
    mime_type       TEXT,
    uploaded_by     INTEGER REFERENCES users(id),
    status          TEXT DEFAULT 'Uploaded',
    approved_by     INTEGER REFERENCES users(id),
    approved_at     TEXT,
    version         INTEGER DEFAULT 1,
    expires_at      TEXT,
    expiry_notified INTEGER DEFAULT 0,
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── GRID: Evidence Versions (audit trail for re-uploads) ────────────────────
CREATE TABLE IF NOT EXISTS grid_evidence_versions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    evidence_id     INTEGER NOT NULL REFERENCES grid_evidence_files(id) ON DELETE CASCADE,
    version         INTEGER NOT NULL,
    filename        TEXT NOT NULL,
    original_name   TEXT NOT NULL,
    file_path       TEXT NOT NULL,
    file_size       INTEGER,
    mime_type       TEXT,
    uploaded_by     INTEGER REFERENCES users(id),
    status          TEXT,
    approved_by     INTEGER REFERENCES users(id),
    approved_at     TEXT,
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

-- Historical module references that have been reconciled to the Vault.
-- Source bytes are retained until a separately reviewed cleanup.
CREATE TABLE IF NOT EXISTS evidence_file_crosswalk (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id          INTEGER NOT NULL REFERENCES organizations(id),
    module          TEXT NOT NULL,
    source_id       INTEGER NOT NULL,
    legacy_path     TEXT,
    source_hash     TEXT,
    vault_evidence_id INTEGER NOT NULL REFERENCES evidence_items(id),
    migrated_by     INTEGER REFERENCES users(id),
    migrated_at     TEXT DEFAULT (datetime('now')),
    UNIQUE (org_id, module, source_id)
);

-- ── GRID: Audit Timeline ────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS grid_timeline (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    audit_id        INTEGER NOT NULL REFERENCES grid_audits(id),
    title           TEXT NOT NULL,
    date            TEXT NOT NULL,
    status          TEXT DEFAULT 'Pending',
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── GRID: Reminders ─────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS grid_reminders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    control_id      INTEGER REFERENCES grid_controls(id),
    audit_id        INTEGER REFERENCES grid_audits(id),
    user_id         INTEGER NOT NULL REFERENCES users(id),
    frequency       TEXT DEFAULT 'weekly',
    last_sent       TEXT,
    active          INTEGER DEFAULT 1
);

-- ── GRID: AI Suggestions ────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS grid_ai_suggestions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    control_id      INTEGER REFERENCES grid_controls(id),
    audit_id        INTEGER REFERENCES grid_audits(id),
    suggestion_type TEXT,
    content         TEXT,
    status          TEXT DEFAULT 'Pending',
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── GRID: Non-Conformances ──────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS grid_non_conformances (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    audit_id        INTEGER NOT NULL REFERENCES grid_audits(id),
    control_id      INTEGER REFERENCES grid_controls(id),
    title           TEXT NOT NULL,
    description     TEXT,
    severity        TEXT DEFAULT 'minor',
    status          TEXT DEFAULT 'open',
    assigned_to     INTEGER REFERENCES users(id),
    root_cause      TEXT,
    corrective_action TEXT,
    due_date        TEXT,
    closed_at       TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── GRID: NC-Evidence Links (corrective action proof) ─────────────────────
CREATE TABLE IF NOT EXISTS grid_nc_evidence (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    nc_id           INTEGER NOT NULL REFERENCES grid_non_conformances(id) ON DELETE CASCADE,
    evidence_file_id INTEGER NOT NULL REFERENCES grid_evidence_files(id) ON DELETE CASCADE,
    linked_by       INTEGER REFERENCES users(id),
    notes           TEXT,
    linked_at       TEXT DEFAULT (datetime('now')),
    UNIQUE(nc_id, evidence_file_id)
);

-- ── GRID: Reports (persisted generated reports) ─────────────────────────
CREATE TABLE IF NOT EXISTS grid_reports (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    audit_id        INTEGER NOT NULL REFERENCES grid_audits(id) ON DELETE CASCADE,
    report_type     TEXT NOT NULL DEFAULT 'pdf',
    title           TEXT NOT NULL,
    filename        TEXT NOT NULL,
    file_path       TEXT NOT NULL,
    file_size       INTEGER DEFAULT 0,
    notes           TEXT,
    generated_by    INTEGER REFERENCES users(id),
    generated_at    TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_grid_reports_audit ON grid_reports(audit_id);

-- ── GRID: Audit Sign-offs ───────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS grid_audit_signoffs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    audit_id        INTEGER NOT NULL REFERENCES grid_audits(id) ON DELETE CASCADE,
    role            TEXT NOT NULL,
    user_id         INTEGER NOT NULL REFERENCES users(id),
    comment         TEXT,
    signed_at       TEXT DEFAULT (datetime('now')),
    UNIQUE(audit_id, role)
);
CREATE INDEX IF NOT EXISTS idx_grid_signoffs_audit ON grid_audit_signoffs(audit_id);

-- ── GRID: Respondent assignments (plan 24, CISO 03) ────────────────────
-- An audit lead hands a few controls of one audit to a named person, who answers them and chooses proof from the Vault;
-- a named reviewer accepts or returns each answer. The assignment opens only its own controls to that person.
CREATE TABLE IF NOT EXISTS grid_assignments (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id           INTEGER,
    audit_id         INTEGER NOT NULL REFERENCES grid_audits(id) ON DELETE CASCADE,
    business_unit_id INTEGER,
    title            TEXT NOT NULL,
    instructions     TEXT NOT NULL DEFAULT '',
    assignee_id      INTEGER NOT NULL REFERENCES users(id),
    reviewer_id      INTEGER NOT NULL REFERENCES users(id),
    due_date         TEXT NOT NULL,
    state            TEXT NOT NULL DEFAULT 'draft'
                     CHECK(state IN ('draft','in_progress','submitted','changes_requested','closed','cancelled')),
    version          INTEGER NOT NULL DEFAULT 1,
    created_by       INTEGER NOT NULL REFERENCES users(id),
    created_at       TEXT NOT NULL,
    launched_at      TEXT,
    submitted_at     TEXT,
    closed_at        TEXT,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_grid_assignments_audit ON grid_assignments(audit_id, state);
CREATE INDEX IF NOT EXISTS idx_grid_assignments_people ON grid_assignments(assignee_id, reviewer_id, state);
CREATE TABLE IF NOT EXISTS grid_assignment_items (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    assignment_id    INTEGER NOT NULL REFERENCES grid_assignments(id) ON DELETE CASCADE,
    control_id       INTEGER NOT NULL REFERENCES grid_controls(id) ON DELETE CASCADE,
    -- NULL once the assignment closes. The unique index is the final arbiter when two leads race.
    active_control_id INTEGER,
    response         TEXT NOT NULL DEFAULT '',
    observation      TEXT NOT NULL DEFAULT '',
    review_state     TEXT NOT NULL DEFAULT 'unreviewed'
                     CHECK(review_state IN ('unreviewed','changes_requested','resubmitted','accepted')),
    review_note      TEXT,
    reviewed_by      INTEGER REFERENCES users(id),
    reviewed_at      TEXT,
    updated_at       TEXT,
    UNIQUE(assignment_id, control_id)
);
CREATE INDEX IF NOT EXISTS idx_grid_assignment_items_control ON grid_assignment_items(control_id);
CREATE TABLE IF NOT EXISTS grid_assignment_proof (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id          INTEGER NOT NULL REFERENCES grid_assignment_items(id) ON DELETE CASCADE,
    evidence_id      INTEGER NOT NULL,
    evidence_version INTEGER,
    file_hash        TEXT,
    link_id          INTEGER,
    created_link     INTEGER NOT NULL DEFAULT 0,
    added_by         INTEGER NOT NULL REFERENCES users(id),
    added_at         TEXT NOT NULL,
    removed_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_grid_assignment_proof_item ON grid_assignment_proof(item_id);
CREATE TABLE IF NOT EXISTS grid_assignment_events (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    assignment_id    INTEGER NOT NULL REFERENCES grid_assignments(id) ON DELETE CASCADE,
    item_id          INTEGER,
    actor_id         INTEGER NOT NULL REFERENCES users(id),
    action           TEXT NOT NULL,
    detail           TEXT,
    created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_grid_assignment_events ON grid_assignment_events(assignment_id, id);

-- ── GRID: the team of one audit (audit workflow plan, A2) ──────────────────
-- Who works on an audit. An internal auditor works only on the audits they are on (or on a control assigned to them);
-- an external auditor reads only the audits they are on. An Audit Lead keeps unit-wide rights. The audit's lead_id
-- is added as the lead when the audit is created, and once per schema for older audits.
CREATE TABLE IF NOT EXISTS grid_audit_team (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    audit_id         INTEGER NOT NULL REFERENCES grid_audits(id) ON DELETE CASCADE,
    user_id          INTEGER NOT NULL REFERENCES users(id),
    team_role        TEXT NOT NULL CHECK(team_role IN ('lead','auditor','external')),
    added_by         INTEGER REFERENCES users(id),
    added_at         TEXT NOT NULL,
    UNIQUE(audit_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_grid_audit_team_user ON grid_audit_team(user_id, audit_id);

-- ── GRID: what happened to a finding, and the discussion on it (audit workflow plan, B1 and B2) ──────────────────
-- One event row per change, written in the same transaction as the change. Edits name the field, never the old text.
CREATE TABLE IF NOT EXISTS grid_nc_events (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    nc_id            INTEGER NOT NULL REFERENCES grid_non_conformances(id) ON DELETE CASCADE,
    actor_id         INTEGER REFERENCES users(id),
    action           TEXT NOT NULL,
    from_value       TEXT,
    to_value         TEXT,
    detail           TEXT,
    created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_grid_nc_events ON grid_nc_events(nc_id, id);
CREATE TABLE IF NOT EXISTS grid_nc_comments (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    nc_id            INTEGER NOT NULL REFERENCES grid_non_conformances(id) ON DELETE CASCADE,
    user_id          INTEGER REFERENCES users(id),
    content          TEXT NOT NULL,
    created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_grid_nc_comments ON grid_nc_comments(nc_id, id);
-- Mentions are person IDs, separate from comment prose. Notifications are sent
-- only after checking current access to the finding.
CREATE TABLE IF NOT EXISTS grid_nc_mentions (
    comment_id       INTEGER NOT NULL REFERENCES grid_nc_comments(id) ON DELETE CASCADE,
    user_id          INTEGER NOT NULL REFERENCES users(id),
    PRIMARY KEY (comment_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_grid_nc_mentions_user ON grid_nc_mentions(user_id, comment_id);

-- ── GRID: Reusing an earlier audit (plan 25, CISO 02) ──────────────────
-- An audit lead applies reviewed answers and current proof from an earlier audit to this one, as suggestions the
-- target still reviews. A decision keeps who, when, both snapshots and what it created, so it can be undone while
-- nothing it created has been reviewed.
CREATE TABLE IF NOT EXISTS grid_reuse_decisions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id           INTEGER,
    target_audit_id  INTEGER NOT NULL REFERENCES grid_audits(id) ON DELETE CASCADE,
    source_audit_id  INTEGER NOT NULL,
    applied_by       INTEGER NOT NULL REFERENCES users(id),
    applied_at       TEXT NOT NULL,
    undone_by        INTEGER REFERENCES users(id),
    undone_at        TEXT,
    undo_reason      TEXT
);
CREATE INDEX IF NOT EXISTS idx_grid_reuse_decisions_target ON grid_reuse_decisions(target_audit_id, id);
CREATE TABLE IF NOT EXISTS grid_reuse_rows (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id       INTEGER NOT NULL REFERENCES grid_reuse_decisions(id) ON DELETE CASCADE,
    target_control_id INTEGER NOT NULL,
    source_control_id INTEGER NOT NULL,
    relation          TEXT NOT NULL CHECK(relation IN ('full','partial')),
    basis             TEXT NOT NULL,
    mapping_id        INTEGER,
    fingerprint       TEXT NOT NULL,
    source_snapshot   TEXT NOT NULL,
    target_before     TEXT NOT NULL,
    link_ids          TEXT NOT NULL DEFAULT '[]',
    comment_id        INTEGER
);
CREATE INDEX IF NOT EXISTS idx_grid_reuse_rows_target ON grid_reuse_rows(target_control_id, source_control_id);

-- ── GRID: Policy Requests (GRID→ARIA cross-module) ─────────────────────
CREATE TABLE IF NOT EXISTS grid_policy_requests (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    audit_id        INTEGER NOT NULL REFERENCES grid_audits(id) ON DELETE CASCADE,
    control_id      INTEGER REFERENCES grid_controls(id),
    framework_name  TEXT NOT NULL,
    control_ref     TEXT,
    title           TEXT NOT NULL,
    description     TEXT,
    requested_by    INTEGER NOT NULL REFERENCES users(id),
    status          TEXT DEFAULT 'pending',
    aria_document_id INTEGER,
    resolved_at     TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_grid_policy_req_audit ON grid_policy_requests(audit_id);

-- ── GRID: Frameworks ───────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS grid_frameworks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    description     TEXT,
    color           TEXT DEFAULT '#4f8ef7',
    type            TEXT DEFAULT 'Security',
    active          INTEGER DEFAULT 1,
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── Canonical Vendor Registry (shared identity across all modules) ────────
CREATE TABLE IF NOT EXISTS canonical_vendors (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    contact_name    TEXT,
    contact_email   TEXT,
    website         TEXT,
    country         TEXT,
    services        TEXT,
    risk_level      TEXT DEFAULT 'medium',
    status          TEXT DEFAULT 'active',
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_canonical_vendors_name ON canonical_vendors(lower(trim(name)));

-- ── Canonical Control Registry (shared identity across all modules) ───────
CREATE TABLE IF NOT EXISTS canonical_controls (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    ref                 TEXT,
    title               TEXT NOT NULL,
    description         TEXT,
    owner_user_id       INTEGER REFERENCES users(id) ON DELETE SET NULL,
    automation          TEXT DEFAULT 'manual',
    test_frequency_days INTEGER,
    last_tested_at      TEXT,
    business_unit_id    INTEGER,
    is_active           INTEGER DEFAULT 1,
    created_at          TEXT DEFAULT (datetime('now')),
    updated_at          TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_canonical_controls_title ON canonical_controls(lower(trim(title)));

-- ── Control Effectiveness Scores (T1.3) ─────────────────────────────────────
CREATE TABLE IF NOT EXISTS control_effectiveness_scores (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    control_id           INTEGER NOT NULL REFERENCES canonical_controls(id) ON DELETE CASCADE,
    score                INTEGER NOT NULL DEFAULT 0,
    evidence_uploaded    INTEGER DEFAULT 0,
    evidence_valid       INTEGER DEFAULT 0,
    audit_passed         INTEGER DEFAULT 0,
    tested_recently      INTEGER DEFAULT 0,
    owner_reviewed       INTEGER DEFAULT 0,
    automated            INTEGER DEFAULT 0,
    no_recent_incidents  INTEGER DEFAULT 0,
    scored_at            TEXT DEFAULT (datetime('now')),
    UNIQUE(control_id)
);
CREATE INDEX IF NOT EXISTS idx_ces_control ON control_effectiveness_scores(control_id);

-- ── GRID: Vendors
CREATE TABLE IF NOT EXISTS grid_vendors (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    contact_name    TEXT,
    contact_email   TEXT,
    services        TEXT,
    risk_level      TEXT DEFAULT 'medium',
    status          TEXT DEFAULT 'active',
    frameworks      TEXT,
    contract_expiry TEXT,
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── GRID: Vendor Assessments ───────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS grid_vendor_assessments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    vendor_id       INTEGER NOT NULL REFERENCES grid_vendors(id),
    assessment_date TEXT DEFAULT (date('now')),
    score           INTEGER,
    findings        TEXT,
    action_required TEXT,
    assessed_by     INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── GRID: Approvals ────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS grid_approvals (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    evidence_id     INTEGER NOT NULL REFERENCES grid_evidence_files(id),
    stage           INTEGER DEFAULT 1,
    approver_id     INTEGER REFERENCES users(id),
    status          TEXT DEFAULT 'pending',
    comments        TEXT,
    decided_at      TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── GRID: Control Mappings ─────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS grid_control_mappings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source_control_id INTEGER NOT NULL REFERENCES grid_controls(id),
    target_control_id INTEGER NOT NULL REFERENCES grid_controls(id),
    mapping_type    TEXT DEFAULT 'equivalent',
    confidence      REAL,
    created_at      TEXT DEFAULT (datetime('now')),
    UNIQUE(source_control_id, target_control_id)
);

-- ── GRID: Share Links ──────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS grid_share_links (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    audit_id        INTEGER NOT NULL REFERENCES grid_audits(id),
    token           TEXT UNIQUE NOT NULL,
    created_by      INTEGER REFERENCES users(id),
    auditor_email   TEXT,
    expires_at      TEXT,
    access_count    INTEGER DEFAULT 0,
    active          INTEGER DEFAULT 1,
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── GRID: Control Comments ─────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS grid_control_comments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    control_id      INTEGER NOT NULL REFERENCES grid_controls(id),
    user_id         INTEGER REFERENCES users(id),
    content         TEXT NOT NULL,
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── GRID: Compliance Scores ────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS grid_compliance_scores (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    audit_id        INTEGER NOT NULL REFERENCES grid_audits(id),
    score           INTEGER,
    details         TEXT,
    total_controls  INTEGER DEFAULT 0,
    complete_controls INTEGER DEFAULT 0,
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── GRID: Digest Subscriptions ────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS grid_digest_subscriptions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER REFERENCES users(id),
    email           TEXT NOT NULL,
    name            TEXT,
    audit_ids       TEXT DEFAULT 'all',
    active          INTEGER DEFAULT 1,
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── GRID: Remote Audit Sessions ────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS grid_remote_sessions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    audit_id        INTEGER REFERENCES grid_audits(id),
    title           TEXT NOT NULL,
    description     TEXT,
    session_type    TEXT DEFAULT 'video',
    status          TEXT DEFAULT 'scheduled',
    scheduled_start TEXT,
    scheduled_end   TEXT,
    actual_start    TEXT,
    actual_end      TEXT,
    meeting_link    TEXT,
    auditor_id      INTEGER REFERENCES users(id),
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS grid_remote_participants (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id      INTEGER NOT NULL REFERENCES grid_remote_sessions(id),
    user_id         INTEGER REFERENCES users(id),
    external_name   TEXT,
    external_email  TEXT,
    role            TEXT DEFAULT 'auditee',
    joined_at       TEXT,
    left_at         TEXT
);

CREATE TABLE IF NOT EXISTS grid_remote_findings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id      INTEGER NOT NULL REFERENCES grid_remote_sessions(id),
    control_id      INTEGER REFERENCES grid_controls(id),
    finding_type    TEXT DEFAULT 'observation',
    severity        TEXT DEFAULT 'minor',
    title           TEXT NOT NULL,
    description     TEXT,
    evidence_ref    TEXT,
    raised_by       INTEGER REFERENCES users(id),
    status          TEXT DEFAULT 'open',
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS grid_remote_notes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id      INTEGER NOT NULL REFERENCES grid_remote_sessions(id),
    user_id         INTEGER REFERENCES users(id),
    content         TEXT NOT NULL,
    timestamp_offset INTEGER,
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_grid_remote_sessions_audit ON grid_remote_sessions(audit_id);
CREATE INDEX IF NOT EXISTS idx_grid_remote_findings_session ON grid_remote_findings(session_id);
"""

_BCM_TABLES = """
-- ── BCM: BIA Records ────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bcm_bia_records (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    process_name            TEXT NOT NULL,
    department              TEXT,
    owner                   TEXT,
    description             TEXT,
    rto_hours               INTEGER,
    rpo_hours               INTEGER,
    financial_impact_per_day REAL,
    operational_impact      INTEGER,
    reputational_impact     INTEGER,
    regulatory_impact       INTEGER,
    criticality             TEXT,
    dependencies            TEXT,
    created_at              TEXT DEFAULT (datetime('now')),
    updated_at              TEXT DEFAULT (datetime('now'))
);

-- ── BCM: Risks ──────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bcm_risks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    category        TEXT,
    description     TEXT,
    likelihood      INTEGER,
    impact          INTEGER,
    score           INTEGER,
    treatment       TEXT,
    mitigation      TEXT,
    owner           TEXT,
    status          TEXT DEFAULT 'open',
    due_date        TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- ── BCM: Continuity Plans ───────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bcm_plans (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    plan_type       TEXT,
    department      TEXT,
    scope           TEXT,
    owner           TEXT,
    version         TEXT DEFAULT '1.0',
    status          TEXT DEFAULT 'draft',
    content         TEXT,
    description     TEXT,
    review_frequency TEXT,
    last_reviewed   TEXT,
    next_review     TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- ── BCM: Incidents ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bcm_incidents (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    description     TEXT,
    severity        TEXT,
    status          TEXT DEFAULT 'open',
    commander       TEXT,
    affected_systems TEXT,
    impact          TEXT,
    assigned_to     TEXT,
    declared_at     TEXT,
    started_at      TEXT DEFAULT (datetime('now')),
    resolved_at     TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS bcm_incident_updates (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id     INTEGER NOT NULL REFERENCES bcm_incidents(id) ON DELETE CASCADE,
    author          TEXT,
    note            TEXT NOT NULL,
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── BCM: Exercises ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bcm_exercises (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    type            TEXT,
    scenario        TEXT,
    plan_id         INTEGER REFERENCES bcm_plans(id),
    scheduled_date  TEXT,
    duration_minutes INTEGER,
    facilitator     TEXT,
    participants    TEXT,
    objectives      TEXT,
    status          TEXT DEFAULT 'planned',
    outcome         TEXT,
    aar_summary     TEXT,
    aar_strengths   TEXT,
    aar_improvements TEXT,
    aar_actions     TEXT,
    org_id          INTEGER REFERENCES organizations(id),
    business_unit_id INTEGER REFERENCES business_units(id),
    created_by_id   INTEGER REFERENCES users(id),
    owner_id        INTEGER REFERENCES users(id),
    reviewer_id     INTEGER REFERENCES users(id),
    scenario_id     INTEGER,
    started_at      TEXT,
    completed_at    TEXT,
    closed_at       TEXT,
    cancelled_at    TEXT,
    aar_results     TEXT,
    aar_gaps        TEXT,
    aar_lessons     TEXT,
    objectives_met  INTEGER,
    objectives_total INTEGER,
    effectiveness_score INTEGER,
    aar_signed_off_by INTEGER REFERENCES users(id),
    aar_signed_off_at TEXT,
    report_json     TEXT,
    report_hash     TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS bcm_exercise_readiness (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    exercise_id     INTEGER NOT NULL REFERENCES bcm_exercises(id) ON DELETE CASCADE,
    label           TEXT NOT NULL,
    is_done         INTEGER DEFAULT 0,
    confirmed_by    INTEGER REFERENCES users(id),
    confirmed_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_bcm_ex_ready ON bcm_exercise_readiness(exercise_id);

CREATE TABLE IF NOT EXISTS bcm_exercise_participants (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    exercise_id     INTEGER NOT NULL REFERENCES bcm_exercises(id) ON DELETE CASCADE,
    user_id         INTEGER NOT NULL REFERENCES users(id),
    role            TEXT NOT NULL,
    confirmed_at    TEXT,
    UNIQUE(exercise_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_bcm_ex_participant ON bcm_exercise_participants(exercise_id);

CREATE TABLE IF NOT EXISTS bcm_exercise_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    exercise_id     INTEGER NOT NULL REFERENCES bcm_exercises(id) ON DELETE CASCADE,
    event_type      TEXT NOT NULL,
    note            TEXT NOT NULL,
    occurred_at     TEXT NOT NULL,
    logged_by       INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bcm_ex_events ON bcm_exercise_events(exercise_id, occurred_at);

CREATE TABLE IF NOT EXISTS bcm_exercise_actions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    exercise_id     INTEGER NOT NULL REFERENCES bcm_exercises(id) ON DELETE CASCADE,
    task_id         INTEGER NOT NULL UNIQUE REFERENCES task_board(id),
    evidence_id     INTEGER REFERENCES evidence_items(id),
    verified_by     INTEGER REFERENCES users(id),
    verified_at     TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bcm_ex_actions ON bcm_exercise_actions(exercise_id);

-- ── BCM: Vendors ────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bcm_vendors (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    category        TEXT,
    service_provided TEXT,
    owner           TEXT,
    contact_name    TEXT,
    contact_email   TEXT,
    contact_phone   TEXT,
    criticality     TEXT,
    tier            INTEGER DEFAULT 3,
    data_sensitivity TEXT,
    sla             TEXT,
    contract_renewal TEXT,
    risk_score      INTEGER,
    status          TEXT DEFAULT 'active',
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS bcm_vendor_assessments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    vendor_id       INTEGER NOT NULL REFERENCES bcm_vendors(id) ON DELETE CASCADE,
    assessed_on     TEXT DEFAULT (date('now')),
    assessor        TEXT,
    score           INTEGER,
    summary         TEXT,
    findings        TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── BCM: Dependency Graph — Nodes ───────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bcm_dependency_nodes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    node_type       TEXT NOT NULL,
    name            TEXT NOT NULL,
    description     TEXT,
    criticality     TEXT,
    ref_table       TEXT,
    ref_id          INTEGER,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- ── BCM: Dependency Graph — Edges ───────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bcm_dependency_edges (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id       INTEGER NOT NULL REFERENCES bcm_dependency_nodes(id) ON DELETE CASCADE,
    target_id       INTEGER NOT NULL REFERENCES bcm_dependency_nodes(id) ON DELETE CASCADE,
    label           TEXT,
    strength        INTEGER DEFAULT 3,
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bcm_dep_edges_src ON bcm_dependency_edges(source_id);
CREATE INDEX IF NOT EXISTS idx_bcm_dep_edges_tgt ON bcm_dependency_edges(target_id);

-- ── BCM: Compliance Controls ────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bcm_compliance_controls (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    framework       TEXT NOT NULL,
    clause          TEXT NOT NULL,
    title           TEXT NOT NULL,
    description     TEXT,
    status          TEXT DEFAULT 'not_started',
    owner           TEXT,
    evidence_notes  TEXT,
    last_reviewed   TEXT,
    next_review     TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS bcm_compliance_evidence (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    control_id      INTEGER NOT NULL REFERENCES bcm_compliance_controls(id) ON DELETE CASCADE,
    title           TEXT NOT NULL,
    file_path       TEXT,
    file_type       TEXT,
    uploaded_by     TEXT,
    notes           TEXT,
    deleted_at      TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── BCM: Training Modules ──────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bcm_training_modules (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    description     TEXT,
    category        TEXT,
    required_roles  TEXT,
    duration_minutes INTEGER,
    owner           TEXT,
    content         TEXT,
    passing_score   INTEGER DEFAULT 80,
    renewal_months  INTEGER DEFAULT 12,
    status          TEXT DEFAULT 'active',
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS bcm_training_attestations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    module_id       INTEGER NOT NULL REFERENCES bcm_training_modules(id) ON DELETE CASCADE,
    user_id         INTEGER REFERENCES users(id),
    user_name       TEXT,
    user_email      TEXT,
    attested_at     TEXT DEFAULT (datetime('now')),
    signature       TEXT,
    score           INTEGER,
    ip              TEXT,
    user_agent      TEXT,
    expires_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_bcm_attest_module ON bcm_training_attestations(module_id);

-- ── BCM: Documents + RAG ───────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bcm_documents (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    source_kind     TEXT,
    filename        TEXT,
    mime            TEXT,
    bytes           INTEGER,
    uploaded_by     TEXT,
    tags            TEXT,
    content         TEXT,
    chunk_count     INTEGER DEFAULT 0,
    linked_plan_id  INTEGER REFERENCES bcm_plans(id) ON DELETE SET NULL,
    created_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS bcm_document_chunks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id     INTEGER NOT NULL REFERENCES bcm_documents(id) ON DELETE CASCADE,
    chunk_index     INTEGER NOT NULL,
    content         TEXT NOT NULL,
    token_count     INTEGER
);
CREATE INDEX IF NOT EXISTS idx_bcm_doc_chunks ON bcm_document_chunks(document_id);

CREATE TABLE IF NOT EXISTS bcm_document_queries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER,
    question        TEXT NOT NULL,
    answer          TEXT,
    cited_chunk_ids TEXT,
    provider        TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── BCM: Incident Command Console ──────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bcm_incident_actions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id     INTEGER NOT NULL REFERENCES bcm_incidents(id) ON DELETE CASCADE,
    title           TEXT NOT NULL,
    owner           TEXT,
    status          TEXT DEFAULT 'open',
    priority        TEXT DEFAULT 'normal',
    due_at          TEXT,
    completed_at    TEXT,
    notes           TEXT,
    created_by      TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bcm_incact ON bcm_incident_actions(incident_id);

CREATE TABLE IF NOT EXISTS bcm_incident_decisions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id     INTEGER NOT NULL REFERENCES bcm_incidents(id) ON DELETE CASCADE,
    decision        TEXT NOT NULL,
    rationale       TEXT,
    decided_by      TEXT,
    decided_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bcm_incdec ON bcm_incident_decisions(incident_id);

CREATE TABLE IF NOT EXISTS bcm_incident_stakeholders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id     INTEGER NOT NULL REFERENCES bcm_incidents(id) ON DELETE CASCADE,
    role            TEXT NOT NULL,
    person          TEXT,
    channel         TEXT,
    notified_at     TEXT,
    ack_at          TEXT,
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bcm_incstake ON bcm_incident_stakeholders(incident_id);

CREATE TABLE IF NOT EXISTS bcm_incident_plan_links (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id     INTEGER NOT NULL REFERENCES bcm_incidents(id) ON DELETE CASCADE,
    plan_id         INTEGER NOT NULL REFERENCES bcm_plans(id) ON DELETE CASCADE,
    linked_by       TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    UNIQUE(incident_id, plan_id)
);

-- ── BCM: AI Plan Reviews ───────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bcm_plan_reviews (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id         INTEGER NOT NULL REFERENCES bcm_plans(id) ON DELETE CASCADE,
    reviewer_id     INTEGER,
    reviewer_name   TEXT,
    provider        TEXT,
    overall_score   INTEGER,
    standards       TEXT,
    summary         TEXT,
    strengths       TEXT,
    gaps            TEXT,
    recommendations TEXT,
    section_coverage TEXT,
    raw_response    TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bcm_planrev ON bcm_plan_reviews(plan_id);

-- ── BCM: BIA <-> Plan Coverage Links ───────────────────────────────────────
CREATE TABLE IF NOT EXISTS bcm_bia_plan_links (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    bia_id          INTEGER NOT NULL REFERENCES bcm_bia_records(id) ON DELETE CASCADE,
    plan_id         INTEGER NOT NULL REFERENCES bcm_plans(id) ON DELETE CASCADE,
    coverage_type   TEXT DEFAULT 'primary',
    notes           TEXT,
    created_by      TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    UNIQUE(bia_id, plan_id)
);
CREATE INDEX IF NOT EXISTS idx_bcm_biaplan_bia ON bcm_bia_plan_links(bia_id);
CREATE INDEX IF NOT EXISTS idx_bcm_biaplan_plan ON bcm_bia_plan_links(plan_id);

-- ── BCM: Chat Messages ────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bcm_chat_messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL REFERENCES users(id),
    role            TEXT NOT NULL,
    content         TEXT NOT NULL,
    provider        TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── BCM: Crisis Communication Templates (BCM-14) ─────────────────────────
CREATE TABLE IF NOT EXISTS bcm_comm_templates (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    category        TEXT NOT NULL DEFAULT 'general',
    incident_types  TEXT DEFAULT '',
    subject         TEXT,
    body            TEXT NOT NULL,
    variables       TEXT DEFAULT '',
    version         INTEGER DEFAULT 1,
    is_active       INTEGER DEFAULT 1,
    created_by      TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bcm_comms_cat ON bcm_comm_templates(category, is_active);
CREATE UNIQUE INDEX IF NOT EXISTS idx_bcm_comms_title ON bcm_comm_templates(title);

-- ── BCM: Emergency Contact Tree (BCM-15) ──────────────────────────────────
CREATE TABLE IF NOT EXISTS bcm_contact_nodes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    role            TEXT,
    team            TEXT,
    email           TEXT,
    phone           TEXT,
    mobile          TEXT,
    escalation_level INTEGER DEFAULT 1,
    parent_id       INTEGER REFERENCES bcm_contact_nodes(id) ON DELETE SET NULL,
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bcm_contacts_parent ON bcm_contact_nodes(parent_id);
CREATE INDEX IF NOT EXISTS idx_bcm_contacts_level ON bcm_contact_nodes(escalation_level);

-- ── BCM: Exercise Scenario Library (BCM-16) ───────────────────────────────
CREATE TABLE IF NOT EXISTS bcm_scenario_library (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    category        TEXT DEFAULT 'general',
    description     TEXT,
    objectives      TEXT,
    injects         TEXT,
    estimated_duration_minutes INTEGER DEFAULT 120,
    difficulty      TEXT DEFAULT 'medium',
    is_builtin      INTEGER DEFAULT 0,
    created_at      TEXT DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_bcm_scenario_title ON bcm_scenario_library(title);

-- ── BCM: Plan Activations (BCM-17) ────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bcm_plan_activations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id         INTEGER NOT NULL REFERENCES bcm_plans(id) ON DELETE CASCADE,
    action          TEXT NOT NULL CHECK(action IN ('activated','deactivated')),
    reason          TEXT,
    incident_id     INTEGER REFERENCES bcm_incidents(id) ON DELETE SET NULL,
    activated_by    TEXT NOT NULL,
    activated_by_id INTEGER REFERENCES users(id),
    control_review_json TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bcm_plan_act ON bcm_plan_activations(plan_id, created_at DESC);

-- ── BCM: Reminders ─────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS bcm_reminders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL,
    ref_table       TEXT,
    ref_id          INTEGER,
    send_to_email   TEXT NOT NULL,
    subject         TEXT,
    body            TEXT,
    send_at         TEXT NOT NULL,
    sent_at         TEXT,
    status          TEXT DEFAULT 'pending',
    error           TEXT,
    created_at      TEXT DEFAULT (datetime('now'))
);

-- ── BCM: BIA Questionnaire impact rows + recovery resources (PLAN-22) ───────
CREATE TABLE IF NOT EXISTS bcm_bia_impact_rows (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    bia_id      INTEGER NOT NULL REFERENCES bcm_bia_records(id) ON DELETE CASCADE,
    section     TEXT NOT NULL,
    label       TEXT NOT NULL,
    description TEXT,
    b1 REAL, b2 REAL, b3 REAL, b4 REAL, b5 REAL,
    order_idx   INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_bia_impact_rows ON bcm_bia_impact_rows(bia_id);
CREATE TABLE IF NOT EXISTS bcm_bia_resources (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    bia_id      INTEGER NOT NULL REFERENCES bcm_bia_records(id) ON DELETE CASCADE,
    category    TEXT NOT NULL,
    name        TEXT NOT NULL,
    specifics   TEXT,
    amount      TEXT,
    single_point_of_failure INTEGER DEFAULT 0,
    needed_after TEXT DEFAULT 'immediately',
    notes       TEXT,
    order_idx   INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_bia_resources ON bcm_bia_resources(bia_id);
"""

_SENTINEL_TABLES = """
-- ── Sentinel: RoPA ──────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sentinel_ropa (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ref_number      TEXT UNIQUE NOT NULL,
    processing_name TEXT NOT NULL,
    department      TEXT,
    owner           TEXT,
    purpose         TEXT,
    legal_basis     TEXT,
    data_categories TEXT,
    special_categories TEXT,
    data_subjects   TEXT,
    recipients      TEXT,
    retention_period TEXT,
    international_transfers TEXT,
    safeguards      TEXT,
    dpia_required   INTEGER DEFAULT 0,
    dpia_id         INTEGER,
    status          TEXT DEFAULT 'active',
    risk_level      TEXT DEFAULT 'low',
    regulation      TEXT DEFAULT 'GDPR',
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- ── Sentinel: DPIAs ─────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sentinel_dpias (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ref_number      TEXT UNIQUE NOT NULL,
    title           TEXT NOT NULL,
    description     TEXT,
    department      TEXT,
    owner           TEXT,
    processing_type TEXT,
    data_categories TEXT,
    special_categories TEXT,
    data_subjects   TEXT,
    necessity       TEXT,
    proportionality TEXT,
    risks           TEXT,
    mitigations     TEXT,
    consultation    TEXT,
    dpo_opinion     TEXT,
    status          TEXT DEFAULT 'draft',
    risk_level      TEXT DEFAULT 'medium',
    regulation      TEXT DEFAULT 'GDPR',
    ai_assessment   TEXT,
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- ── Sentinel: Breaches ──────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sentinel_breaches (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ref_number      TEXT UNIQUE NOT NULL,
    title           TEXT NOT NULL,
    description     TEXT,
    discovered_date TEXT,
    occurred_date   TEXT,
    reported_date   TEXT,
    severity        TEXT DEFAULT 'medium',
    status          TEXT DEFAULT 'open',
    data_types      TEXT,
    affected_count  INTEGER DEFAULT 0,
    cause           TEXT,
    impact          TEXT,
    containment     TEXT,
    notification_required INTEGER DEFAULT 0,
    authority_notified INTEGER DEFAULT 0,
    subjects_notified INTEGER DEFAULT 0,
    root_cause      TEXT,
    corrective_actions TEXT,
    lessons_learned TEXT,
    ai_analysis     TEXT,
    regulation      TEXT DEFAULT 'GDPR',
    notes           TEXT,
    discovery_date  TEXT,
    incident_date   TEXT,
    breach_type     TEXT,
    remediation     TEXT,
    authority_notify_date TEXT,
    authority_ref   TEXT,
    subjects_notify_date TEXT,
    ai_assessment   TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sentinel_jurisdiction_rule_cards (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    jurisdiction_key TEXT NOT NULL,
    notice_type     TEXT NOT NULL,
    version         INTEGER NOT NULL,
    state           TEXT NOT NULL DEFAULT 'draft',
    source_title    TEXT NOT NULL,
    source_url      TEXT NOT NULL,
    rule_summary    TEXT NOT NULL,
    trigger_definition TEXT NOT NULL,
    timezone        TEXT NOT NULL,
    deadline_hours  INTEGER,
    asap            INTEGER NOT NULL DEFAULT 0,
    effective_from  TEXT NOT NULL,
    effective_to    TEXT,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now')),
    approved_by     INTEGER REFERENCES users(id),
    approved_at     TEXT,
    UNIQUE (jurisdiction_key, notice_type, version)
);

CREATE TABLE IF NOT EXISTS sentinel_breach_obligations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    breach_id       INTEGER NOT NULL REFERENCES sentinel_breaches(id),
    rule_card_id    INTEGER NOT NULL REFERENCES sentinel_jurisdiction_rule_cards(id),
    applicability   TEXT NOT NULL DEFAULT 'under_review',
    trigger_at      TEXT,
    trigger_source  TEXT,
    decision        TEXT NOT NULL DEFAULT 'pending',
    decision_reason TEXT,
    owner_user_id   INTEGER REFERENCES users(id),
    decided_by      INTEGER REFERENCES users(id),
    decided_at      TEXT,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now')),
    UNIQUE (breach_id, rule_card_id)
);

CREATE TABLE IF NOT EXISTS sentinel_obligation_history (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    obligation_id   INTEGER NOT NULL REFERENCES sentinel_breach_obligations(id),
    change_kind     TEXT NOT NULL,
    before_json     TEXT,
    after_json      TEXT NOT NULL,
    changed_by      INTEGER REFERENCES users(id),
    changed_at      TEXT DEFAULT (datetime('now'))
);

-- ── Sentinel: DSR ───────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sentinel_dsr (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ref_number      TEXT UNIQUE NOT NULL,
    requester_name  TEXT,
    requester_email TEXT,
    request_type    TEXT,
    regulation      TEXT DEFAULT 'GDPR',
    description     TEXT,
    received_date   TEXT,
    deadline_date   TEXT,
    status          TEXT DEFAULT 'open',
    response_notes  TEXT,
    ai_draft        TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- ── Sentinel: Vendors ───────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sentinel_vendors (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    type            TEXT DEFAULT 'processor',
    country         TEXT,
    services        TEXT,
    data_types      TEXT,
    data_subjects   TEXT,
    dpa_status      TEXT DEFAULT 'pending',
    dpa_date        TEXT,
    dpa_expiry      TEXT,
    risk_level      TEXT DEFAULT 'medium',
    ai_assessment   TEXT,
    contact_name    TEXT,
    contact_email   TEXT,
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- ── Sentinel: Privacy Notices ───────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sentinel_privacy_notices (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    type            TEXT DEFAULT 'external',
    version         TEXT DEFAULT '1.0',
    status          TEXT DEFAULT 'draft',
    effective_date  TEXT,
    review_date     TEXT,
    url             TEXT,
    content_summary TEXT,
    owner           TEXT,
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- ── Sentinel: Consent Records ──────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sentinel_consent (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    purpose         TEXT NOT NULL,
    legal_basis     TEXT DEFAULT 'consent',
    data_categories TEXT,
    data_subjects   TEXT,
    collection_method TEXT,
    consent_type    TEXT DEFAULT 'opt-in',
    storage_location TEXT,
    retention_period TEXT,
    withdrawal_method TEXT,
    status          TEXT DEFAULT 'active',
    regulation      TEXT DEFAULT 'GDPR',
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- ── Sentinel: Joint Controllers ────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sentinel_controllers (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    org_name        TEXT NOT NULL,
    contact_name    TEXT,
    contact_email   TEXT,
    role            TEXT DEFAULT 'joint_controller',
    is_primary      INTEGER DEFAULT 0,
    agreement_date  TEXT,
    agreement_ref   TEXT,
    responsibilities TEXT,
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- ── Sentinel: International Transfers ──────────────────────────────────────
CREATE TABLE IF NOT EXISTS sentinel_transfers (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ref_number      TEXT,
    destination     TEXT NOT NULL,
    recipient       TEXT,
    purpose         TEXT,
    data_types      TEXT,
    legal_basis     TEXT DEFAULT 'adequacy_decision',
    safeguards      TEXT,
    status          TEXT DEFAULT 'active',
    review_date     TEXT,
    risk_level      TEXT DEFAULT 'medium',
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- ── Sentinel: Retention Schedule ───────────────────────────────────────────
CREATE TABLE IF NOT EXISTS sentinel_retention (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    category        TEXT NOT NULL,
    data_type       TEXT NOT NULL,
    retention_period TEXT NOT NULL,
    legal_basis     TEXT,
    deletion_method TEXT DEFAULT 'secure_delete',
    responsible     TEXT,
    status          TEXT DEFAULT 'active',
    review_date     TEXT,
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- Sentinel: Security Measures
CREATE TABLE IF NOT EXISTS sentinel_security_measures (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    category        TEXT NOT NULL,
    measure_name    TEXT NOT NULL,
    description     TEXT,
    status          TEXT DEFAULT 'implemented',
    review_date     TEXT,
    responsible     TEXT,
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);


-- Sentinel: Policies
CREATE TABLE IF NOT EXISTS sentinel_policies (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ref_number      TEXT,
    title           TEXT NOT NULL,
    type            TEXT DEFAULT 'policy',
    version         TEXT DEFAULT '1.0',
    status          TEXT DEFAULT 'draft',
    owner           TEXT,
    effective_date  TEXT,
    review_date     TEXT,
    content         TEXT,
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- Sentinel: Training Records
CREATE TABLE IF NOT EXISTS sentinel_training (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ref_number      TEXT,
    title           TEXT NOT NULL,
    type            TEXT DEFAULT 'awareness',
    audience        TEXT,
    frequency       TEXT DEFAULT 'annual',
    status          TEXT DEFAULT 'scheduled',
    last_delivered  TEXT,
    next_due        TEXT,
    completion_rate REAL DEFAULT 0,
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- Sentinel: Legitimate Interest Assessments — 3-part test (SENT-14)
CREATE TABLE IF NOT EXISTS sentinel_lia (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ropa_id         INTEGER REFERENCES sentinel_ropa(id) ON DELETE SET NULL,
    title           TEXT NOT NULL,
    regulation      TEXT DEFAULT 'GDPR',
    purpose_desc    TEXT,
    purpose_legit   INTEGER DEFAULT 0,
    purpose_notes   TEXT,
    necessity_desc  TEXT,
    necessity_pass  INTEGER DEFAULT 0,
    alternatives    TEXT,
    necessity_notes TEXT,
    subject_impact  TEXT,
    safeguards      TEXT,
    reasonable_exp  INTEGER DEFAULT 0,
    override_ok     INTEGER DEFAULT 0,
    balance_notes   TEXT,
    overall_result  TEXT DEFAULT 'pending',
    overall_score   INTEGER DEFAULT 0,
    dpo_reviewed    INTEGER DEFAULT 0,
    dpo_notes       TEXT,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_sentinel_lia_ropa ON sentinel_lia(ropa_id);

-- Sentinel: Data Flows
CREATE TABLE IF NOT EXISTS sentinel_data_flows (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ref_number      TEXT,
    name            TEXT NOT NULL,
    source          TEXT,
    destination     TEXT,
    data_types      TEXT,
    purpose         TEXT,
    legal_basis     TEXT,
    safeguards      TEXT,
    ropa_id         INTEGER REFERENCES sentinel_ropa(id),
    regulation      TEXT,
    notes           TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- Sentinel: Jurisdiction Configuration (which laws apply to this organisation)
CREATE TABLE IF NOT EXISTS sentinel_jurisdiction_config (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    jurisdiction_key    TEXT UNIQUE NOT NULL,
    is_active           INTEGER DEFAULT 1,
    is_primary          INTEGER DEFAULT 0,
    regulator_contact   TEXT,
    registration_number TEXT,
    dpo_name            TEXT,
    dpo_email           TEXT,
    notes               TEXT,
    activated_at        TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_sentinel_juris ON sentinel_jurisdiction_config(is_active);

-- Source monitoring is organization scoped even on SQLite. A captured page is
-- evidence for human review, never an automatically approved legal rule.
CREATE TABLE IF NOT EXISTS sentinel_law_monitor_config (
    org_id INTEGER PRIMARY KEY,
    cadence TEXT NOT NULL DEFAULT 'weekly' CHECK (cadence IN ('24h','weekly','monthly')),
    retention_days INTEGER NOT NULL DEFAULT 2555 CHECK (retention_days BETWEEN 30 AND 3650),
    updated_by INTEGER,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS sentinel_law_source_state (
    org_id INTEGER NOT NULL,
    source_key TEXT NOT NULL,
    jurisdiction_key TEXT NOT NULL,
    last_checked_at TEXT,
    last_result TEXT,
    last_error TEXT,
    last_text_hash TEXT,
    PRIMARY KEY (org_id, source_key)
);
CREATE TABLE IF NOT EXISTS sentinel_law_captures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id INTEGER NOT NULL,
    source_key TEXT NOT NULL,
    jurisdiction_key TEXT NOT NULL,
    source_url TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    raw_sha256 TEXT NOT NULL,
    text_sha256 TEXT NOT NULL,
    captured_html_gzip_b64 TEXT NOT NULL,
    extracted_text TEXT NOT NULL,
    previous_capture_id INTEGER,
    change_excerpt TEXT,
    review_state TEXT NOT NULL DEFAULT 'pending' CHECK (review_state IN ('pending','approved','rejected')),
    reviewed_by INTEGER,
    reviewed_at TEXT,
    review_note TEXT,
    legal_hold INTEGER NOT NULL DEFAULT 0 CHECK (legal_hold IN (0,1)),
    hold_reason TEXT,
    hold_set_by INTEGER,
    hold_set_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_sentinel_law_captures_org ON sentinel_law_captures(org_id, jurisdiction_key, review_state);
CREATE TABLE IF NOT EXISTS regulatory_source_candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id INTEGER NOT NULL,
    capture_id INTEGER NOT NULL REFERENCES sentinel_law_captures(id),
    source_key TEXT NOT NULL,
    source_text_sha256 TEXT NOT NULL,
    framework_name TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT,
    affected_refs TEXT,
    review_state TEXT NOT NULL DEFAULT 'pending' CHECK (review_state IN ('pending','approved','rejected')),
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    reviewed_by INTEGER,
    reviewed_at TEXT,
    review_note TEXT,
    update_id INTEGER,
    UNIQUE (org_id, capture_id, framework_name)
);
CREATE INDEX IF NOT EXISTS idx_reg_source_candidates_org ON regulatory_source_candidates(org_id, review_state);
"""

# ── ERM + ORM Tables ──────────────────────────────────────────────────────────
_ERM_ORM_TABLES = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

-- ── ERM: Enterprise Risks ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS erm_enterprise_risks (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    title                TEXT NOT NULL,
    description          TEXT,
    category             TEXT DEFAULT 'strategic',
    sub_category         TEXT,
    likelihood           INTEGER DEFAULT 3,
    impact               INTEGER DEFAULT 3,
    velocity             INTEGER DEFAULT 3,
    strategic_objective  TEXT,
    owner_id             INTEGER REFERENCES users(id),
    reviewer_id          INTEGER REFERENCES users(id),
    treatment            TEXT DEFAULT 'mitigate',
    treatment_plan       TEXT,
    residual_likelihood  INTEGER,
    residual_impact      INTEGER,
    status               TEXT DEFAULT 'open',
    board_visibility     INTEGER DEFAULT 0,
    regulation_links     TEXT,
    review_date          TEXT,
    last_reviewed        TEXT,
    source_module        TEXT DEFAULT 'erm',
    source_risk_id       INTEGER,
    created_by           INTEGER REFERENCES users(id),
    created_at           TEXT DEFAULT (datetime('now')),
    updated_at           TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_erm_risks_status   ON erm_enterprise_risks(status);
CREATE INDEX IF NOT EXISTS idx_erm_risks_category ON erm_enterprise_risks(category);
CREATE INDEX IF NOT EXISTS idx_erm_risks_board    ON erm_enterprise_risks(board_visibility);

-- ── ERM: Risk Appetite ────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS erm_risk_appetite (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    category        TEXT NOT NULL UNIQUE,
    appetite_level  TEXT NOT NULL DEFAULT 'medium',
    max_score       INTEGER DEFAULT 12,
    description     TEXT,
    tolerance_notes TEXT,
    approved_by     INTEGER REFERENCES users(id),
    effective_date  TEXT,
    review_date     TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- ── ERM: Risk Library ─────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS erm_risk_library (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    title                   TEXT NOT NULL,
    description             TEXT,
    category                TEXT,
    default_likelihood      INTEGER DEFAULT 3,
    default_impact          INTEGER DEFAULT 3,
    typical_treatment       TEXT DEFAULT 'mitigate',
    suggested_controls      TEXT,
    applicable_industries   TEXT,
    regulatory_references   TEXT,
    tags                    TEXT,
    is_active               INTEGER DEFAULT 1,
    created_at              TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_erm_library_category ON erm_risk_library(category);
-- PLAN-36 T03: the old blanket UNIQUE(title) is replaced by two scoped
-- partial unique indexes (global vs per-org) once org_id exists -- see
-- _COLUMN_MIGRATIONS and the post-migration index lists below. Not created
-- here because org_id doesn't exist yet at this point in a fresh install.

-- ── ERM: Regulatory Obligations ───────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS erm_regulatory_obligations (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    regulator                TEXT NOT NULL,
    regulation_name          TEXT NOT NULL,
    obligation               TEXT NOT NULL,
    applicable_departments   TEXT,
    evidence_required        TEXT,
    owner_id                 INTEGER REFERENCES users(id),
    due_date                 TEXT,
    status                   TEXT DEFAULT 'pending',
    linked_controls          TEXT,
    linked_erm_risk_id       INTEGER REFERENCES erm_enterprise_risks(id),
    notes                    TEXT,
    created_by               INTEGER REFERENCES users(id),
    created_at               TEXT DEFAULT (datetime('now')),
    updated_at               TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_erm_obligations_status ON erm_regulatory_obligations(status);

-- ── ERM: Self-Assessments ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS erm_assessments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    type            TEXT DEFAULT 'risk',
    description     TEXT,
    target_audience TEXT,
    status          TEXT DEFAULT 'draft',
    due_date        TEXT,
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS erm_assessment_questions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    assessment_id   INTEGER NOT NULL REFERENCES erm_assessments(id) ON DELETE CASCADE,
    question        TEXT NOT NULL,
    question_type   TEXT DEFAULT 'scale',
    options         TEXT,
    weight          REAL DEFAULT 1.0,
    order_idx       INTEGER DEFAULT 0,
    required        INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS erm_assessment_responses (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    assessment_id   INTEGER NOT NULL REFERENCES erm_assessments(id),
    question_id     INTEGER NOT NULL REFERENCES erm_assessment_questions(id),
    respondent_id   INTEGER REFERENCES users(id),
    response        TEXT,
    score           REAL,
    notes           TEXT,
    submitted_at    TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_erm_responses_assessment ON erm_assessment_responses(assessment_id);

-- ── ORM: Operational Risk Events ──────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS orm_events (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    title                TEXT NOT NULL,
    description          TEXT,
    event_type           TEXT NOT NULL DEFAULT 'process_failure',
    severity             TEXT DEFAULT 'medium',
    status               TEXT DEFAULT 'open',
    department           TEXT,
    process_affected     TEXT,
    root_cause           TEXT,
    root_cause_category  TEXT,
    financial_impact     REAL DEFAULT 0,
    customers_affected   INTEGER DEFAULT 0,
    downtime_minutes     INTEGER DEFAULT 0,
    detected_at          TEXT,
    resolved_at          TEXT,
    reported_by          INTEGER REFERENCES users(id),
    owner_id             INTEGER REFERENCES users(id),
    corrective_action    TEXT,
    preventive_action    TEXT,
    is_recurring         INTEGER DEFAULT 0,
    parent_event_id      INTEGER REFERENCES orm_events(id),
    erm_risk_id          INTEGER REFERENCES erm_enterprise_risks(id),
    created_at           TEXT DEFAULT (datetime('now')),
    updated_at           TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_orm_events_type     ON orm_events(event_type);
CREATE INDEX IF NOT EXISTS idx_orm_events_status   ON orm_events(status);
CREATE INDEX IF NOT EXISTS idx_orm_events_severity ON orm_events(severity);
CREATE INDEX IF NOT EXISTS idx_orm_events_created  ON orm_events(created_at);

-- ── ORM: Key Risk Indicators ──────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS orm_kris (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    description     TEXT,
    metric_type     TEXT DEFAULT 'count',
    threshold_warn  REAL,
    threshold_crit  REAL,
    current_value   REAL DEFAULT 0,
    unit            TEXT DEFAULT 'events',
    frequency       TEXT DEFAULT 'monthly',
    owner_id        INTEGER REFERENCES users(id),
    status          TEXT DEFAULT 'active',
    last_updated    TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- ── ERM: AI Chat messages ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS erm_chat_messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER REFERENCES users(id),
    role        TEXT NOT NULL,
    content     TEXT NOT NULL,
    provider    TEXT,
    created_at  TEXT DEFAULT (datetime('now'))
);

-- ── ERM: Workflow History ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS erm_risk_workflow_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    risk_id     INTEGER NOT NULL REFERENCES erm_enterprise_risks(id) ON DELETE CASCADE,
    from_step   TEXT,
    to_step     TEXT NOT NULL,
    changed_by  INTEGER REFERENCES users(id),
    notes       TEXT,
    changed_at  TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_erm_wf_risk ON erm_risk_workflow_history(risk_id);

-- ERM risk acceptance is a separate human decision, never inferred from
-- erm_enterprise_risks.treatment or a historical accepted status.
CREATE TABLE IF NOT EXISTS erm_risk_acceptances (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id          INTEGER NOT NULL REFERENCES organizations(id),
    risk_id         INTEGER NOT NULL REFERENCES erm_enterprise_risks(id),
    proposed_by     INTEGER NOT NULL REFERENCES users(id),
    reason          TEXT NOT NULL,
    alternatives    TEXT NOT NULL,
    conditions      TEXT,
    scope_note      TEXT NOT NULL,
    review_on       TEXT NOT NULL,
    expires_on      TEXT NOT NULL,
    source_snapshot TEXT NOT NULL,
    source_hash     TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'submitted',
    version         INTEGER NOT NULL DEFAULT 1,
    decided_by      INTEGER REFERENCES users(id),
    decided_at      TEXT,
    decision_note   TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_erm_risk_acceptance_pending
    ON erm_risk_acceptances(org_id, risk_id) WHERE status='submitted';
CREATE INDEX IF NOT EXISTS idx_erm_risk_acceptance_risk
    ON erm_risk_acceptances(org_id, risk_id, created_at);
CREATE TABLE IF NOT EXISTS erm_risk_acceptance_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    acceptance_id   INTEGER NOT NULL REFERENCES erm_risk_acceptances(id),
    from_status     TEXT,
    to_status       TEXT NOT NULL,
    actor_id        INTEGER NOT NULL REFERENCES users(id),
    note            TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_erm_risk_acceptance_events
    ON erm_risk_acceptance_events(acceptance_id, id);

-- ── ERM: Key Risk Indicators ──────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS erm_kris (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    description     TEXT,
    linked_risk_id  INTEGER REFERENCES erm_enterprise_risks(id) ON DELETE SET NULL,
    metric_type     TEXT DEFAULT 'count',
    threshold_warn  REAL,
    threshold_crit  REAL,
    current_value   REAL DEFAULT 0,
    unit            TEXT,
    frequency       TEXT DEFAULT 'monthly',
    owner_id        INTEGER REFERENCES users(id),
    status          TEXT DEFAULT 'active',
    trend           TEXT DEFAULT 'stable',
    last_updated    TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

-- ── ERM: KRI Value History (for trend sparklines) ─────────────────────────────
CREATE TABLE IF NOT EXISTS erm_kri_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kri_id      INTEGER NOT NULL REFERENCES erm_kris(id) ON DELETE CASCADE,
    value       REAL NOT NULL,
    recorded_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_erm_kri_hist ON erm_kri_history(kri_id);

-- ── ERM: Risk Statements Library ──────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS erm_risk_statements (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    category       TEXT NOT NULL,
    cause          TEXT NOT NULL,
    event          TEXT NOT NULL,
    consequence    TEXT NOT NULL,
    full_statement TEXT,
    tags           TEXT,
    industry       TEXT,
    usage_count    INTEGER DEFAULT 0,
    created_at     TEXT DEFAULT (datetime('now'))
);

-- ── ORM: AI Chat messages ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS orm_chat_messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER REFERENCES users(id),
    role        TEXT NOT NULL,
    content     TEXT NOT NULL,
    provider    TEXT,
    created_at  TEXT DEFAULT (datetime('now'))
);

-- ── ORM: KRI history (trend sparklines) ─────────────────────────────────────
CREATE TABLE IF NOT EXISTS orm_kri_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kri_id      INTEGER NOT NULL REFERENCES orm_kris(id) ON DELETE CASCADE,
    value       REAL NOT NULL,
    recorded_at TEXT DEFAULT (datetime('now')),
    recorded_by INTEGER REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_orm_kri_hist ON orm_kri_history(kri_id);

-- ── ORM: Event workflow history ───────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS orm_event_workflow_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id    INTEGER NOT NULL REFERENCES orm_events(id) ON DELETE CASCADE,
    from_step   TEXT,
    to_step     TEXT NOT NULL,
    changed_by  INTEGER REFERENCES users(id),
    notes       TEXT,
    changed_at  TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_orm_evt_wf ON orm_event_workflow_history(event_id);

-- ── ORM: RCSA — Risk Control Self-Assessment ─────────────────────────────────
CREATE TABLE IF NOT EXISTS orm_rcsa_assessments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    title        TEXT NOT NULL,
    scope        TEXT,
    period_start TEXT,
    period_end   TEXT,
    status       TEXT DEFAULT 'draft',  -- draft|active|under_review|completed
    owner_id     INTEGER REFERENCES users(id),
    due_date     TEXT,
    notes        TEXT,
    created_by   INTEGER REFERENCES users(id),
    created_at   TEXT DEFAULT (datetime('now')),
    updated_at   TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS orm_rcsa_risks (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    assessment_id          INTEGER NOT NULL REFERENCES orm_rcsa_assessments(id) ON DELETE CASCADE,
    title                  TEXT NOT NULL,
    category               TEXT DEFAULT 'operational',
    inherent_likelihood    INTEGER DEFAULT 3,
    inherent_impact        INTEGER DEFAULT 3,
    control_effectiveness  INTEGER DEFAULT 3,  -- 1=Ineffective, 3=Partial, 5=Effective
    residual_score         REAL,               -- inherent L×I × (1 − eff/5)
    owner_id               INTEGER REFERENCES users(id),
    notes                  TEXT,
    created_at             TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_orm_rcsa_risks ON orm_rcsa_risks(assessment_id);

CREATE TABLE IF NOT EXISTS orm_rcsa_controls (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    risk_id               INTEGER NOT NULL REFERENCES orm_rcsa_risks(id) ON DELETE CASCADE,
    name                  TEXT NOT NULL,
    aria_control_id       INTEGER REFERENCES controls(id),
    design_effectiveness  TEXT DEFAULT 'adequate',    -- adequate|inadequate|not_assessed
    operating_effectiveness TEXT DEFAULT 'effective', -- effective|partially_effective|ineffective|not_tested
    test_date             TEXT,
    tested_by             INTEGER REFERENCES users(id),
    evidence_notes        TEXT,
    gap_description       TEXT,
    created_at            TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_orm_rcsa_ctrls ON orm_rcsa_controls(risk_id);

CREATE TABLE IF NOT EXISTS orm_rcsa_actions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    control_id  INTEGER NOT NULL REFERENCES orm_rcsa_controls(id) ON DELETE CASCADE,
    title       TEXT NOT NULL,
    description TEXT,
    owner_id    INTEGER REFERENCES users(id),
    due_date    TEXT,
    status      TEXT DEFAULT 'open',  -- open|in_progress|completed|overdue
    notes       TEXT,
    created_at  TEXT DEFAULT (datetime('now')),
    updated_at  TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_orm_rcsa_acts ON orm_rcsa_actions(control_id);

-- ── ORM: Event Templates ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS orm_event_templates (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    title                       TEXT NOT NULL,
    description                 TEXT,
    category                    TEXT NOT NULL,   -- Cybersecurity|Data & Privacy|Process & Operations|Technology & Systems|People & HR|Financial & Fraud|Vendor & Third Party|Compliance & Regulatory
    event_type                  TEXT NOT NULL,   -- matches orm_events.event_type
    severity                    TEXT DEFAULT 'medium',
    department                  TEXT,
    process_affected            TEXT,
    root_cause_category         TEXT,
    corrective_action           TEXT,
    preventive_action           TEXT,
    basel_category              TEXT,
    tags                        TEXT,            -- comma-separated
    is_active                   INTEGER DEFAULT 1,
    usage_count                 INTEGER DEFAULT 0,
    created_at                  TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_orm_tmpl_cat ON orm_event_templates(category);

-- ── Production indexes (audit-added) ─────────────────────────────────────────
-- Missing FK and filter indexes identified in production audit
CREATE INDEX IF NOT EXISTS idx_sessions_user        ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_grid_controls_audit  ON grid_controls(audit_id);
CREATE INDEX IF NOT EXISTS idx_grid_evi_items_ctrl  ON grid_evidence_items(control_id);
CREATE INDEX IF NOT EXISTS idx_grid_evi_files_ctrl  ON grid_evidence_files(control_id);
CREATE INDEX IF NOT EXISTS idx_grid_evi_files_item  ON grid_evidence_files(evidence_item_id);
CREATE INDEX IF NOT EXISTS idx_sentinel_flows_ropa  ON sentinel_data_flows(ropa_id);
CREATE INDEX IF NOT EXISTS idx_orm_events_parent    ON orm_events(parent_event_id);
CREATE INDEX IF NOT EXISTS idx_orm_events_erm       ON orm_events(erm_risk_id);

-- ── Platform: Predictive AI Risk Predictions ──────────────────────────────────
CREATE TABLE IF NOT EXISTS ai_risk_predictions (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    computed_at         TEXT DEFAULT (datetime('now')),
    delta_p             REAL,          -- 0-100 global risk probability modifier
    delta_cyber         REAL,          -- cyber domain sub-score
    delta_operational   REAL,          -- operational domain sub-score
    delta_compliance    REAL,          -- compliance domain sub-score
    confidence          REAL,          -- 0-1 data completeness confidence
    risk_level          TEXT,          -- low|medium|high|critical
    telemetry_json      TEXT,          -- JSON snapshot of raw metric inputs
    contributions_json  TEXT,          -- JSON per-signal contribution percentages
    advisory_text       TEXT,          -- Claude advisory (NULL if below threshold)
    erm_risk_id         INTEGER REFERENCES erm_enterprise_risks(id),
    acknowledged_by     INTEGER REFERENCES users(id),
    acknowledged_at     TEXT,
    is_active           INTEGER DEFAULT 1
);

-- A reviewer's dispute of one signal of a prediction. The prediction and the records behind it are never edited: the
-- note sits beside the number it questions.
CREATE TABLE IF NOT EXISTS ai_risk_prediction_notes (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    prediction_id  INTEGER NOT NULL REFERENCES ai_risk_predictions(id) ON DELETE CASCADE,
    signal         TEXT NOT NULL,
    body           TEXT NOT NULL,
    author_id      INTEGER,
    author_name    TEXT,
    created_at     TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_ai_risk_prediction_notes ON ai_risk_prediction_notes(prediction_id, id);

-- ── ERM: Risk Rating Frameworks ────────────────────────────────────────────
-- A named, swappable rating methodology (impact dimensions, likelihood,
-- matrix bands, control effectiveness, taxonomy). Seeded per-tenant by
-- _seed_baseline_data(). Each org can eventually own multiple frameworks but
-- only one active at a time (enforced at the app level, not via DB constraint
-- -- matches the existing aria_doc_templates.is_default convention).
CREATE TABLE IF NOT EXISTS erm_risk_frameworks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    description     TEXT,
    is_active       INTEGER DEFAULT 0,
    is_default      INTEGER DEFAULT 0,
    source          TEXT DEFAULT 'built_in',   -- built_in|imported|manual
    created_by      INTEGER REFERENCES users(id),
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS erm_framework_impact_dimensions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    framework_id    INTEGER NOT NULL REFERENCES erm_risk_frameworks(id) ON DELETE CASCADE,
    name            TEXT NOT NULL,
    order_idx       INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_erm_fw_dims ON erm_framework_impact_dimensions(framework_id);

CREATE TABLE IF NOT EXISTS erm_framework_impact_levels (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    dimension_id    INTEGER NOT NULL REFERENCES erm_framework_impact_dimensions(id) ON DELETE CASCADE,
    level           INTEGER NOT NULL,
    description     TEXT,
    threshold_label TEXT,
    threshold_min   REAL,
    threshold_max   REAL,
    UNIQUE(dimension_id, level)
);

-- scale_type: 'likelihood' | 'impact' | 'control_effectiveness' — all three
-- are flat 5-point label+description scales. 'impact' holds the generic
-- Minor..Catastrophic labels shared across every impact dimension above.
CREATE TABLE IF NOT EXISTS erm_framework_scales (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    framework_id    INTEGER NOT NULL REFERENCES erm_risk_frameworks(id) ON DELETE CASCADE,
    scale_type      TEXT NOT NULL,
    level           INTEGER NOT NULL,
    label           TEXT NOT NULL,
    description     TEXT,
    UNIQUE(framework_id, scale_type, level)
);

CREATE TABLE IF NOT EXISTS erm_framework_bands (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    framework_id    INTEGER NOT NULL REFERENCES erm_risk_frameworks(id) ON DELETE CASCADE,
    band_key        TEXT NOT NULL,
    label           TEXT NOT NULL,
    color           TEXT NOT NULL,
    sort_order      INTEGER DEFAULT 0,
    UNIQUE(framework_id, band_key)
);

CREATE TABLE IF NOT EXISTS erm_framework_matrix_bands (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    framework_id    INTEGER NOT NULL REFERENCES erm_risk_frameworks(id) ON DELETE CASCADE,
    likelihood      INTEGER NOT NULL,
    impact          INTEGER NOT NULL,
    band_key        TEXT NOT NULL,
    UNIQUE(framework_id, likelihood, impact)
);
CREATE INDEX IF NOT EXISTS idx_erm_fw_matrix ON erm_framework_matrix_bands(framework_id);

CREATE TABLE IF NOT EXISTS erm_framework_taxonomy (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    framework_id    INTEGER NOT NULL REFERENCES erm_risk_frameworks(id) ON DELETE CASCADE,
    parent_id       INTEGER REFERENCES erm_framework_taxonomy(id) ON DELETE CASCADE,
    name            TEXT NOT NULL,
    order_idx       INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_erm_fw_taxonomy ON erm_framework_taxonomy(framework_id);

-- Per-risk impact dimension scores. Keyed by dimension_name (TEXT, no FK)
-- rather than dimension id, because _apply_framework_payload deletes and
-- re-inserts all dimension rows on every framework save (changing ids).
-- dimension_name changes far less often and stale names degrade gracefully.
CREATE TABLE IF NOT EXISTS erm_risk_dimension_scores (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    risk_id         INTEGER NOT NULL REFERENCES erm_enterprise_risks(id) ON DELETE CASCADE,
    dimension_name  TEXT NOT NULL,
    score           INTEGER NOT NULL,
    updated_at      TEXT DEFAULT (datetime('now')),
    UNIQUE(risk_id, dimension_name)
);
CREATE INDEX IF NOT EXISTS idx_erm_dim_scores_risk
  ON erm_risk_dimension_scores(risk_id);

-- ── ERM v2: Contributing Factors (root causes per risk) ────────────────
CREATE TABLE IF NOT EXISTS erm_contributing_factors (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    risk_id     INTEGER NOT NULL REFERENCES erm_enterprise_risks(id) ON DELETE CASCADE,
    cf_ref      TEXT NOT NULL,
    description TEXT NOT NULL,
    created_at  TEXT DEFAULT (datetime('now')),
    updated_at  TEXT DEFAULT (datetime('now')),
    UNIQUE(risk_id, cf_ref)
);
CREATE INDEX IF NOT EXISTS idx_erm_cf_risk ON erm_contributing_factors(risk_id);

-- ── ERM v2: Per-CF risk treatments ─────────────────────────────────────
CREATE TABLE IF NOT EXISTS erm_cf_treatments (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    risk_id           INTEGER NOT NULL REFERENCES erm_enterprise_risks(id) ON DELETE CASCADE,
    cf_id             INTEGER NOT NULL REFERENCES erm_contributing_factors(id) ON DELETE CASCADE,
    tr_ref            TEXT NOT NULL,
    treatment_option  TEXT DEFAULT 'mitigate',
    action_steps      TEXT,
    emv_a             REAL,
    owner_id          INTEGER REFERENCES users(id),
    due_date          TEXT,
    status            TEXT DEFAULT 'open',
    interdependencies TEXT,
    created_at        TEXT DEFAULT (datetime('now')),
    updated_at        TEXT DEFAULT (datetime('now')),
    UNIQUE(cf_id)
);
CREATE INDEX IF NOT EXISTS idx_erm_cf_treat_risk ON erm_cf_treatments(risk_id);

-- ── ERM v2: Risk score history (trajectory graph source) ───────────────
CREATE TABLE IF NOT EXISTS erm_risk_score_history (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    risk_id       INTEGER NOT NULL REFERENCES erm_enterprise_risks(id) ON DELETE CASCADE,
    irr           INTEGER,
    rrr           REAL,
    loa_pct       INTEGER,
    emv_inherent  REAL,
    emv_residual  REAL,
    recorded_at   TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_erm_score_hist_risk ON erm_risk_score_history(risk_id);

-- ── ERM v2: Organisational pillars (per-tenant editable catalogue) ─────
CREATE TABLE IF NOT EXISTS erm_pillars (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT NOT NULL UNIQUE,
    description      TEXT,
    business_unit_id INTEGER,
    is_active        INTEGER DEFAULT 1,
    created_at       TEXT DEFAULT (datetime('now'))
);

-- ── ERM v2: Objectives registry (strategic / standard / departmental) ──
CREATE TABLE IF NOT EXISTS erm_objectives (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    title             TEXT NOT NULL,
    obj_type          TEXT NOT NULL DEFAULT 'strategic',
    parent_id         INTEGER REFERENCES erm_objectives(id) ON DELETE SET NULL,
    standard_ref      TEXT,
    pillar            TEXT,
    department        TEXT,
    owner_id          INTEGER REFERENCES users(id),
    business_unit_id  INTEGER,
    status            TEXT DEFAULT 'active',
    description       TEXT,
    created_at        TEXT DEFAULT (datetime('now')),
    updated_at        TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_erm_obj_type ON erm_objectives(obj_type);
CREATE INDEX IF NOT EXISTS idx_erm_obj_parent ON erm_objectives(parent_id);

-- ── ERM v2: Emerging risk inbox (external context) ─────────────────────
CREATE TABLE IF NOT EXISTS erm_emerging_risks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    title         TEXT NOT NULL,
    summary       TEXT,
    source_note   TEXT,
    source_url    TEXT,
    pillar        TEXT,
    standard_ref  TEXT,
    origin        TEXT DEFAULT 'manual',
    status        TEXT DEFAULT 'new',
    added_risk_id INTEGER REFERENCES erm_enterprise_risks(id),
    business_unit_id INTEGER,
    created_by    INTEGER REFERENCES users(id),
    created_at    TEXT DEFAULT (datetime('now')),
    updated_at    TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_erm_emerging_status ON erm_emerging_risks(status);

-- Long-running horizon scans are queued so browser requests can return before
-- the Cloudflare proxy timeout.  active_slot=1 is held only while a job is
-- pending/running; NULL for terminal rows lets the unique index retain history
-- while enforcing one active scan per organization.
CREATE TABLE IF NOT EXISTS erm_emerging_scan_jobs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id          INTEGER NOT NULL REFERENCES organizations(id),
    requested_by    INTEGER REFERENCES users(id) ON DELETE SET NULL,
    state           TEXT NOT NULL DEFAULT 'pending'
                    CHECK(state IN ('pending','running','completed','failed')),
    active_slot     INTEGER CHECK(active_slot IS NULL OR active_slot = 1),
    lease_token     TEXT,
    lease_until     TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0,
    result_created  INTEGER NOT NULL DEFAULT 0,
    result_grounded INTEGER,
    error_code      TEXT,
    error_message   TEXT,
    started_at      TEXT,
    completed_at    TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_erm_scan_jobs_queue
    ON erm_emerging_scan_jobs(org_id, state, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_erm_scan_jobs_active
    ON erm_emerging_scan_jobs(org_id, active_slot);

-- ── Risk ↔ Control bridge (Governance Graph edge) ─────────────────────────
CREATE TABLE IF NOT EXISTS risk_controls (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    risk_id     INTEGER NOT NULL REFERENCES erm_enterprise_risks(id) ON DELETE CASCADE,
    control_id  INTEGER NOT NULL,
    weight      REAL DEFAULT 1.0,
    direction   TEXT DEFAULT 'mitigates',
    created_by  INTEGER,
    created_at  TEXT DEFAULT (datetime('now')),
    UNIQUE(risk_id, control_id)
);
CREATE INDEX IF NOT EXISTS idx_risk_controls_risk ON risk_controls(risk_id);
CREATE INDEX IF NOT EXISTS idx_risk_controls_control ON risk_controls(control_id);

-- ── PLAN-36 P07: ERM scenario analysis ─────────────────────────────────────
-- A scenario's own numbers always come from modules/erm/scenarios.py calling
-- the exact same tiered residual engine real risks use
-- (data_service._compute_residual_tiers), never a separate ad hoc formula or
-- an LLM -- deterministic calculation outputs are stored/returned
-- separately from narrative AI assistance (erm_board_packs.narrative, below).
-- No org_id -- same per-tenant-schema isolation as erm_enterprise_risks
-- itself; business_unit_id is the only sub-scope.
CREATE TABLE IF NOT EXISTS erm_scenarios (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    title             TEXT NOT NULL,
    description       TEXT,
    assumptions       TEXT,
    horizon           TEXT,
    owner_id          INTEGER REFERENCES users(id),
    status            TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','active','archived')),
    version           INTEGER NOT NULL DEFAULT 1,
    business_unit_id  INTEGER REFERENCES business_units(id),
    created_by        INTEGER REFERENCES users(id),
    created_at        TEXT DEFAULT (datetime('now')),
    updated_at        TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_erm_scenarios_status ON erm_scenarios(status);
CREATE INDEX IF NOT EXISTS idx_erm_scenarios_bu ON erm_scenarios(business_unit_id);

-- link_type is one of 'risk'|'control'|'kri'|'objective'|'external_context';
-- link_id's referent depends on link_type, so it cannot carry a single FK --
-- existence and business-unit scope are enforced in
-- modules/erm/scenarios.py's add_scenario_link before every insert.
CREATE TABLE IF NOT EXISTS erm_scenario_links (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario_id   INTEGER NOT NULL REFERENCES erm_scenarios(id) ON DELETE CASCADE,
    link_type     TEXT NOT NULL CHECK(link_type IN ('risk','control','kri','objective','external_context')),
    link_id       INTEGER NOT NULL,
    delta_json    TEXT,
    created_by    INTEGER REFERENCES users(id),
    created_at    TEXT DEFAULT (datetime('now')),
    UNIQUE(scenario_id, link_type, link_id)
);
CREATE INDEX IF NOT EXISTS idx_erm_scenario_links_scenario ON erm_scenario_links(scenario_id);

-- Immutable board-pack snapshots. Only narrative/status/approval/staleness
-- columns are ever updated after insert (enforced in
-- modules/erm/scenarios.py's update_board_pack_narrative/sweep_stale_board_packs/
-- publish_board_pack -- never a bare UPDATE on the source_* columns anywhere
-- else) -- source_snapshot_json, source_hashes_json, as_of, filters_json,
-- scenario_id, content_hash, and prev_hash are write-once. content_hash and
-- prev_hash form a per-tenant-schema hash chain (see
-- modules/erm/scenarios.py's _chain_content_hash/verify_board_pack_chain) so
-- a tampered or deleted row becomes detectable even though nothing at the DB
-- layer blocks a direct edit -- an application + detectability guarantee,
-- not a DB-engine-enforced one.
CREATE TABLE IF NOT EXISTS erm_board_packs (
    id                        INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario_id               INTEGER REFERENCES erm_scenarios(id),
    business_unit_id          INTEGER REFERENCES business_units(id),
    filters_json              TEXT NOT NULL,
    as_of                     TEXT NOT NULL,
    source_snapshot_json      TEXT NOT NULL,
    source_hashes_json        TEXT NOT NULL,
    content_hash              TEXT NOT NULL,
    prev_hash                 TEXT,
    is_stale                  INTEGER NOT NULL DEFAULT 0,
    stale_reason              TEXT,
    narrative                 TEXT,
    narrative_citations_json  TEXT,
    narrative_source          TEXT NOT NULL DEFAULT 'none' CHECK(narrative_source IN ('none','ai','human','ai_edited')),
    status                    TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','published')),
    approved_by               INTEGER REFERENCES users(id),
    approved_at               TEXT,
    published_at              TEXT,
    created_by                INTEGER REFERENCES users(id),
    created_at                TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_erm_board_packs_scenario ON erm_board_packs(scenario_id);
CREATE INDEX IF NOT EXISTS idx_erm_board_packs_status ON erm_board_packs(status);
CREATE INDEX IF NOT EXISTS idx_erm_board_packs_bu ON erm_board_packs(business_unit_id);

-- ── PLAN-36 P04: Data-readiness and integrity centre ──────────────────────
-- One row per detected issue, keyed so a rule re-running against the same
-- record updates (never duplicates) it. Never stores the record's own
-- content -- entity_type/entity_id is a scoped reference the UI deep-links
-- through, same as every other module's own tenant-scoped fetch, not a
-- second, drifting copy of the record's data.
CREATE TABLE IF NOT EXISTS readiness_findings (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id              INTEGER NOT NULL REFERENCES organizations(id),
    business_unit_id    INTEGER REFERENCES business_units(id),
    rule_code           TEXT NOT NULL,
    severity            TEXT NOT NULL CHECK(severity IN ('critical','high','medium','low')),
    module              TEXT NOT NULL,
    entity_type         TEXT NOT NULL,
    entity_id           TEXT NOT NULL,
    message             TEXT NOT NULL,
    remediation_route   TEXT,
    status              TEXT NOT NULL DEFAULT 'open'
                        CHECK(status IN ('open','acknowledged','suppressed','resolved')),
    acknowledged_by     INTEGER REFERENCES users(id) ON DELETE SET NULL,
    acknowledged_reason TEXT,
    acknowledged_at     TEXT,
    suppressed_until    TEXT,
    detected_at         TEXT NOT NULL,
    last_seen_at        TEXT NOT NULL,
    resolved_at         TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_readiness_findings_identity
    ON readiness_findings(org_id, rule_code, entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_readiness_findings_scope
    ON readiness_findings(org_id, status, severity);

-- ── PLAN-36 P05: Evidence collection campaigns ─────────────────────────────
-- Confirmed by direct research that GRID's grid_evidence_items/files (hard
-- FK'd to grid_controls, no module/entity_type polymorphism, no org_id, no
-- request-before-a-file-exists phase) cannot be generalized to this --
-- these are new tables, not a rename of something existing. evidence_id
-- below points at the *canonical* Evidence Vault row once submitted; this
-- table never stores a file itself (never a second file store).
CREATE TABLE IF NOT EXISTS evidence_campaigns (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id                 INTEGER NOT NULL REFERENCES organizations(id),
    business_unit_id       INTEGER REFERENCES business_units(id),
    name                   TEXT NOT NULL,
    description            TEXT DEFAULT '',
    owner_user_id          INTEGER REFERENCES users(id) ON DELETE SET NULL,
    start_date             TEXT,
    due_date               TEXT NOT NULL,
    status                 TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','active','closed')),
    recurrence             TEXT NOT NULL DEFAULT 'none' CHECK(recurrence IN ('none','monthly','quarterly','annual')),
    recurrence_source_id   INTEGER REFERENCES evidence_campaigns(id) ON DELETE SET NULL,
    closed_at              TEXT,
    closed_by              INTEGER REFERENCES users(id) ON DELETE SET NULL,
    close_override_reason  TEXT,
    created_by             INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evidence_campaigns_org ON evidence_campaigns(org_id, status);

-- Polymorphic like evidence_links (module/entity_type/entity_id), not
-- hard-wired to one module's own record table -- a request can be "submit
-- evidence for this GRID control" or "this BCM plan" or "this ARIA
-- control" without a schema change.
CREATE TABLE IF NOT EXISTS evidence_requests (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id          INTEGER NOT NULL REFERENCES organizations(id),
    business_unit_id INTEGER REFERENCES business_units(id),
    campaign_id     INTEGER REFERENCES evidence_campaigns(id) ON DELETE SET NULL,
    module          TEXT NOT NULL,
    entity_type     TEXT NOT NULL,
    entity_id       TEXT NOT NULL,
    title           TEXT NOT NULL,
    instructions    TEXT DEFAULT '',
    assignee_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,
    reviewer_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,
    due_date        TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'requested'
                    CHECK(status IN ('requested','submitted','in_review','accepted','returned','overdue','cancelled')),
    evidence_id     INTEGER REFERENCES evidence_items(id) ON DELETE SET NULL,
    submitted_at    TEXT,
    reviewed_by     INTEGER REFERENCES users(id) ON DELETE SET NULL,
    reviewed_at     TEXT,
    review_notes    TEXT DEFAULT '',
    lock_version    INTEGER NOT NULL DEFAULT 1,
    created_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evidence_requests_campaign ON evidence_requests(campaign_id);
CREATE INDEX IF NOT EXISTS idx_evidence_requests_org_status ON evidence_requests(org_id, status);
CREATE INDEX IF NOT EXISTS idx_evidence_requests_assignee ON evidence_requests(assignee_id, status);
CREATE INDEX IF NOT EXISTS idx_evidence_requests_reviewer ON evidence_requests(reviewer_id, status);

-- Append-only, same shape as erm_risk_workflow_history (the codebase's own
-- established precedent for a dense per-transition history alongside a
-- mutable current-state row -- audit_log stays for terminal/coarse events).
CREATE TABLE IF NOT EXISTS evidence_request_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id   INTEGER NOT NULL REFERENCES evidence_requests(id) ON DELETE CASCADE,
    from_status  TEXT,
    to_status    TEXT NOT NULL,
    changed_by   INTEGER REFERENCES users(id) ON DELETE SET NULL,
    notes        TEXT,
    changed_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evidence_request_events_request ON evidence_request_events(request_id);

-- ── PLAN-36 P06: Saved views and permission-safe bulk actions ─────────────
-- filter_json only ever stores query-PARAMETER names/values already
-- accepted by the owning module's own existing, already-safely-parameterized
-- list route -- validated against that module's registered allowlist at
-- write time (modules/saved_views/data_service.py's register_view_schema).
-- This table never stores SQL, a URL, HTML, or a capability decision, and
-- there is no SQL-generation step anywhere in this module: applying a
-- saved view is just replaying its stored params onto the same endpoint a
-- user would otherwise fill in by hand.
CREATE TABLE IF NOT EXISTS saved_views (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    org_id          INTEGER NOT NULL REFERENCES organizations(id),
    module          TEXT NOT NULL,
    view_key        TEXT NOT NULL,
    name            TEXT NOT NULL,
    shared          INTEGER NOT NULL DEFAULT 0,
    filter_json     TEXT NOT NULL DEFAULT '{}',
    sort_field      TEXT,
    sort_dir        TEXT NOT NULL DEFAULT 'asc' CHECK(sort_dir IN ('asc','desc')),
    columns_json    TEXT,
    is_default      INTEGER NOT NULL DEFAULT 0,
    schema_version  INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_saved_views_owner ON saved_views(owner_user_id, module, view_key);
CREATE INDEX IF NOT EXISTS idx_saved_views_shared ON saved_views(org_id, module, view_key, shared);
CREATE UNIQUE INDEX IF NOT EXISTS uq_saved_views_default
    ON saved_views(owner_user_id, module, view_key) WHERE is_default = 1;

-- One row per completed bulk-action run, keyed so a retried request with
-- the same idempotency key returns the original outcome instead of
-- re-applying the action a second time.
CREATE TABLE IF NOT EXISTS bulk_action_runs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key  TEXT NOT NULL,
    org_id           INTEGER NOT NULL REFERENCES organizations(id),
    module           TEXT NOT NULL,
    action_name      TEXT NOT NULL,
    actor_id         INTEGER REFERENCES users(id) ON DELETE SET NULL,
    result_json      TEXT NOT NULL,
    created_at       TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_bulk_action_runs_key
    ON bulk_action_runs(org_id, module, action_name, idempotency_key);

-- ── Sentinel: AI Impact Assessments (AIIA) ────────────────────────────────
CREATE TABLE IF NOT EXISTS sentinel_aiia (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    ref_number          TEXT UNIQUE NOT NULL,
    title               TEXT NOT NULL,
    ai_system_name      TEXT,
    application_id      INTEGER,
    department          TEXT,
    owner               TEXT,
    system_description  TEXT,
    business_process    TEXT,
    deployment_env      TEXT,
    third_party         INTEGER DEFAULT 0,
    third_party_details TEXT,
    outputs_decisions   TEXT,
    influences_customers INTEGER DEFAULT 0,
    autonomy_level      TEXT DEFAULT 'decision_support',
    data_categories     TEXT,
    sensitive_data      INTEGER DEFAULT 0,
    stakeholders_direct TEXT,
    stakeholders_indirect TEXT,
    overall_classification TEXT,
    mitigation_measures TEXT,
    residual_classification TEXT,
    status              TEXT DEFAULT 'draft',
    ever_approved       INTEGER NOT NULL DEFAULT 0,
    ropa_id             INTEGER,
    dpia_id             INTEGER,
    business_unit_id    INTEGER,
    created_by          INTEGER,
    created_at          TEXT DEFAULT (datetime('now')),
    updated_at          TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS sentinel_aiia_dimensions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    order_idx   INTEGER DEFAULT 0,
    is_active   INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS sentinel_aiia_impacts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    aiia_id        INTEGER NOT NULL REFERENCES sentinel_aiia(id) ON DELETE CASCADE,
    dimension_name TEXT NOT NULL,
    applicable     INTEGER DEFAULT 1,
    description    TEXT,
    likelihood     INTEGER,
    impact         INTEGER,
    UNIQUE(aiia_id, dimension_name)
);
CREATE INDEX IF NOT EXISTS idx_aiia_impacts ON sentinel_aiia_impacts(aiia_id);

-- ── ORM: AI controls catalogue + AIMS/ORAAT risk engine (PLAN-21) ─────────
CREATE TABLE IF NOT EXISTS ai_control_catalogue (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ref         TEXT NOT NULL,
    title       TEXT NOT NULL,
    description TEXT,
    pillar      TEXT DEFAULT 'Process',
    source      TEXT DEFAULT 'custom',
    is_active   INTEGER DEFAULT 1,
    business_unit_id INTEGER,
    created_at  TEXT DEFAULT (datetime('now')),
    updated_at  TEXT DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_aicc_ref ON ai_control_catalogue(lower(trim(ref)));
CREATE TABLE IF NOT EXISTS aims_assessments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ref         TEXT UNIQUE NOT NULL,
    title       TEXT NOT NULL,
    mode        TEXT DEFAULT 'aims',
    status      TEXT DEFAULT 'draft',
    eval_date   TEXT,
    business_unit_id INTEGER,
    created_by  INTEGER,
    created_at  TEXT DEFAULT (datetime('now')),
    updated_at  TEXT DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS aims_risks (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    assessment_id       INTEGER NOT NULL REFERENCES aims_assessments(id) ON DELETE CASCADE,
    ref                 TEXT,
    strategic_objective TEXT,
    ai_objective        TEXT,
    risk_description    TEXT NOT NULL,
    contributing_factors TEXT,
    impacted_pillar     TEXT,
    likelihood          INTEGER DEFAULT 5,
    impact              INTEGER DEFAULT 5,
    emv_inherent        REAL,
    risk_owner          TEXT,
    rr_target           REAL,
    rr_appetite         REAL,
    rr_tolerance        REAL,
    catalogue_control_id INTEGER,
    in_scope            INTEGER DEFAULT 1,
    implemented         INTEGER DEFAULT 0,
    scope_justification TEXT,
    status              TEXT DEFAULT 'open',
    created_at          TEXT DEFAULT (datetime('now')),
    updated_at          TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_aims_risks_assessment ON aims_risks(assessment_id);
CREATE TABLE IF NOT EXISTS aims_risk_applications (
    risk_id INTEGER NOT NULL REFERENCES aims_risks(id) ON DELETE CASCADE,
    application_id INTEGER NOT NULL REFERENCES applications(id),
    linked_by INTEGER NOT NULL REFERENCES users(id),
    linked_at TEXT NOT NULL,
    PRIMARY KEY (risk_id, application_id)
);
CREATE INDEX IF NOT EXISTS idx_aims_risk_applications_app ON aims_risk_applications(application_id);
CREATE TABLE IF NOT EXISTS aims_risk_controls (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    risk_id             INTEGER NOT NULL REFERENCES aims_risks(id) ON DELETE CASCADE,
    catalogue_control_id INTEGER,
    control_detail      TEXT,
    evidence            TEXT,
    control_owner       TEXT,
    ice_score           INTEGER DEFAULT 0,
    treatment           TEXT DEFAULT 'mitigate',
    action_steps        TEXT,
    treatment_cost      REAL DEFAULT 0,
    responsible         TEXT,
    interdependency     TEXT,
    due_date            TEXT,
    status              TEXT DEFAULT 'open',
    created_at          TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_aims_rc_risk ON aims_risk_controls(risk_id);

-- Reviewed register workbook previews. A file's cells are never executed or
-- promoted into a live use, score or approval by the preview step.
CREATE TABLE IF NOT EXISTS register_import_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id INTEGER NOT NULL,
    business_unit_id INTEGER,
    kind TEXT NOT NULL CHECK (kind IN ('ai_systems', 'ai_risks')),
    assessment_id INTEGER,
    file_name TEXT NOT NULL,
    file_sha256 TEXT NOT NULL,
    profile_version TEXT NOT NULL,
    rows TEXT NOT NULL,
    warnings TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'previewed',
    version INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    confirmed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_register_import_org ON register_import_batches(org_id,kind,status);

-- Workbook claims are review material, never controlled policies or accepted mappings.
CREATE TABLE IF NOT EXISTS aria_document_register_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id INTEGER NOT NULL,
    business_unit_id INTEGER,
    file_name TEXT NOT NULL,
    file_sha256 TEXT NOT NULL,
    source_bytes BYTEA,
    source_evidence_id INTEGER REFERENCES evidence_items(id),
    rows TEXT NOT NULL,
    warnings TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'previewed',
    version INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    confirmed_at TEXT
);
CREATE TABLE IF NOT EXISTS aria_document_register_claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES aria_document_register_batches(id),
    org_id INTEGER NOT NULL,
    business_unit_id INTEGER,
    document_code TEXT NOT NULL,
    document_version TEXT NOT NULL,
    title TEXT NOT NULL,
    source_json TEXT NOT NULL,
    matched_document_id INTEGER REFERENCES aria_documents(id),
    state TEXT NOT NULL DEFAULT 'pending_review',
    version INTEGER NOT NULL DEFAULT 1,
    reviewed_by INTEGER,
    reviewed_at TEXT,
    UNIQUE(batch_id,document_code,document_version)
);
CREATE INDEX IF NOT EXISTS idx_aria_register_claims_org ON aria_document_register_claims(org_id,state);
-- The customer's retention choice for one confirmed source workbook (modules/aria/register_source_retention.py).
-- A purge removes the file only; the Vault row, its hash and the claims stay.
CREATE TABLE IF NOT EXISTS register_source_retention (
    evidence_id INTEGER PRIMARY KEY REFERENCES evidence_items(id),
    delete_after TEXT,
    hold_reason TEXT,
    set_by INTEGER REFERENCES users(id),
    set_at TEXT DEFAULT (datetime('now')),
    purged_at TEXT,
    purged_hash TEXT
);

-- ── AI governance (G3): which canonical control an AI control corresponds to ─
-- Confirmed by a reviewer, never inferred. The proof held for the canonical control is then shown against the AI control.
CREATE TABLE IF NOT EXISTS ai_control_mappings (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    ai_control_id         INTEGER NOT NULL REFERENCES ai_control_catalogue(id) ON DELETE CASCADE,
    canonical_control_id  INTEGER NOT NULL REFERENCES canonical_controls(id) ON DELETE CASCADE,
    note                  TEXT,
    created_by            INTEGER REFERENCES users(id),
    created_at            TEXT DEFAULT (datetime('now')),
    UNIQUE (ai_control_id, canonical_control_id)
);
CREATE INDEX IF NOT EXISTS idx_ai_control_mappings_canonical ON ai_control_mappings(canonical_control_id);
"""

# ── PostgreSQL schema variants ─────────────────────────────────────────────────
# Applied once at module load; keeps SQLite strings unchanged.
_PG_SCHEMA_SUBS = [
    # Strip SQLite-only pragmas
    (re.compile(r'^[ \t]*PRAGMA\s+\w[^;]*;?\s*$', re.MULTILINE | re.IGNORECASE), ""),
    # Primary key sequence
    (re.compile(r'\bINTEGER PRIMARY KEY AUTOINCREMENT\b'), "SERIAL PRIMARY KEY"),
    # Timestamp column type + default
    (re.compile(r"\bTEXT NOT NULL DEFAULT \(datetime\('now'\)\)"), "TIMESTAMPTZ NOT NULL DEFAULT NOW()"),
    (re.compile(r"\bTEXT DEFAULT \(datetime\('now'\)\)"), "TIMESTAMPTZ DEFAULT NOW()"),
    (re.compile(r"\bTEXT DEFAULT \(date\('now'\)\)"), "DATE DEFAULT CURRENT_DATE"),
    # Float columns
    (re.compile(r'\bREAL\b'), "DOUBLE PRECISION"),
]


def _to_pg_schema(sql: str) -> str:
    for pat, repl in _PG_SCHEMA_SUBS:
        sql = pat.sub(repl, sql)
    return sql


# Required PostgreSQL policy-version FKs. The first three are stripped from
# aria_policy_drafts's CREATE TABLE to break its cycle with
# aria_policy_versions, then re-added after both tables exist. The final three
# normally arrive through _COLUMN_MIGRATIONS, but must also be repaired when a
# partially-applied upgrade left the columns without their constraints.
_ARIA_POLICY_REQUIRED_FKS = (
    ("fk_aria_drafts_base_version", "aria_policy_drafts", "base_version_id",
     "aria_policy_versions", "id"),
    ("fk_aria_drafts_copied_version", "aria_policy_drafts", "copied_from_version_id",
     "aria_policy_versions", "id"),
    ("fk_aria_drafts_committed_version", "aria_policy_drafts", "committed_version_id",
     "aria_policy_versions", "id"),
    ("fk_aria_documents_current_policy_version", "aria_documents", "current_policy_version_id",
     "aria_policy_versions", "id"),
    ("fk_evidence_items_aria_policy_version", "evidence_items", "aria_policy_version_id",
     "aria_policy_versions", "id"),
    ("fk_grid_evidence_files_aria_policy_version", "grid_evidence_files", "aria_policy_version_id",
     "aria_policy_versions", "id"),
)
_ARIA_DRAFTS_DEFERRED_FKS = tuple(
    spec for spec in _ARIA_POLICY_REQUIRED_FKS
    if spec[1] == "aria_policy_drafts"
)


def _break_pg_fk_cycle(sql: str) -> str:
    """PostgreSQL, unlike SQLite, rejects an inline REFERENCES to a table
    that does not exist yet. aria_policy_drafts is created before
    aria_policy_versions but carries three forward FKs to it
    (base_version_id, copied_from_version_id, committed_version_id), while
    aria_policy_versions references back (draft_id) -- a genuine cycle
    SQLite tolerates and PG rejects at DDL time (UndefinedTable). Strip
    those three inline FKs from the aria_policy_drafts CREATE so the table
    builds with plain INTEGER columns; they are re-added as named
    constraints in _run_pg_alters once aria_policy_versions exists (see
    _ARIA_DRAFTS_DEFERRED_FKS). Scoped to the aria_policy_drafts block so
    the valid self-reference inside aria_policy_versions (base_version_id
    -> its own id) and every forward-safe REFERENCES aria_policy_versions
    in later tables are left exactly as they are. This is the only FK
    cycle in the entire schema (verified across all 179 tables)."""
    m = re.search(
        r'CREATE TABLE IF NOT EXISTS aria_policy_drafts\s*\(.*?\n\);',
        sql, re.S,
    )
    if not m:
        raise RuntimeError(
            "PostgreSQL schema rewrite could not find aria_policy_drafts"
        )
    stripped = m.group(0)
    for _, _, column, ref_table, ref_column in _ARIA_DRAFTS_DEFERRED_FKS:
        pattern = re.compile(
            rf"(?m)^(\s*{re.escape(column)}\s+INTEGER)\s+REFERENCES\s+"
            rf"{re.escape(ref_table)}\({re.escape(ref_column)}\)([ \t]*,?[ \t]*)$"
        )
        stripped, replacements = pattern.subn(r"\1\2", stripped, count=1)
        if replacements != 1:
            raise RuntimeError(
                "PostgreSQL schema rewrite expected exactly one inline FK for "
                f"aria_policy_drafts.{column}, found {replacements}"
            )
    return sql[:m.start()] + stripped + sql[m.end():]


_SHARED_TABLES_PG    = _to_pg_schema(_SHARED_TABLES)
_PLATFORM_TABLES_PG  = _to_pg_schema(_PLATFORM_TABLES)
_ARIA_TABLES_PG      = _break_pg_fk_cycle(_to_pg_schema(_ARIA_TABLES))
_GRID_TABLES_PG      = _to_pg_schema(_GRID_TABLES)
_BCM_TABLES_PG       = _to_pg_schema(_BCM_TABLES)
_SENTINEL_TABLES_PG  = _to_pg_schema(_SENTINEL_TABLES)
_ERM_ORM_TABLES_PG   = _to_pg_schema(_ERM_ORM_TABLES)


_COLUMN_MIGRATIONS = [
        # (table, column, definition)
        ("aria_document_register_batches", "source_bytes", "BYTEA"),
        ("aria_document_register_batches", "source_evidence_id", "INTEGER REFERENCES evidence_items(id)"),
        ("report_run_signoffs", "assurance_reviewed", "INTEGER NOT NULL DEFAULT 0"),
        ("org_relationships", "ended_by", "INTEGER"),
        ("org_relationships", "end_reason", "TEXT"),
        ("aria_frameworks", "is_active", "INTEGER DEFAULT 1"),
        ("aria_frameworks", "relevant_modules", "TEXT DEFAULT ''"),
        ("users", "avatar_initials", "TEXT"),
        ("users", "must_change_password", "INTEGER DEFAULT 0"),
        ("users", "org_id", "INTEGER REFERENCES organizations(id)"),
        ("users", "is_super_admin", "INTEGER DEFAULT 0"),
        ("api_keys", "org_id", "INTEGER REFERENCES organizations(id)"),
        # API keys live in public; unit IDs refer to the organization's tenant schema.
        ("api_keys", "business_unit_id", "INTEGER"),
        ("audit_log", "org_id", "INTEGER REFERENCES organizations(id)"),
        ("sessions", "mfa_pending", "INTEGER DEFAULT 0"),
        # What became of the demo request notice to the operator: provider_accepted, logged_only, failed... (E2)
        ("demo_requests", "notify_status", "TEXT"),
        ("user_mfa", "last_accepted_step", "INTEGER"),
        ("controls", "document_title", "TEXT DEFAULT ''"),
        ("controls", "version", "TEXT DEFAULT '1.0'"),
        ("sla_instances", "escalation_due", "TEXT"),
        ("sla_instances", "escalated_at", "TEXT"),
        ("sla_instances", "breach_type", "TEXT"),
        ("sla_instances", "org_id", "INTEGER REFERENCES organizations(id)"),
        ("evidence_items", "file_hash", "TEXT"),
        ("evidence_items", "parent_id", "INTEGER REFERENCES evidence_items(id)"),
        ("grid_audits", "end_date", "TEXT"),
        ("grid_audits", "scope", "TEXT DEFAULT ''"),
        ("grid_audits", "objective", "TEXT DEFAULT ''"),
        ("grid_audits", "criteria", "TEXT DEFAULT ''"),
        ("grid_audits", "methodology", "TEXT DEFAULT ''"),
        ("grid_audits", "conclusion", "TEXT DEFAULT ''"),
        # CAP lifecycle fields for non-conformances
        ("grid_non_conformances", "preventive_action", "TEXT"),
        ("grid_non_conformances", "target_date", "TEXT"),
        ("grid_non_conformances", "verification_notes", "TEXT"),
        ("grid_non_conformances", "verified_by", "INTEGER REFERENCES users(id)"),
        ("grid_non_conformances", "verified_at", "TEXT"),
        ("grid_non_conformances", "cap_status", "TEXT DEFAULT 'Open'"),
        # Management response workflow
        ("grid_non_conformances", "response_deadline", "TEXT"),
        ("grid_non_conformances", "effectiveness_review", "TEXT"),
        ("grid_non_conformances", "mgmt_response", "TEXT"),
        ("grid_non_conformances", "mgmt_response_by", "INTEGER REFERENCES users(id)"),
        ("grid_non_conformances", "mgmt_response_at", "TEXT"),
        ("grid_non_conformances", "mgmt_response_status", "TEXT"),
        # Follow-up audit linking
        ("grid_audits", "parent_audit_id", "INTEGER REFERENCES grid_audits(id)"),
        # NC carry-forward: tracks which NC in the parent audit this was copied from
        ("grid_non_conformances", "source_nc_id", "INTEGER REFERENCES grid_non_conformances(id)"),
        # Audit sign-off & locking
        ("grid_audits", "is_locked", "INTEGER DEFAULT 0"),
        ("grid_audits", "locked_at", "TEXT"),
        ("grid_audits", "locked_by", "INTEGER REFERENCES users(id)"),
        ("grid_audits", "first_signed_at", "TEXT"),
        # Audit workflow plan B6 and C1: a per-audit finding number (the counter is never wound back, so a deleted
        # finding's number is not re-used) and when a control last changed status
        ("grid_audits", "nc_seq", "INTEGER DEFAULT 0"),
        ("grid_non_conformances", "ref_no", "INTEGER"),
        ("grid_controls", "status_changed_at", "TEXT"),
        # ARIA document lifecycle
        ("aria_documents", "ai_draft_body", "TEXT"),
        ("aria_documents", "file_path", "TEXT"),
        ("aria_documents", "file_name", "TEXT"),
        ("aria_documents", "file_size", "INTEGER DEFAULT 0"),
        ("aria_documents", "template_id", "INTEGER REFERENCES aria_doc_templates(id)"),
        ("aria_documents", "branded_file_path", "TEXT"),
        ("aria_documents", "reviewed_by", "INTEGER REFERENCES users(id)"),
        ("aria_documents", "reviewed_at", "TEXT"),
        # PLAN-35: ARIA policy authoring — projection columns on the existing
        # document identity table. org_id is nullable (legacy rows predate
        # organizations); the service requires it for every new/adopted record.
        ("aria_documents", "org_id", "INTEGER REFERENCES organizations(id)"),
        ("aria_documents", "owner_user_id", "INTEGER REFERENCES users(id) ON DELETE SET NULL"),
        ("aria_documents", "current_policy_version_id", "INTEGER REFERENCES aria_policy_versions(id)"),
        ("aria_documents", "policy_workflow_managed", "INTEGER NOT NULL DEFAULT 0"),
        ("aria_documents", "archived_at", "TEXT"),
        ("aria_documents", "lock_version", "INTEGER NOT NULL DEFAULT 1"),
        # PLAN-35: template scope, soft retirement, and integrity hash
        ("aria_doc_templates", "org_id", "INTEGER REFERENCES organizations(id)"),
        ("aria_doc_templates", "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        ("aria_doc_templates", "is_active", "INTEGER NOT NULL DEFAULT 1"),
        ("aria_doc_templates", "file_sha256", "TEXT"),
        ("aria_doc_templates", "updated_at", "TEXT"),
        # Design profile (plans/2026-11-aria-template-build-ledger.md). design_state NULL is a template uploaded
        # before designs were read; it is read the first time a document is built with it, then it is 'ready'.
        ("aria_doc_templates", "design_state", "TEXT"),
        ("aria_doc_templates", "profile_json", "TEXT"),
        ("aria_doc_templates", "profile_sha256", "TEXT"),
        ("aria_doc_templates", "profile_issues_json", "TEXT"),
        ("aria_doc_templates", "extractor_version", "INTEGER"),
        ("aria_doc_templates", "preview_path", "TEXT"),
        ("aria_doc_templates", "preview_sha256", "TEXT"),
        # PLAN-35: version-keyed evidence references (nullable; legacy evidence
        # keeps its existing path, a typed reference takes precedence when present)
        ("evidence_items", "aria_policy_version_id", "INTEGER REFERENCES aria_policy_versions(id)"),
        ("grid_evidence_files", "aria_policy_version_id", "INTEGER REFERENCES aria_policy_versions(id)"),
        ("grid_evidence_versions", "status", "TEXT"),
        ("grid_evidence_versions", "approved_by", "INTEGER REFERENCES users(id)"),
        ("grid_evidence_versions", "approved_at", "TEXT"),
        # PLAN-35 T09: lets emit() de-duplicate a caller-supplied stable key
        # (e.g. a publication_key) so a crash/lease-reclaim replay of the
        # same logical event never re-runs handlers/webhooks a second time.
        ("events", "dedup_key", "TEXT"),
        # AI governance G1b: delivery that survives a crash. The row is written with the source change (see
        # core.events.enqueue) or just before the handlers run; a sweeper retries what has not been delivered,
        # with a cap, then marks it dead for an administrator. org_id says which tenant the handlers act in.
        ("events", "attempts", "INTEGER DEFAULT 0"),
        ("events", "last_error", "TEXT"),
        ("events", "next_attempt_at", "TEXT"),
        ("events", "dead_lettered_at", "TEXT"),
        ("events", "org_id", "INTEGER"),
        # PLAN-35 T11 review fix: correlates a side effect back to the exact
        # event occurrence that created it, so a dedup_key replay (which
        # now reruns a handler that never finished, not just a handler that
        # never started) can recognize its own earlier attempt instead of
        # creating a duplicate. Nullable: every pre-existing row and every
        # handler invocation with no dedup_key at all (the vast majority)
        # simply never sets it, matching current behavior exactly.
        ("task_board", "source_event_id", "INTEGER REFERENCES events(id)"),
        ("workflow_instances", "source_event_id", "INTEGER REFERENCES events(id)"),
        ("workflow_instances", "org_id", "INTEGER REFERENCES organizations(id)"),
        # Sentinel DPIA — columns referenced by data_service but missing from CREATE TABLE
        ("sentinel_dpias", "org_name", "TEXT"),
        ("sentinel_dpias", "controller_name", "TEXT"),
        ("sentinel_dpias", "dpo_name", "TEXT"),
        ("sentinel_dpias", "dpo_email", "TEXT"),
        ("sentinel_dpias", "activity_type", "TEXT"),
        ("sentinel_dpias", "activity_desc", "TEXT"),
        ("sentinel_dpias", "purpose", "TEXT"),
        ("sentinel_dpias", "legal_basis", "TEXT"),
        ("sentinel_dpias", "special_cats", "TEXT DEFAULT '[]'"),
        ("sentinel_dpias", "subject_count", "TEXT"),
        ("sentinel_dpias", "retention", "TEXT"),
        ("sentinel_dpias", "systems", "TEXT"),
        ("sentinel_dpias", "processors", "TEXT"),
        ("sentinel_dpias", "intl_transfer", "TEXT"),
        ("sentinel_dpias", "transfer_dest", "TEXT"),
        ("sentinel_dpias", "transfer_mech", "TEXT"),
        ("sentinel_dpias", "overall_risk", "TEXT"),
        ("sentinel_dpias", "residual_risk", "TEXT"),
        ("sentinel_dpias", "dpo_consulted", "INTEGER DEFAULT 0"),
        ("sentinel_dpias", "auth_consulted", "INTEGER DEFAULT 0"),
        ("sentinel_dpias", "subjects_consulted", "INTEGER DEFAULT 0"),
        ("sentinel_dpias", "consult_notes", "TEXT"),
        ("sentinel_dpias", "ai_research", "TEXT"),
        ("sentinel_dpias", "ai_full_dpia", "TEXT"),
        ("sentinel_dpias", "ropa_id", "INTEGER"),
        ("sentinel_dpias", "due_date", "TEXT"),
        # Sentinel RoPA — columns in _ROPA_FIELDS missing from CREATE TABLE
        ("sentinel_ropa", "subject_count", "TEXT"),
        ("sentinel_ropa", "systems", "TEXT"),
        ("sentinel_ropa", "processors", "TEXT"),
        ("sentinel_ropa", "intl_transfers", "TEXT"),
        ("sentinel_ropa", "transfer_dest", "TEXT"),
        ("sentinel_ropa", "transfer_safeguard", "TEXT"),
        ("sentinel_ropa", "security_measures", "TEXT DEFAULT '[]'"),
        ("sentinel_ropa", "ai_risk_notes", "TEXT"),
        ("sentinel_ropa", "review_date", "TEXT"),
        # Sentinel RoPA — DPO fields used when spawning DPIAs
        ("sentinel_ropa", "controller_name", "TEXT"),
        ("sentinel_ropa", "dpo_name", "TEXT"),
        ("sentinel_ropa", "dpo_email", "TEXT"),
        # Sentinel RoPA — risk level column (in CREATE TABLE but missing from older DBs)
        ("sentinel_ropa", "risk_level", "TEXT DEFAULT 'low'"),
        # Extra fields in jurisdiction-aware record profiles. Existing columns remain authoritative.
        ("sentinel_ropa", "details", "TEXT"),
        ("sentinel_dpias", "details", "TEXT"),
        ("sentinel_aiia", "details", "TEXT"),
        ("sentinel_controllers", "representative", "TEXT"),
        ("sentinel_controllers", "representative_contact", "TEXT"),
        ("sentinel_controllers", "record_owner", "TEXT"),
        ("sentinel_controllers", "last_full_review", "TEXT"),
        # Sentinel Breach — columns referenced by _BREACH_FIELDS but missing from original CREATE TABLE
        ("sentinel_breaches", "discovery_date", "TEXT"),
        ("sentinel_breaches", "incident_date", "TEXT"),
        ("sentinel_breaches", "breach_type", "TEXT"),
        ("sentinel_breaches", "remediation", "TEXT"),
        ("sentinel_breaches", "authority_notify_date", "TEXT"),
        ("sentinel_breaches", "authority_ref", "TEXT"),
        ("sentinel_breaches", "subjects_notify_date", "TEXT"),
        ("sentinel_breaches", "ai_assessment", "TEXT"),
        # Sentinel Breach — notification tracking columns
        ("sentinel_breaches", "notify_deadline", "TEXT"),
        ("sentinel_breaches", "breach_notified_24h", "INTEGER DEFAULT 0"),
        ("sentinel_breaches", "breach_notified_6h", "INTEGER DEFAULT 0"),
        # BCM-12/13: BIA MTPD + calculated criticality
        ("bcm_bia_records", "mtpd_hours", "INTEGER"),
        ("bcm_bia_records", "calc_criticality", "TEXT"),
        ("bcm_bia_records", "calc_notes", "TEXT"),
        # PLAN-22: BIA questionnaire (ISO 22301) Part 1 + Part 2 fields
        ("bcm_bia_records", "key_tasks", "TEXT"),
        ("bcm_bia_records", "obligations", "TEXT"),
        ("bcm_bia_records", "deadlines", "TEXT"),
        ("bcm_bia_records", "peak_periods", "TEXT"),
        ("bcm_bia_records", "peak_workload", "TEXT"),
        ("bcm_bia_records", "min_acceptable_level", "TEXT"),
        ("bcm_bia_records", "resume_period", "TEXT"),
        ("bcm_bia_records", "suggested_rto_hours", "INTEGER"),
        ("bcm_bia_records", "business_process_id", "INTEGER"),
        # BCM-17: Plan activation columns
        ("bcm_plans", "is_active_plan", "INTEGER DEFAULT 0"),
        ("bcm_plans", "activated_at", "TEXT"),
        ("bcm_plans", "activated_by", "TEXT"),
        ("bcm_plans", "activation_reason", "TEXT"),
        # BCM-18: Plan extra fields (UI sends these)
        ("bcm_plans", "plan_type", "TEXT"),
        ("bcm_plans", "department", "TEXT"),
        ("bcm_plans", "description", "TEXT"),
        ("bcm_plans", "review_frequency", "TEXT"),
        # BCM-19: Incident extra fields (UI sends these)
        ("bcm_incidents", "impact", "TEXT"),
        ("bcm_incidents", "assigned_to", "TEXT"),
        ("bcm_incidents", "declared_at", "TEXT"),
        # ── Evidence links — soft-delete audit trail ──
        ("evidence_links", "deleted_at", "TEXT"),
        ("evidence_links", "deleted_by", "INTEGER REFERENCES users(id)"),
        # ── S-1: sentinel_consent — subject + date fields used by data_service ──
        ("sentinel_consent", "subject_id",       "TEXT"),
        ("sentinel_consent", "subject_name",      "TEXT"),
        ("sentinel_consent", "subject_email",     "TEXT"),
        ("sentinel_consent", "consent_date",      "TEXT"),
        ("sentinel_consent", "expiry_date",       "TEXT"),
        ("sentinel_consent", "withdrawal_date",   "TEXT"),
        ("sentinel_consent", "evidence",          "TEXT"),
        # ── S-2: sentinel_controllers — richer controller/DPO/regulator profile ──
        ("sentinel_controllers", "registration_number", "TEXT"),
        ("sentinel_controllers", "country",             "TEXT"),
        ("sentinel_controllers", "address",             "TEXT"),
        ("sentinel_controllers", "sector",              "TEXT"),
        ("sentinel_controllers", "controller_name",     "TEXT"),
        ("sentinel_controllers", "controller_email",    "TEXT"),
        ("sentinel_controllers", "controller_phone",    "TEXT"),
        ("sentinel_controllers", "dpo_name",            "TEXT"),
        ("sentinel_controllers", "dpo_email",           "TEXT"),
        ("sentinel_controllers", "dpo_phone",           "TEXT"),
        ("sentinel_controllers", "regulator_name",      "TEXT"),
        ("sentinel_controllers", "regulator_ref",       "TEXT"),
        ("sentinel_controllers", "regulation",          "TEXT DEFAULT 'GDPR'"),
        # ── S-3: sentinel_transfers — extra fields used by data_service ──
        ("sentinel_transfers", "ropa_id",          "INTEGER REFERENCES sentinel_ropa(id)"),
        ("sentinel_transfers", "transfer_type",    "TEXT"),
        ("sentinel_transfers", "safeguard_detail", "TEXT"),
        ("sentinel_transfers", "adequacy_decision","TEXT"),
        ("sentinel_transfers", "frequency",        "TEXT"),
        ("sentinel_transfers", "volume",           "TEXT"),
        # ── S-4: sentinel_retention — extra fields used by data_service ──
        ("sentinel_retention", "trigger_event", "TEXT"),
        ("sentinel_retention", "regulation",    "TEXT DEFAULT 'GDPR'"),
        # ── S-5: sentinel_security_measures — extra fields used by data_service ──
        ("sentinel_security_measures", "implementation_date", "TEXT"),
        ("sentinel_security_measures", "evidence",            "TEXT"),
        ("sentinel_security_measures", "regulation",          "TEXT DEFAULT 'GDPR'"),
        # ── S-6: sentinel_policies — rich policy management fields ──
        ("sentinel_policies", "department",    "TEXT"),
        ("sentinel_policies", "regulation",    "TEXT DEFAULT 'GDPR'"),
        ("sentinel_policies", "file_path",     "TEXT"),
        ("sentinel_policies", "file_name",     "TEXT"),
        ("sentinel_policies", "expiry_date",   "TEXT"),
        ("sentinel_policies", "approved_by",   "TEXT"),
        ("sentinel_policies", "approved_date", "TEXT"),
        ("sentinel_policies", "next_review",   "TEXT"),
        ("sentinel_policies", "tags",          "TEXT"),
        # ── S-6b (2026-11-28): fields the create helpers have always written but no table had, so creating a
        #    transfer, retention rule, security measure, policy or privacy notice failed on every database ──
        ("sentinel_transfers", "recipient_name", "TEXT"),
        ("sentinel_transfers", "safeguard",      "TEXT"),
        ("sentinel_transfers", "regulation",     "TEXT DEFAULT 'GDPR'"),
        ("sentinel_retention", "disposal_method", "TEXT"),
        ("sentinel_retention", "owner",           "TEXT"),
        ("sentinel_security_measures", "owner",   "TEXT"),
        ("sentinel_policies", "policy_type",      "TEXT"),
        ("sentinel_policies", "description",      "TEXT"),
        ("sentinel_privacy_notices", "regulation",     "TEXT DEFAULT 'GDPR'"),
        ("sentinel_privacy_notices", "audience",       "TEXT"),
        ("sentinel_privacy_notices", "content",        "TEXT"),
        ("sentinel_privacy_notices", "published_date", "TEXT"),
        # ── S-7: sentinel_training — individual attendance record fields ──
        ("sentinel_training", "training_name",   "TEXT"),
        ("sentinel_training", "training_type",   "TEXT"),
        ("sentinel_training", "staff_name",      "TEXT"),
        ("sentinel_training", "staff_email",     "TEXT"),
        ("sentinel_training", "department",      "TEXT"),
        ("sentinel_training", "completion_date", "TEXT"),
        ("sentinel_training", "expiry_date",     "TEXT"),
        ("sentinel_training", "score",           "REAL"),
        ("sentinel_training", "passed",          "INTEGER DEFAULT 0"),
        ("sentinel_training", "certificate_no",  "TEXT"),
        ("sentinel_training", "trainer",         "TEXT"),
        ("sentinel_training", "regulation",      "TEXT DEFAULT 'GDPR'"),
        # ── Ask ARIA: user feedback on Q&A responses ──────────────────────────
        ("aria_ask_log",      "feedback",       "INTEGER DEFAULT NULL"),
        # ── IMS: Integrated audit support columns on grid_audits ──────────────
        ("grid_audits", "is_integrated", "INTEGER DEFAULT 0"),
        ("grid_audits", "framework_ids",  "TEXT DEFAULT NULL"),
        # ── IMS: Auto-mapper metadata on aria_control_mappings ──────────────
        ("aria_control_mappings", "auto_generated", "INTEGER DEFAULT 0"),
        ("aria_control_mappings", "match_method",   "TEXT DEFAULT 'manual'"),
        # ── ERM: Enhanced risk scoring & workflow columns ──────────────────────
        ("erm_enterprise_risks", "qualitative_score",    "TEXT DEFAULT NULL"),
        ("erm_enterprise_risks", "inherent_score",       "INTEGER DEFAULT NULL"),
        ("erm_enterprise_risks", "residual_score",       "INTEGER DEFAULT NULL"),
        ("erm_enterprise_risks", "risk_statement",       "TEXT DEFAULT NULL"),
        ("erm_enterprise_risks", "workflow_step",        "TEXT DEFAULT 'draft'"),
        ("erm_enterprise_risks", "response_deadline",    "TEXT DEFAULT NULL"),
        ("erm_enterprise_risks", "effectiveness_rating",  "INTEGER DEFAULT NULL"),
        # ── Governance Graph T1.4: formula-driven residual risk ────────────────
        ("erm_enterprise_risks", "control_effectiveness", "INTEGER DEFAULT NULL"),
        # ── ERM v2 (PLAN-23): CF + ICE + IRR/RRR/EMV columns ─────────────────
        ("erm_enterprise_risks", "risk_ref",        "TEXT DEFAULT NULL"),
        ("erm_enterprise_risks", "irr_score",       "INTEGER DEFAULT NULL"),
        ("erm_enterprise_risks", "loa_pct",         "INTEGER DEFAULT NULL"),
        ("erm_enterprise_risks", "rrr",             "REAL DEFAULT NULL"),
        ("erm_enterprise_risks", "emv_inherent",    "REAL DEFAULT NULL"),
        ("erm_enterprise_risks", "emv_residual",    "REAL DEFAULT NULL"),
        ("erm_enterprise_risks", "impacted_pillar", "TEXT DEFAULT NULL"),
        ("risk_controls",        "cf_id",           "INTEGER DEFAULT NULL"),
        ("risk_controls",        "ice_score",       "INTEGER DEFAULT NULL"),
        ("canonical_controls",   "p2st2_category",  "TEXT DEFAULT NULL"),
        # ── ERM v2 (PLAN-27): objective linkage + assessment context ─────────
        ("erm_enterprise_risks", "objective_id",    "INTEGER DEFAULT NULL"),
        ("erm_enterprise_risks", "risk_context",    "TEXT DEFAULT NULL"),
        # PLAN-36 F18: the tier-4 fallback in recompute_residual_for_risk
        # (no linked controls scored, no manual residual override) used to
        # mean "0% reduction" (residual = inherent), which does not match
        # how risk is actually calculated in practice (the organization's
        # live risk register applies a flat reduction regardless of
        # per-control effectiveness, confirmed directly against real data --
        # see progress.md's P07 session entry). Editable the same way the
        # matrix/bands/dimensions already are, not hardcoded.
        ("erm_risk_frameworks", "default_residual_factor", "REAL DEFAULT 0.2"),
        # ── ORM: Event workflow + SLA + Basel III ──────────────────────────────
        ("orm_events", "workflow_step",       "TEXT DEFAULT 'identified'"),
        ("orm_events", "response_due_at",     "TEXT DEFAULT NULL"),
        ("orm_events", "resolution_due_at",   "TEXT DEFAULT NULL"),
        ("orm_events", "basel_category",      "TEXT DEFAULT NULL"),
        # ── ORM: KRI trend tracking ────────────────────────────────────────────
        ("orm_kris",   "trend",               "TEXT DEFAULT 'stable'"),
        # ── ORM: KRI auto-update from event type ──────────────────────────────
        ("orm_kris",   "auto_update_event_type", "TEXT DEFAULT NULL"),
        ("orm_kris",   "auto_update_notes",      "TEXT DEFAULT NULL"),
        # ── Canonical vendor linkage across modules ────────────────────────────
        ("sentinel_vendors", "canonical_id", "INTEGER REFERENCES canonical_vendors(id)"),
        ("grid_vendors",     "canonical_id", "INTEGER REFERENCES canonical_vendors(id)"),
        ("bcm_vendors",      "canonical_id", "INTEGER REFERENCES canonical_vendors(id)"),
        # ── Sentinel vendor extra fields in _VENDOR_FIELDS ────────────────────
        ("sentinel_vendors", "website",    "TEXT"),
        ("sentinel_vendors", "regulation", "TEXT DEFAULT 'GDPR'"),
        # ── Webhook org isolation ──────────────────────────────────────────────
        ("webhooks", "org_id", "INTEGER REFERENCES organizations(id)"),
        # ── ERM appetite breach deduplication ──────────────────────────────────
        ("erm_risk_appetite", "last_breach_notified_at", "TEXT"),
        # ── Workflow actions: columns added after initial PG table creation ───
        ("workflow_actions", "due_at", "TEXT"),
        ("workflow_actions", "acted_at", "TEXT"),
        # ── Governance Graph (Tier 1 T1.1): business_unit_id on scoped entities ─
        # Nullable FK so existing rows stay valid; migration runs on both SQLite
        # (init_db) and PG (via _run_pg_alters).
        ("erm_enterprise_risks",   "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        ("orm_events",             "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        ("orm_rcsa_assessments",   "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        ("aria_documents",         "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        ("aria_controls",          "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        ("grid_audits",            "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        ("sentinel_ropa",          "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        ("sentinel_breaches",      "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        ("sentinel_dpias",         "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        ("bcm_plans",              "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        ("bcm_bia_records",        "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        ("bcm_incidents",          "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        ("evidence_items",         "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        ("evidence_items",         "verification_method", "TEXT"),
        ("evidence_items",         "verified_by", "INTEGER REFERENCES users(id)"),
        ("evidence_items",         "verified_at", "TEXT"),
        ("evidence_items",         "confidence_score", "INTEGER"),
        # Proof semantics (plans/2026-10-governance-rework/02): a reviewer's verdict on one link, and where a link was
        # proposed from when a new version replaced the one it was first made for. NULL review_status is waiting.
        ("evidence_links",         "review_status", "TEXT"),
        ("evidence_links",         "reviewed_by", "INTEGER REFERENCES users(id)"),
        ("evidence_links",         "reviewed_at", "TEXT"),
        ("evidence_links",         "review_note", "TEXT"),
        ("evidence_links",         "carried_from_link_id", "INTEGER"),
        # What the library shows beside a file: who answers for it, when it is next looked at (not the same as
        # expiry), and the period it describes.
        ("evidence_items",         "owner_user_id", "INTEGER REFERENCES users(id)"),
        ("evidence_items",         "review_due_date", "TEXT"),
        ("evidence_items",         "period_start", "TEXT"),
        ("evidence_items",         "period_end", "TEXT"),
        ("evidence_items",         "company_id", "INTEGER REFERENCES evidence_companies(id)"),
        ("evidence_items",         "company_state", "TEXT DEFAULT 'unconfirmed'"),
        ("evidence_items",         "company_proposed_by", "INTEGER"),
        ("evidence_items",         "company_reviewed_by", "INTEGER"),
        ("evidence_items",         "company_reviewed_at", "TEXT"),
        ("evidence_items",         "company_reason", "TEXT"),
        # Pinned-source parser identity is recorded per immutable capture.
        # Existing captures remain readable, with NULL meaning the legacy parser.
        ("sentinel_law_captures", "parser_version", "TEXT"),
        ("regulatory_updates", "source_capture_id", "INTEGER"),
        ("regulatory_updates", "source_text_sha256", "TEXT"),
        ("task_board",             "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        ("people_directory",       "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        # ── Governance Graph T1.2: canonical control linkage + user BU ────────
        ("aria_controls",     "canonical_control_id", "INTEGER"),
        ("grid_controls",     "canonical_control_id", "INTEGER"),
        # ── Reusing an earlier audit (plan 25, CISO 02): a mapping counts as equivalent only once reviewed ──
        ("grid_control_mappings", "review_kind", "TEXT"),
        ("grid_control_mappings", "reviewed_by", "INTEGER REFERENCES users(id)"),
        ("grid_control_mappings", "reviewed_at", "TEXT"),
        ("orm_rcsa_controls", "canonical_control_id", "INTEGER"),
        ("users",             "business_unit_id",     "INTEGER"),
        # ── Governance Graph T1.3: effectiveness scoring timestamp ────────────
        ("canonical_controls", "last_scored_at",      "TEXT"),
        # ── PLAN-33 Phase 2: safe-delete (soft delete, reversible) ────────────
        ("users",              "deleted_at",           "TEXT"),
        # ── Sentinel sub-page field gaps found in QA Pass 3 ────────────────────
        ("sentinel_vendors",         "review_date",        "TEXT"),
        ("sentinel_consent",         "collection_method",  "TEXT"),
        ("sentinel_transfers",       "legal_basis",         "TEXT"),
        ("sentinel_transfers",       "risk_level",          "TEXT"),
        ("sentinel_privacy_notices", "notice_type",         "TEXT"),
        ("sentinel_privacy_notices", "published_url",       "TEXT"),
        # ── BCM sub-page field gaps found in QA Pass 4 ──────────────────────────
        ("bcm_bia_records",       "status",            "TEXT"),
        ("bcm_exercises",         "description",       "TEXT"),
        ("bcm_compliance_evidence", "deleted_at",      "TEXT"),
        # PLAN-36 P08: calendar projections carry explicit tenant and BU scope.
        ("calendar_events", "org_id", "INTEGER REFERENCES organizations(id)"),
        ("calendar_events", "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        ("task_board", "reminder_key", "TEXT"),
        # PLAN-36 P08: exercise lifecycle and scoped after-action records.
        ("bcm_exercises", "org_id", "INTEGER REFERENCES organizations(id)"),
        ("bcm_exercises", "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        ("bcm_exercises", "created_by_id", "INTEGER REFERENCES users(id)"),
        ("bcm_exercises", "owner_id", "INTEGER REFERENCES users(id)"),
        ("bcm_exercises", "reviewer_id", "INTEGER REFERENCES users(id)"),
        ("bcm_exercises", "scenario_id", "INTEGER"),
        ("bcm_exercises", "started_at", "TEXT"),
        ("bcm_exercises", "completed_at", "TEXT"),
        ("bcm_exercises", "closed_at", "TEXT"),
        ("bcm_exercises", "cancelled_at", "TEXT"),
        ("bcm_exercises", "aar_results", "TEXT"),
        ("bcm_exercises", "aar_gaps", "TEXT"),
        ("bcm_exercises", "aar_lessons", "TEXT"),
        ("bcm_exercises", "objectives_met", "INTEGER"),
        ("bcm_exercises", "objectives_total", "INTEGER"),
        ("bcm_exercises", "effectiveness_score", "INTEGER"),
        ("bcm_exercises", "aar_signed_off_by", "INTEGER REFERENCES users(id)"),
        ("bcm_exercises", "aar_signed_off_at", "TEXT"),
        ("bcm_exercises", "report_json", "TEXT"),
        ("bcm_exercises", "report_hash", "TEXT"),
        ("bcm_dependency_nodes",  "owner",             "TEXT"),
        ("bcm_dependency_nodes",  "recovery_priority", "INTEGER"),
        # ── PLAN-36 T03 (findings.md F13): erm_risk_library tenant scope ──────
        # org_id IS NULL means the platform-seeded global catalogue (mutable
        # only by a platform super admin); a non-null org_id means a row an
        # organization's own erm.library.manage holder created, manageable
        # only within that organization. Existing rows backfill to NULL
        # (global) automatically -- ADD COLUMN with no default leaves
        # pre-existing rows NULL on both SQLite and PostgreSQL.
        ("erm_risk_library", "org_id",     "INTEGER REFERENCES organizations(id)"),
        ("erm_risk_library", "created_by", "INTEGER REFERENCES users(id)"),
        ("erm_risk_library", "updated_at", "TEXT"),
        # ── PLAN-36 T08: evidence_items had NO tenant scoping column at all --
        # every list/get/download/update/delete/restore route queried it by
        # plain id with no org filter, so any authenticated user in any
        # organization could read or destroy any other organization's
        # evidence. NULL here (a pre-migration row whose uploader also has no
        # org, or one _backfill_evidence_org_id can't otherwise resolve) is
        # treated as super-admin-only by modules/evidence/routes.py's
        # _scoped_evidence_item, the safe direction to fail closed in --
        # unlike erm_risk_library's NULL, this is never a "global catalogue"
        # visible to every org, since evidence has no such shared concept.
        ("evidence_items", "org_id", "INTEGER REFERENCES organizations(id)"),
        # ── PLAN-36 T08 follow-up (F16): bcm_incidents had no business_unit_id
        # at all -- list/get/update/delete/the CSV export all queried by
        # plain id with no BU filter, reachable by module.bcm.access, which
        # EMPLOYEE holds. Matches the bu_scope_ids() convention every sibling
        # BCM table (bcm_plans, bcm_bia_records) already uses. No backfill:
        # unlike evidence_items' uploaded_by or webhooks' created_by, this
        # table has no user-id column to backfill a BU from (commander/
        # assigned_to are free-text names, not user FKs) -- a fuzzy
        # name-match backfill risks assigning the wrong BU, which is worse
        # than leaving it for a human to assign. Existing rows stay NULL.
        ("bcm_incidents", "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        # ── PLAN-36 T08 follow-up (F16): sentinel_dsr (GDPR data-subject
        # requests -- real names/emails/request details) had no scoping
        # column at all, reachable by sentinel.dsr.manage (DPO,
        # PRIVACY_ANALYST). No backfill available (no user-id column on this
        # table either). Existing rows stay NULL.
        ("sentinel_dsr", "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        # Consent records hold the subject's name and e-mail address, as DSRs do, and were readable by every
        # sentinel.consent.manage holder in every unit. Filed under the creator's unit from now on; rows from before
        # stay NULL (organization wide), as the DSR ones did.
        ("sentinel_consent", "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        # PLAN-36 P07: freeze scope on immutable board-pack snapshots.
        ("erm_board_packs", "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        # Scenario Studio: what kind of event the scenario models and when its assumptions are next reviewed.
        ("erm_scenarios", "scenario_type", "TEXT"),
        ("erm_scenarios", "review_date", "TEXT"),
        # Ownership of the legacy platform risk register and of SLA clocks and workflow instances, which the
        # dashboards and reports could not scope by unit before. NULL is organization wide, as everywhere
        # else; _backfill_owner_units places the rows that already exist, once.
        ("risk_register",      "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        ("sla_instances",      "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        ("workflow_instances", "business_unit_id", "INTEGER REFERENCES business_units(id)"),
        # Relationship service (AI governance G1a). A link made before provenance was recorded has a NULL
        # provenance and counts as confirmed, which is how it was always shown; a candidate link (proposed by
        # a rule or an import) stays out of every list until a permitted person confirms it.
        ("cross_module_links", "provenance", "TEXT"),
        ("cross_module_links", "status", "TEXT DEFAULT 'confirmed'"),
        ("cross_module_links", "confirmed_by", "INTEGER REFERENCES users(id)"),
        ("cross_module_links", "confirmed_at", "TEXT"),
        ("cross_module_links", "note", "TEXT"),
        # AI governance G2: retire an application instead of deleting it, an application reference on AIMS
        # assessments, and the event a notification came from (so a retried delivery tells nobody twice)
        ("applications", "retired_reason", "TEXT"),
        ("applications", "retired_at", "TEXT"),
        ("applications", "retired_by", "INTEGER REFERENCES users(id)"),
        ("aims_assessments", "application_id", "INTEGER REFERENCES applications(id)"),
        ("notifications", "source_event_id", "INTEGER"),
        ("ai_use_profiles", "material_changed_at", "TEXT"),
        ("ai_use_profiles", "sponsor_user_id", "INTEGER REFERENCES users(id) ON DELETE SET NULL"),
        ("ai_use_profiles", "external_ref", "TEXT"),
        ("ai_use_profiles", "import_review_state", "TEXT"),
        ("ai_use_profiles", "import_claimed_status", "TEXT"),
        ("ai_use_profiles", "import_batch_id", "INTEGER"),
        ("ai_use_profiles", "source_claims_json", "TEXT"),
        ("aims_risks", "import_batch_id", "INTEGER"),
        ("aims_risks", "source_claims_json", "TEXT"),
        # AI governance G3b: the AI impact assessment carries a version, so two people editing it cannot overwrite each other
        ("sentinel_aiia", "version", "INTEGER NOT NULL DEFAULT 1"),
        ("sentinel_aiia", "ever_approved", "INTEGER NOT NULL DEFAULT 0"),
        ("bcm_plan_activations", "control_review_json", "TEXT"),
        # "Uses AI or embedded AI?" on a vendor and on a business process: yes, no or unknown, with who said so and why
        ("canonical_vendors", "uses_ai", "TEXT"),
        ("canonical_vendors", "uses_ai_note", "TEXT"),
        ("canonical_vendors", "uses_ai_source", "TEXT"),
        ("canonical_vendors", "uses_ai_set_by", "INTEGER REFERENCES users(id)"),
        ("canonical_vendors", "uses_ai_set_at", "TEXT"),
        ("business_processes", "uses_ai", "TEXT"),
        ("business_processes", "uses_ai_note", "TEXT"),
        ("business_processes", "uses_ai_source", "TEXT"),
        ("business_processes", "uses_ai_set_by", "INTEGER REFERENCES users(id)"),
        ("business_processes", "uses_ai_set_at", "TEXT"),
        # AI governance rework 1B: a request that came from an external form export keeps where it came from, who asked
        # (an outside requester's own facts, never an account), which revision of that response it is, and the
        # fingerprint that makes importing the same response twice a no-op
        ("ai_use_intake_requests", "source_kind", "TEXT DEFAULT 'manual'"),
        ("ai_use_intake_requests", "import_batch_id", "INTEGER"),
        ("ai_use_intake_requests", "source_key", "TEXT"),
        ("ai_use_intake_requests", "source_fingerprint", "TEXT"),
        ("ai_use_intake_requests", "requester", "TEXT"),
        ("ai_use_intake_requests", "revision", "INTEGER NOT NULL DEFAULT 1"),
        ("ai_use_intake_requests", "supersedes_id", "INTEGER"),
        ("ai_use_intake_requests", "closed_at", "TEXT"),
        ("ai_use_intake_requests", "closed_by", "INTEGER REFERENCES users(id)"),
        ("ai_use_intake_requests", "closure_note", "TEXT"),
        ("ai_use_intake_requests", "closure_channel", "TEXT"),
        ("ai_use_intake_requests", "closure_reference", "TEXT"),
        # Platform truth 4B: a saved report run holds a frozen envelope (result_json) with the hash of its exact text, and a
        # run again links to the run before it. A row with no hash is a legacy run that was never frozen.
        ("report_runs", "snapshot_hash", "TEXT"),
        ("report_runs", "previous_run_id", "INTEGER"),
        ("report_runs", "progress_stage", "TEXT"),
        # Platform truth 4E: a critical prediction goes to the ERM inbox (erm_emerging_risks) for a person to review
        ("ai_risk_predictions", "emerging_id", "INTEGER"),
        # Email rework E1: a reminder says what the provider answered instead of being marked sent because it was
        # only logged. attempts counts the tries that failed.
        ("email_reminders", "delivery_status", "TEXT"),
        ("email_reminders", "delivery_error", "TEXT"),
        ("email_reminders", "attempts", "INTEGER DEFAULT 0"),
        # Follow-up to plan 06: an incident names its commander as a person, so that person can be told by email. The
        # free text commander column stays as a label.
        ("bcm_incidents", "commander_user_id", "INTEGER REFERENCES users(id)"),
        # Follow-up to plan 06: a request waiting for review, and a decision request, may name one person. Nobody named
        # is the default and keeps the earlier behaviour (everyone in scope is told in the app).
        ("ai_use_intake_requests", "assigned_reviewer_id", "INTEGER REFERENCES users(id)"),
        ("ai_use_decisions", "assigned_decider_id", "INTEGER REFERENCES users(id)"),
        # BCM incident acknowledgement and escalation (plans/2026-10-governance-rework/13): when the commander must
        # acknowledge by, who did and when, and when the alternates were told. No due time means no clock, which is how an
        # incident declared before this change and a low severity incident are left.
        ("bcm_incidents", "ack_due_at", "TEXT"),
        ("bcm_incidents", "acknowledged_at", "TEXT"),
        ("bcm_incidents", "acknowledged_by", "INTEGER REFERENCES users(id)"),
        ("bcm_incidents", "escalated_at", "TEXT"),
        # Existing proof may reuse a Vault link. Legacy rows conservatively retain their link on removal.
        ("grid_assignment_proof", "created_link", "INTEGER NOT NULL DEFAULT 0"),
        ("grid_assignment_items", "active_control_id", "INTEGER"),
]


def _backfill_board_pack_business_units(conn) -> None:
    """Freeze scope for packs created before the P07 review column existed.

    The frozen snapshot is authoritative; using the scenario's current row
    would be wrong if an unrestricted user moved the scenario after the pack
    was generated.
    """
    rows = conn.execute(
        "SELECT id, source_snapshot_json FROM erm_board_packs "
        "WHERE scenario_id IS NOT NULL AND business_unit_id IS NULL"
    ).fetchall()
    for row in rows:
        try:
            snapshot = json.loads(row["source_snapshot_json"] or "{}")
            scenario = snapshot.get("scenario") if isinstance(snapshot, dict) else None
            business_unit_id = (
                scenario.get("business_unit_id")
                if isinstance(scenario, dict) else None
            )
        except (TypeError, ValueError):
            business_unit_id = None
        if business_unit_id is not None:
            conn.execute(
                "UPDATE erm_board_packs SET business_unit_id=%s WHERE id=%s",
                (business_unit_id, row["id"]),
            )


_OWNER_BACKFILL_KEY = "ownership.backfill.v1"
# table, then the columns naming the record a row is about and the user who created it (None: not recorded)
_OWNED_TABLES = (
    ("risk_register",      "source_module", "source_entity_type", "source_entity_id", "created_by"),
    ("workflow_instances", "entity_module", "entity_type",        "entity_id",        "started_by"),
    ("sla_instances",      "entity_module", "entity_type",        "entity_id",        None),
)


def _backfill_owner_units(conn) -> None:
    """Place the platform risks, workflow instances and SLA clocks that were created before they carried
    a business unit, by the rule a new row follows (entity_scope.owner_unit): the unit of the record the
    row is about, else its creator's, else none (organization wide).

    Runs ONCE per schema, recorded by a row in that schema's `settings`: running it again would hand
    a row to a user who has since changed unit. A failure leaves no marker and is retried at the next
    start; it never blocks startup. Rows nobody can be found for stay NULL and are only counted here."""
    import logging
    from core.best_effort import attempt
    from modules.governance.entity_scope import owner_unit
    if conn.execute("SELECT 1 FROM settings WHERE key = %s", (_OWNER_BACKFILL_KEY,)).fetchone():
        return
    placed = unplaced = 0
    with attempt(conn, "backfill of business units on risks, SLA clocks and workflow instances"):
        for table, module, kind, ident, creator in _OWNED_TABLES:
            rows = conn.execute(
                f"SELECT id, {module}, {kind}, {ident}, {creator or 'NULL'} FROM {table} "
                "WHERE business_unit_id IS NULL"
            ).fetchall()
            for row in rows:
                unit = owner_unit(conn, row[1], row[2], row[3], user_id=row[4])
                if unit is None:
                    unplaced += 1
                    continue
                conn.execute(f"UPDATE {table} SET business_unit_id = %s WHERE id = %s", (unit, row[0]))
                placed += 1
        conn.execute("INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO NOTHING",
                     (_OWNER_BACKFILL_KEY, "done"))
        logging.getLogger("oneforall.migrations").info(
            "Placed %d platform risks, SLA clocks and workflow instances in a business unit; "
            "%d left organization wide.", placed, unplaced)


_EVIDENCE_OWNER_KEY = "evidence.owner.backfill.v1"


def _backfill_evidence_owner(conn) -> None:
    """A file that existed before the Vault named an owner is answered for by the person who uploaded it. Runs ONCE per
    schema (a marker row in `settings`), so it never hands a file back to an uploader after someone changed its owner. A
    file with no known uploader stays without an owner, and the assurance inspector says so."""
    import logging
    from core.best_effort import attempt
    if conn.execute("SELECT 1 FROM settings WHERE key = %s", (_EVIDENCE_OWNER_KEY,)).fetchone():
        return
    with attempt(conn, "backfill of owners on evidence items"):
        moved = conn.execute(
            "UPDATE evidence_items SET owner_user_id = uploaded_by "
            "WHERE owner_user_id IS NULL AND uploaded_by IS NOT NULL").rowcount
        conn.execute("INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO NOTHING",
                     (_EVIDENCE_OWNER_KEY, "done"))
        logging.getLogger("oneforall.migrations").info("Named the uploader as owner of %s evidence item(s).", moved)


_GRID_TEAM_KEY = "grid.audit_team.backfill.v1"


def _backfill_grid_audit_team(conn) -> None:
    """Put each existing audit's lead on its team. Runs ONCE per schema (a marker row in `settings`), so a lead taken
    off a team later is never put back at the next start."""
    import logging
    from core.best_effort import attempt
    if conn.execute("SELECT 1 FROM settings WHERE key = %s", (_GRID_TEAM_KEY,)).fetchone():
        return
    with attempt(conn, "backfill of audit leads onto GRID audit teams"):
        added = conn.execute(
            "INSERT INTO grid_audit_team (audit_id, user_id, team_role, added_by, added_at) "
            "SELECT a.id, a.lead_id, 'lead', NULL, CAST(CURRENT_TIMESTAMP AS TEXT) FROM grid_audits a "
            "JOIN users u ON u.id = a.lead_id WHERE a.lead_id IS NOT NULL "
            "ON CONFLICT (audit_id, user_id) DO NOTHING").rowcount
        conn.execute("INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO NOTHING",
                     (_GRID_TEAM_KEY, "done"))
        logging.getLogger("oneforall.migrations").info("Put %s audit lead(s) on their audit team.", added)


_GRID_NC_REF_KEY = "grid.nc_ref.backfill.v1"


def _backfill_grid_nc_refs(conn) -> None:
    """Number each audit's existing findings F-001, F-002... in the order they were raised, and set the audit's
    counter past them. Runs ONCE per schema (a marker row in `settings`); later findings take their number when raised."""
    import logging
    if conn.execute("SELECT 1 FROM settings WHERE key = %s", (_GRID_NC_REF_KEY,)).fetchone():
        return
    # Reference numbers are part of the audit record. A failed backfill must stop
    # the migration, not leave some findings unnumbered behind a green startup.
    rows = conn.execute(
        "SELECT nc.id, nc.audit_id, nc.ref_no, COALESCE(a.nc_seq, 0) AS seq FROM grid_non_conformances nc "
        "JOIN grid_audits a ON a.id = nc.audit_id ORDER BY nc.audit_id, nc.created_at, nc.id").fetchall()
    top: dict = {}
    for r in rows:
        top[r["audit_id"]] = max(top.get(r["audit_id"], r["seq"]), r["seq"], r["ref_no"] or 0)
    numbered = 0
    for r in rows:
        if r["ref_no"] is None:
            top[r["audit_id"]] += 1
            conn.execute("UPDATE grid_non_conformances SET ref_no = %s WHERE id = %s", (top[r["audit_id"]], r["id"]))
            numbered += 1
    for audit_id, seq in top.items():
        conn.execute("UPDATE grid_audits SET nc_seq = %s WHERE id = %s", (seq, audit_id))
    conn.execute("INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO NOTHING",
                 (_GRID_NC_REF_KEY, "done"))
    logging.getLogger("oneforall.migrations").info("Numbered %s existing GRID finding(s).", numbered)


class RequiredTenantMigrationError(RuntimeError):
    """A tenant cannot safely serve requests until this migration succeeds."""


def _ensure_grid_assignment_active_control(conn):
    """Backfill open reservations and make concurrent assignment of one control impossible.

    An existing duplicate needs a human decision about which round to keep; never
    silently pick one or continue without the correctness index.
    """
    open_states = "'draft','in_progress','submitted','changes_requested'"
    duplicate = conn.execute(
        "SELECT i.control_id FROM grid_assignment_items i "
        "JOIN grid_assignments a ON a.id=i.assignment_id "
        f"WHERE a.state IN ({open_states}) GROUP BY i.control_id HAVING COUNT(*)>1 LIMIT 1"
    ).fetchone()
    if duplicate:
        raise RuntimeError(f"Open GRID assignments overlap on control {duplicate[0]}; review before migration")
    conn.execute(
        "UPDATE grid_assignment_items SET active_control_id=control_id WHERE "
        f"assignment_id IN (SELECT id FROM grid_assignments WHERE state IN ({open_states})) "
        "AND (active_control_id IS NULL OR active_control_id<>control_id)"
    )
    conn.execute(
        "UPDATE grid_assignment_items SET active_control_id=NULL WHERE active_control_id IS NOT NULL "
        f"AND assignment_id IN (SELECT id FROM grid_assignments WHERE state NOT IN ({open_states}))"
    )
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_grid_assignment_active_control "
                 "ON grid_assignment_items(active_control_id)")


def _backfill_grid_first_signed_at(conn):
    """Keep existing audit attestations visible after later unlock or revocation."""
    conn.execute(
        "UPDATE grid_audits SET first_signed_at=COALESCE("
        "(SELECT CAST(MIN(signed_at) AS TEXT) FROM grid_audit_signoffs WHERE audit_id=grid_audits.id), "
        "locked_at, (SELECT CAST(MIN(created_at) AS TEXT) FROM audit_log "
        "WHERE module='grid' AND entity_id=grid_audits.id AND "
        "((entity_type='grid_audits' AND action='lock_audit') OR "
        "(entity_type='grid_audit_signoffs' AND action IN "
        "('revoke_signoff_lead','revoke_signoff_reviewer'))))) "
        "WHERE first_signed_at IS NULL AND ("
        "locked_at IS NOT NULL OR EXISTS (SELECT 1 FROM grid_audit_signoffs "
        "WHERE audit_id=grid_audits.id) OR EXISTS (SELECT 1 FROM audit_log "
        "WHERE module='grid' AND entity_id=grid_audits.id AND "
        "((entity_type='grid_audits' AND action='lock_audit') OR "
        "(entity_type='grid_audit_signoffs' AND action IN "
        "('revoke_signoff_lead','revoke_signoff_reviewer')))))"
    )


def _run_sqlite_alters(conn):
    """SQLite-only: ALTER TABLE ADD COLUMN for schema evolution and UNIQUE index creation."""
    for table, column, definition in _COLUMN_MIGRATIONS:
        try:
            conn.execute(f"SELECT {column} FROM {table} LIMIT 1")
        except OperationalError:
            # Column doesn't exist — add it
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    _backfill_grid_first_signed_at(conn)
    try:
        _ensure_grid_assignment_active_control(conn)
        from modules.governance.dpia_controls import quarantine_legacy_guesses
        quarantine_legacy_guesses(conn)
        conn.execute("SELECT control_review_json FROM bcm_plan_activations LIMIT 0")
        conn.execute("SELECT source_bytes,source_evidence_id FROM aria_document_register_batches LIMIT 0")
    except Exception as exc:
        raise RequiredTenantMigrationError("GRID reservation or DPIA link quarantine failed") from exc
    conn.execute("UPDATE sentinel_aiia SET ever_approved=1 WHERE status='approved' AND ever_approved=0")
    # Historical human-started instances inherit their starter's tenant.
    # Rows without a trustworthy owner remain NULL and fail closed in HTTP routes.
    conn.execute(
        "UPDATE workflow_instances SET org_id=(SELECT org_id FROM users WHERE id=started_by) "
        "WHERE org_id IS NULL AND started_by IS NOT NULL"
    )
    # Baseline-only packs remain organization-wide (NULL).
    _backfill_board_pack_business_units(conn)
    _backfill_owner_units(conn)
    _backfill_evidence_owner(conn)
    _backfill_grid_audit_team(conn)
    _backfill_grid_nc_refs(conn)
    conn.commit()

    # ── Create indexes that depend on migrated columns ──
    _POST_MIGRATION_INDEXES = [
        "CREATE INDEX IF NOT EXISTS idx_evidence_items_hash ON evidence_items(file_hash)",
        "CREATE INDEX IF NOT EXISTS idx_evidence_items_parent ON evidence_items(parent_id)",
        # PLAN-35: performance indexes on the new aria_documents projection
        # columns (not correctness constraints — safe to be SQLite-only,
        # matching every other index in this list).
        "CREATE INDEX IF NOT EXISTS idx_aria_documents_org    ON aria_documents(org_id)",
        "CREATE INDEX IF NOT EXISTS idx_aria_documents_owner  ON aria_documents(owner_user_id)",
        "CREATE INDEX IF NOT EXISTS idx_erm_board_packs_bu ON erm_board_packs(business_unit_id)",
        # PLAN-35: these two ARE correctness constraints (dedup rule for
        # version-keyed evidence, section 10.3), not just performance — they
        # are duplicated verbatim in _run_pg_alters() below because
        # _POST_MIGRATION_INDEXES itself is SQLite-only and has no PG
        # equivalent runner. Keep both copies in sync if either changes.
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_evidence_items_policy_version ON evidence_items(aria_policy_version_id) WHERE aria_policy_version_id IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_grid_evidence_control_version ON grid_evidence_files(control_id, aria_policy_version_id) WHERE aria_policy_version_id IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_grid_nc_ref ON grid_non_conformances(audit_id, ref_no) WHERE ref_no IS NOT NULL",
        # PLAN-35 T09: also a correctness constraint (emit()'s dedup_key
        # checkpoint), duplicated in _run_pg_alters() below for the same
        # reason as the two indexes directly above.
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_events_dedup_key ON events(dedup_key) WHERE dedup_key IS NOT NULL",
        # AI governance G2: one notification per person per event (duplicated in _run_pg_alters below)
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_notifications_event_user ON notifications(source_event_id, user_id) WHERE source_event_id IS NOT NULL",
        # AI governance G3b: which assessments are about a system (duplicated in _run_pg_alters below)
        "CREATE INDEX IF NOT EXISTS idx_aiia_application ON sentinel_aiia(application_id)",
        # AI governance rework 1B: one request per response and revision, even when two imports race (duplicated in
        # _run_pg_alters below)
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_intake_source ON ai_use_intake_requests(source_key, source_fingerprint) WHERE source_key IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_profile_external_ref ON ai_use_profiles(lower(external_ref)) WHERE external_ref IS NOT NULL",
        # PLAN-35 T11 review fix: also correctness constraints (a dedup_key
        # replay's idempotency for these two specific, previously
        # non-idempotent event side effects), duplicated in _run_pg_alters()
        # below for the same reason as the indexes above. task_board has no
        # legitimate reason for two rows from the same event occurrence, so
        # source_event_id alone is the key; workflow_instances legitimately
        # gets one row per matching definition for the same event, so the
        # pair is the key -- entity_id alone would be wrong either way (a
        # document published again after a later revision must still get
        # its own new task/instance, not be deduplicated against its first
        # publication).
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_task_board_source_event ON task_board(source_event_id) WHERE source_event_id IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_task_board_reminder_key ON task_board(reminder_key) WHERE reminder_key IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_workflow_instances_defn_event ON workflow_instances(definition_id, source_event_id) WHERE source_event_id IS NOT NULL",
        # S-9: Performance indexes for high-frequency status/regulation filters
        "CREATE INDEX IF NOT EXISTS idx_bcm_incidents_status    ON bcm_incidents(status)",
        "CREATE INDEX IF NOT EXISTS idx_bcm_risks_status        ON bcm_risks(status)",
        "CREATE INDEX IF NOT EXISTS idx_sent_breaches_status    ON sentinel_breaches(status)",
        "CREATE INDEX IF NOT EXISTS idx_sent_breaches_reg       ON sentinel_breaches(regulation)",
        "CREATE INDEX IF NOT EXISTS idx_sent_dsr_status         ON sentinel_dsr(status)",
        "CREATE INDEX IF NOT EXISTS idx_sent_dsr_deadline       ON sentinel_dsr(deadline_date)",
        "CREATE INDEX IF NOT EXISTS idx_sent_ropa_regulation    ON sentinel_ropa(regulation)",
        "CREATE INDEX IF NOT EXISTS idx_sent_ropa_status        ON sentinel_ropa(status)",
        "CREATE INDEX IF NOT EXISTS idx_sent_ropa_risk          ON sentinel_ropa(risk_level)",
        "CREATE INDEX IF NOT EXISTS idx_sent_dpias_regulation   ON sentinel_dpias(regulation)",
        "CREATE INDEX IF NOT EXISTS idx_sent_dpias_status       ON sentinel_dpias(status)",
        "CREATE INDEX IF NOT EXISTS idx_sent_retention_review   ON sentinel_retention(review_date)",
        # Canonical-vendor cross-module joins (P2 perf fix — used by get_vendor_directory)
        "CREATE INDEX IF NOT EXISTS idx_sent_vendors_canonical  ON sentinel_vendors(canonical_id)",
        "CREATE INDEX IF NOT EXISTS idx_grid_vendors_canonical  ON grid_vendors(canonical_id)",
        "CREATE INDEX IF NOT EXISTS idx_bcm_vendors_canonical   ON bcm_vendors(canonical_id)",
        # Hot WHERE / ORDER BY paths surfaced by audit
        "CREATE INDEX IF NOT EXISTS idx_audit_log_action        ON audit_log(action)",
        "CREATE INDEX IF NOT EXISTS idx_audit_log_created       ON audit_log(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_task_board_assignee     ON task_board(assigned_to)",
        "CREATE INDEX IF NOT EXISTS idx_email_reminders_due     ON email_reminders(remind_at, is_sent)",
        # P1 concurrency fix — make canonical_vendors dedup and cross_module_links dedup atomic.
        # Wrapped in the loop's try/except so existing duplicate data does not break startup.
        # SQLite only: PostgreSQL gets both through _ensure_pg_canonical_vendor_name_index and
        # _ensure_pg_link_dedup_index (called from _run_pg_alters), which merge existing duplicates first.
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_canonical_vendors_name_uq "
        "ON canonical_vendors(lower(trim(name)))",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_xlinks_dedup_uq "
        "ON cross_module_links("
        "source_module, source_type, source_id, "
        "target_module, target_type, target_id, relationship)",
        # Phase C: UNIQUE indexes required by ON CONFLICT DO NOTHING on seed tables
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_bcm_comms_title ON bcm_comm_templates(title)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_bcm_scenario_title ON bcm_scenario_library(title)",
        # PLAN-36 T03: replaces the old single-column UNIQUE(title), which
        # would otherwise block two different organizations (or an org and
        # the global catalogue) from ever using the same template title.
        # Scoped instead: unique among globals, and unique per organization.
        # Duplicated verbatim in _run_pg_alters() below (correctness
        # constraint, same reason as the evidence/task_board ones above).
        "DROP INDEX IF EXISTS idx_erm_library_title",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_erm_library_title_global ON erm_risk_library(title) WHERE org_id IS NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_erm_library_title_org ON erm_risk_library(org_id, title) WHERE org_id IS NOT NULL",
        # Security hardening: indexes for high-traffic query patterns
        "CREATE INDEX IF NOT EXISTS idx_bcm_exercises_status ON bcm_exercises(status)",
        "CREATE INDEX IF NOT EXISTS idx_bcm_vendors_status ON bcm_vendors(status)",
        "CREATE INDEX IF NOT EXISTS idx_bcm_training_status ON bcm_training_modules(status)",
        "CREATE INDEX IF NOT EXISTS idx_bcm_chat_user ON bcm_chat_messages(user_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_bcm_attest_user ON bcm_training_attestations(user_id)",
        # PLAN-36 T04 (findings.md F05): idx_erm_risks_status/_module used to
        # target a nonexistent table erm_risks (renamed long ago to
        # erm_enterprise_risks -- see idx_erm_risks_status/_category/_board
        # near the top of _ERM_ORM_TABLES, already correct there). These two
        # never matched anything; they only ever produced a startup warning.
        "CREATE INDEX IF NOT EXISTS idx_orm_events_status ON orm_events(status)",
        "CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at)",
        "CREATE INDEX IF NOT EXISTS idx_task_board_status ON task_board(status)",
        "CREATE INDEX IF NOT EXISTS idx_task_board_created_by ON task_board(created_by)",
        "CREATE INDEX IF NOT EXISTS idx_workflow_inst_def ON workflow_instances(definition_id)",
        "CREATE INDEX IF NOT EXISTS idx_calendar_assigned ON calendar_events(assigned_to)",
        "CREATE INDEX IF NOT EXISTS idx_calendar_created_by ON calendar_events(created_by)",
        "CREATE INDEX IF NOT EXISTS idx_users_deleted_at ON users(deleted_at)",
    ]
    for idx_sql in _POST_MIGRATION_INDEXES:
        try:
            conn.execute(idx_sql)
        except (OperationalError, IntegrityError) as exc:
            # OperationalError: column not yet migrated; safe to skip.
            # IntegrityError: existing duplicate data prevents UNIQUE creation —
            # log a warning so admins can dedupe manually, then continue.
            import logging as _log
            _log.getLogger("oneforall.migrations").warning(
                "Skipped index (likely duplicate data or missing column): %s — %s",
                idx_sql.split("ON")[0].strip(), exc,
            )
    conn.commit()

    # ── Data migration: auto-link existing vendors to canonical_vendors ──────
    try:
        for tbl in ("sentinel_vendors", "grid_vendors", "bcm_vendors"):
            unlinked = conn.execute(
                f"SELECT id, name, contact_email FROM {tbl} WHERE canonical_id IS NULL"
            ).fetchall()
            for row in unlinked:
                norm = (row[1] or "").strip().lower()
                if not norm:
                    continue
                existing = conn.execute(
                    "SELECT id FROM canonical_vendors WHERE lower(trim(name))=%s", (norm,)
                ).fetchone()
                if existing:
                    cid = existing[0]
                else:
                    cid = insert_returning_id(conn,
                        "INSERT INTO canonical_vendors (name, contact_email) VALUES (%s,%s)",
                        (row[1].strip(), row[2]),
                    )
                conn.execute(
                    f"UPDATE {tbl} SET canonical_id=%s WHERE id=%s", (cid, row[0])
                )
        conn.commit()
    except Exception:
        pass

    # ── Backfill canonical_controls from ARIA + GRID controls (idempotent) ──
    try:
        for src_table, ref_col, title_col in (
            ("aria_controls", "ref", "name"),
            ("grid_controls", "control_id", "name"),
        ):
            rows = conn.execute(
                f"SELECT id, {ref_col} AS ref, {title_col} AS title FROM {src_table} "
                f"WHERE canonical_control_id IS NULL AND {title_col} IS NOT NULL"
            ).fetchall()
            for r in rows:
                existing = conn.execute(
                    "SELECT id FROM canonical_controls WHERE lower(trim(title))=lower(trim(%s)) LIMIT 1",
                    (r["title"],)).fetchone()
                cid = existing[0] if existing else insert_returning_id(
                    conn,
                    "INSERT INTO canonical_controls (ref, title) VALUES (%s, %s)",
                    (r["ref"], r["title"]))
                conn.execute(
                    f"UPDATE {src_table} SET canonical_control_id=%s WHERE id=%s",
                    (cid, r["id"]))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass


def _backfill_legacy_seeded_admin(conn) -> None:
    """Promote only the exact pre-fix seed username/email and role.

    Older releases granted the default admin account the SUPER_ADMIN role
    but left users.is_super_admin at zero. Merely correcting seed_users()
    only helps an empty database because that function deliberately skips when
    any user already exists. This idempotent data migration reaches deployed
    databases while avoiding the unsafe alternative of promoting every
    organization-scoped user who happens to hold the same capability role.
    """
    conn.execute(
        "UPDATE users SET is_super_admin=1, updated_at=CURRENT_TIMESTAMP "
        "WHERE username=%s AND email=%s AND COALESCE(is_super_admin, 0)=0 "
        "AND EXISTS ("
        "SELECT 1 FROM user_roles ur "
        "WHERE ur.user_id=users.id AND ur.role_key=%s"
        ")",
        ("admin", "admin@oneforall.local", "super_admin"),
    )


def _backfill_evidence_org_id(conn) -> None:
    """Give every pre-existing evidence_items row the org_id its own
    uploader belongs to.

    The column is brand new (see _COLUMN_MIGRATIONS) and ADD COLUMN leaves
    every existing row NULL. Unlike erm_risk_library, evidence has no
    "global catalogue" reading of NULL -- modules/evidence/routes.py's
    _scoped_evidence_item treats a NULL org_id as visible to a platform
    super admin only. Leaving deployed evidence at NULL post-upgrade would
    silently hide every organization's own existing evidence from itself,
    which is a worse outcome than a brief window where this backfill hasn't
    run yet. Idempotent: only touches rows still NULL, safe to call on
    every startup.
    """
    conn.execute(
        "UPDATE evidence_items SET org_id = ("
        "SELECT u.org_id FROM users u WHERE u.id = evidence_items.uploaded_by"
        ") WHERE org_id IS NULL AND uploaded_by IS NOT NULL"
    )


# The built-in framework catalogue: seeded into every database, and the only framework names that may be named in
# a group figure (plan 22, C7). A tenant's own frameworks are counted as "other", never named.
EXPECTED_FRAMEWORKS = [
    ("ISO 27001:2022", "Information Security Management System", "#1E3A5F", "aria,grid"),
    ("ISO 42001", "Artificial Intelligence Management System", "#6A0572", "aria,grid"),
    ("SOC 2 Type II", "Service Organization Control 2", "#0B5345", "aria,grid"),
    ("PCI DSS v4.0", "Payment Card Industry Data Security Standard", "#7D6608", "aria,grid"),
    ("GDPR", "General Data Protection Regulation (EU) 2016/679", "#154360", "sentinel,aria"),
    ("Zimbabwe CDPA", "Cyber and Data Protection Act [Chapter 12:07]", "#145A32", "sentinel"),
    ("HIPAA", "Health Insurance Portability and Accountability Act", "#6E2F03", "sentinel,aria"),
    ("ISO 9001:2015", "Quality Management System", "#1B4F72", "aria,grid"),
    ("ISO 22301:2019", "Business Continuity Management System", "#7B241C", "bcm,aria,grid"),
    ("ISO 27701:2019", "Privacy Information Management System", "#4A235A", "sentinel,aria"),
    ("ISO 20000-1:2018", "IT Service Management System", "#0E6251", "aria,grid"),
    ("ISO 27017:2015", "Cloud Security Controls", "#1A5276", "aria,grid"),
    ("ISO 31000:2018", "Risk Management Guidelines", "#784212", "aria,bcm,grid"),
    ("ISO 14001:2015", "Environmental Management System", "#1D8348", "aria,grid"),
    ("ISO 50001:2018", "Energy Management System", "#117A65", "aria,grid"),
    ("ISO 45001:2018", "Occupational Health and Safety Management System", "#D35400", "bcm,aria,grid"),
]


def _seed_baseline_data(conn):
    """Seed reference data — runs on both SQLite and PostgreSQL."""
    # ── Data migration: ensure all expected frameworks exist ──
    _EXPECTED_FRAMEWORKS = EXPECTED_FRAMEWORKS
    # Seed unified frameworks table
    try:
        existing = {}
        for row in conn.execute(
            "SELECT name, relevant_modules FROM frameworks"
        ).fetchall():
            existing[row[0]] = row[1] or ""
        for name, desc, color, modules in _EXPECTED_FRAMEWORKS:
            if name not in existing:
                conn.execute(
                    "INSERT INTO frameworks (name, description, color, relevant_modules, is_active) "
                    "VALUES (%s, %s, %s, %s, 1)",
                    (name, desc, color, modules),
                )
            elif existing[name] != modules:
                conn.execute(
                    "UPDATE frameworks SET relevant_modules=%s WHERE name=%s",
                    (modules, name),
                )
        conn.commit()
    except Exception:
        pass

    # ── Seed BCM communication templates (BCM-14) ────────────────────────────
    _BCM_COMM_TEMPLATES = [
        ("Ransomware — Internal Staff Alert", "all-staff", "ransomware,cyber",
         "URGENT: Ransomware Incident — Action Required",
         "Dear Team,\n\nWe are currently responding to a ransomware incident that has affected some of our systems. Our IT and BCM teams are actively working to contain the situation.\n\n**Immediate actions required from all staff:**\n1. Do NOT open any suspicious emails or attachments.\n2. Disconnect your device from the network if you notice unusual activity.\n3. Contact the IT helpdesk immediately at {{helpdesk_number}}.\n4. Do not attempt to recover files yourself.\n\nUpdates will be provided every {{update_interval}} hours.\n\n{{incident_commander_name}}\n{{incident_commander_role}}",
         "helpdesk_number,update_interval,incident_commander_name,incident_commander_role"),
        ("Data Centre Failure — Customer Notice", "external", "outage,infrastructure",
         "Service Disruption Notice — {{service_name}}",
         "Dear Customer,\n\nWe are writing to inform you of a service disruption affecting {{service_name}} since {{incident_time}}.\n\n**Current status:** {{current_status}}\n**Estimated resolution:** {{eta}}\n**Impact:** {{impact_description}}\n\nOur team is working urgently to restore full service. We will provide updates every {{update_interval}} hours or as the situation develops.\n\nWe sincerely apologise for any inconvenience caused.\n\n{{contact_name}}\n{{contact_title}}\n{{company_name}}",
         "service_name,incident_time,current_status,eta,impact_description,update_interval,contact_name,contact_title,company_name"),
        ("Regulatory Authority Notification", "authority", "breach,regulatory",
         "Notifiable Incident — {{ref_number}} — {{company_name}}",
         "Dear {{authority_name}},\n\nIn accordance with {{regulation}} Article {{article}}, we are notifying you of an incident that occurred on {{incident_date}}.\n\n**Incident Reference:** {{ref_number}}\n**Nature of incident:** {{incident_description}}\n**Data subjects affected:** Approximately {{affected_count}}\n**Categories of personal data:** {{data_categories}}\n**Likely consequences:** {{consequences}}\n**Measures taken:** {{measures_taken}}\n\nWe will provide a further update by {{next_update_date}}.\n\n{{dpo_name}}\nData Protection Officer\n{{company_name}}\n{{dpo_contact}}",
         "authority_name,regulation,article,incident_date,ref_number,incident_description,affected_count,data_categories,consequences,measures_taken,next_update_date,dpo_name,company_name,dpo_contact"),
        ("Key Person Unavailability — Internal", "internal", "people,personnel",
         "Business Continuity Update — Temporary Role Coverage",
         "Dear {{team_name}} Team,\n\nDue to the unexpected unavailability of {{person_name}} ({{role}}), temporary arrangements are in place effective immediately.\n\n**Acting coverage:** {{coverage_name}} will assume responsibilities for {{duration}}.\n\n**Key contacts during this period:**\n- {{coverage_name}}: {{coverage_contact}}\n- Escalation: {{escalation_contact}}\n\n**Business continuity measures in place:**\n{{continuity_measures}}\n\nPlease direct all queries to the acting contact above.\n\n{{sender_name}}\n{{sender_role}}",
         "team_name,person_name,role,coverage_name,duration,coverage_contact,escalation_contact,continuity_measures,sender_name,sender_role"),
        ("Media Holding Statement", "media", "all",
         "Statement on {{incident_type}} — {{company_name}}",
         "{{company_name}} is aware of {{incident_type_description}} and is taking immediate action.\n\nThe safety of our {{stakeholder_type}} and the security of our operations remain our highest priorities. We are working with {{relevant_authorities}} to fully assess the situation.\n\nWe will provide a further update at {{next_update_time}}.\n\nMedia enquiries: {{media_contact}}\n{{media_contact_number}}",
         "incident_type,company_name,incident_type_description,stakeholder_type,relevant_authorities,next_update_time,media_contact,media_contact_number"),
        ("Supply Chain Disruption — Partner Notice", "external", "supply_chain,vendor",
         "Supply Chain Disruption Notice — Impact on {{service_type}} Services",
         "Dear {{partner_name}},\n\nWe are writing to advise you of a supply chain disruption affecting {{service_type}} services.\n\n**Affected services:** {{affected_services}}\n**Expected duration:** {{estimated_duration}}\n**Impact on your operations:** {{impact_description}}\n\n**Alternative arrangements:**\n{{alternative_arrangements}}\n\nYour account manager {{account_manager}} will contact you directly to discuss any specific impacts.\n\n{{sender_name}}\n{{sender_role}}",
         "partner_name,service_type,affected_services,estimated_duration,impact_description,alternative_arrangements,account_manager,sender_name,sender_role"),
    ]
    try:
        existing_tmpl = conn.execute("SELECT COUNT(*) FROM bcm_comm_templates WHERE is_builtin=1 OR is_builtin IS NULL").fetchone()[0]
        if existing_tmpl == 0:
            for title, cat, inc_types, subject, body, variables in _BCM_COMM_TEMPLATES:
                conn.execute(
                    "INSERT INTO bcm_comm_templates "
                    "(title, category, incident_types, subject, body, variables, is_active, created_by) "
                    "VALUES (%s, %s, %s, %s, %s, %s, 1, 'system') ON CONFLICT DO NOTHING",
                    (title, cat, inc_types, subject, body, variables),
                )
            conn.commit()
    except Exception:
        pass

    # ── Seed BCM scenario library (BCM-16) ────────────────────────────────────
    import json as _json
    _BCM_SCENARIOS = [
        ("Ransomware Attack", "cyber",
         "Simulates a ransomware incident targeting critical business systems. Tests the organisation's ability to isolate, assess, and recover encrypted systems while maintaining business continuity.",
         "1. Assess and contain the incident\n2. Invoke BC plans for affected systems\n3. Test stakeholder communications\n4. Validate backup and recovery procedures",
         _json.dumps([
             {"time": "T+0", "inject": "IT reports multiple servers showing ransomware encryption messages. File access has stopped."},
             {"time": "T+30min", "inject": "Ransomware has spread to the secondary server. Backup connectivity is confirmed."},
             {"time": "T+2h", "inject": "Attacker demands contact. Legal and comms teams need to be briefed."},
             {"time": "T+4h", "inject": "Backups from 48 hours ago confirmed intact. Recovery timeline requested by management."},
             {"time": "T+8h", "inject": "Regulators enquire about personal data impact. DPO assessment required."},
         ]), 240, "hard"),
        ("Data Centre Power Failure", "physical",
         "A total power failure at the primary data centre forces failover to the DR site. Tests RTO/RPO objectives and IT recovery procedures.",
         "1. Invoke DR plan and failover procedures\n2. Validate RTO/RPO compliance\n3. Test stakeholder communications\n4. Test return-to-primary procedures",
         _json.dumps([
             {"time": "T+0", "inject": "Primary DC loses power. UPS provides 20 minutes of runtime."},
             {"time": "T+15min", "inject": "Generator fails to start. DR site activation must begin."},
             {"time": "T+1h", "inject": "Core systems restored on DR site. Some applications still offline."},
             {"time": "T+3h", "inject": "Customer complaints increasing. Comms team requests status update."},
             {"time": "T+6h", "inject": "Primary DC power restored. Begin return-to-primary planning."},
         ]), 180, "medium"),
        ("Pandemic / Mass Staff Absence", "people",
         "Simulates 40% staff absence due to a pandemic or contagious illness. Tests remote working capabilities, cross-training, and critical function coverage.",
         "1. Activate remote working provisions\n2. Identify critical function gaps\n3. Prioritise operations under reduced capacity\n4. Test communications to staff and customers",
         _json.dumps([
             {"time": "Day 1", "inject": "20% of staff absent. Remote working activated for all eligible staff."},
             {"time": "Day 3", "inject": "Absence rate rises to 40%. Three critical roles have no backup coverage."},
             {"time": "Day 5", "inject": "Key customer is unable to reach their account team. Escalation required."},
             {"time": "Day 7", "inject": "Government advises extended restrictions. 6-week duration now expected."},
             {"time": "Day 14", "inject": "Staff morale and fatigue becoming operational concern. Wellness protocols needed."},
         ]), 180, "medium"),
        ("Critical Vendor Failure", "supply_chain",
         "A tier-1 vendor becomes insolvent or suffers a major outage. Tests the organisation's vendor resilience and ability to activate contingency suppliers.",
         "1. Assess operational impact of vendor failure\n2. Invoke vendor contingency arrangements\n3. Test communication to affected stakeholders\n4. Validate SLA and contractual positions",
         _json.dumps([
             {"time": "T+0", "inject": "Critical vendor confirms insolvency. Services will cease in 48 hours."},
             {"time": "T+4h", "inject": "Contingency vendor contacted. Lead time is 5 days for onboarding."},
             {"time": "T+24h", "inject": "Affected business unit reports it cannot operate without the vendor service."},
             {"time": "T+36h", "inject": "Legal team advises on contractual claims. Insurance notification required."},
             {"time": "T+48h", "inject": "Vendor service terminated. Manual workaround procedures must be enacted."},
         ]), 150, "hard"),
        ("Building Denial / Evacuation", "physical",
         "The primary office building is made inaccessible due to fire, flooding, or civil disruption. Tests invocation of alternative site and remote working plans.",
         "1. Evacuate safely and account for all staff\n2. Activate alternative site arrangements\n3. Restore critical functions within RTO\n4. Communicate to customers and stakeholders",
         _json.dumps([
             {"time": "T+0", "inject": "Fire alarm activated. Building evacuation in progress. Cause unknown."},
             {"time": "T+1h", "inject": "Fire service confirms building inaccessible for minimum 24 hours."},
             {"time": "T+2h", "inject": "5% of staff without laptops. Hot-desking at DR site is limited."},
             {"time": "T+8h", "inject": "Building access extended to 5 days. Full remote working must be sustained."},
             {"time": "T+24h", "inject": "Media ask about the fire. Corporate comms holding statement required."},
         ]), 120, "easy"),
        ("Cyber Breach — Data Exfiltration", "cyber",
         "A sophisticated attacker exfiltrates sensitive personal data over several weeks before detection. Tests the organisation's breach response, regulatory notification, and forensic investigation.",
         "1. Contain the breach and preserve evidence\n2. Assess scope of data exfiltrated\n3. Invoke GDPR 72-hour notification process\n4. Manage media and regulatory communications",
         _json.dumps([
             {"time": "T+0", "inject": "SIEM alerts to unusual outbound data transfers over the past 3 weeks."},
             {"time": "T+2h", "inject": "Forensics confirms 50,000 customer records exfiltrated. GDPR clock starts."},
             {"time": "T+24h", "inject": "Regulator must be notified within 48 hours. DPO assessment needed."},
             {"time": "T+48h", "inject": "Media has received a tip-off. Holding statement required immediately."},
             {"time": "T+72h", "inject": "Regulator notification due. Subject notification assessment required."},
         ]), 210, "hard"),
        ("Loss of Key IT System", "cyber",
         "A critical business application fails and cannot be restored within its RTO. Tests manual workaround procedures and prioritisation of business functions.",
         "1. Invoke manual workaround procedures\n2. Prioritise critical functions under degraded IT\n3. Communicate impact to affected business units\n4. Manage vendor escalation and recovery",
         _json.dumps([
             {"time": "T+0", "inject": "Core ERP system crashes. Vendor support engaged. Initial assessment 4-hour fix."},
             {"time": "T+4h", "inject": "Vendor unable to resolve. Estimates 24-hour downtime. Manual procedures required."},
             {"time": "T+8h", "inject": "Finance team unable to process payroll due in 3 days. Escalation needed."},
             {"time": "T+24h", "inject": "Workaround failing for order processing. Customer deliveries at risk."},
             {"time": "T+48h", "inject": "System restored. Data integrity validation and catch-up plan needed."},
         ]), 150, "medium"),
        ("Extreme Weather Event", "physical",
         "Severe weather prevents staff from reaching the office and disrupts supply chains. Tests remote working resilience and stakeholder communications during extended disruption.",
         "1. Activate remote working for all staff\n2. Assess supply chain disruption\n3. Monitor staff welfare and welfare of vulnerable employees\n4. Plan for extended disruption",
         _json.dumps([
             {"time": "Day 1", "inject": "Severe weather warning issued. Staff advised not to travel to office."},
             {"time": "Day 2", "inject": "Flooding blocks access roads. 30% of staff cannot work remotely."},
             {"time": "Day 3", "inject": "Key supplier cannot deliver. Critical stock levels at risk."},
             {"time": "Day 5", "inject": "Weather forecast extends disruption for 5 more days."},
             {"time": "Day 7", "inject": "Staff welfare concern raised for those without heating or power."},
         ]), 120, "easy"),
    ]
    try:
        existing_scen = conn.execute("SELECT COUNT(*) FROM bcm_scenario_library WHERE is_builtin=1").fetchone()[0]
        if existing_scen == 0:
            for title, cat, desc, objectives, injects, duration, difficulty in _BCM_SCENARIOS:
                conn.execute(
                    "INSERT INTO bcm_scenario_library "
                    "(title, category, description, objectives, injects, estimated_duration_minutes, difficulty, is_builtin) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,1) ON CONFLICT DO NOTHING",
                    (title, cat, desc, objectives, injects, duration, difficulty),
                )
            conn.commit()
    except Exception:
        pass

    # ── Seed active jurisdictions from existing RoPA regulation values ─────────
    try:
        from modules.sentinel.jurisdictions import JURISDICTION_RULES
        existing_configs = {row[0] for row in conn.execute(
            "SELECT jurisdiction_key FROM sentinel_jurisdiction_config"
        ).fetchall()}

        if not existing_configs:
            # New install — GDPR is the default primary
            conn.execute(
                "INSERT INTO sentinel_jurisdiction_config "
                "(jurisdiction_key, is_active, is_primary) VALUES (%s, 1, 1) ON CONFLICT DO NOTHING",
                ("GDPR",),
            )
            # Honour any jurisdictions already in use
            used = {row[0] for row in conn.execute(
                "SELECT DISTINCT regulation FROM sentinel_ropa WHERE regulation IS NOT NULL"
            ).fetchall() if row[0] in JURISDICTION_RULES}
            for reg in used:
                if reg != "GDPR":
                    conn.execute(
                        "INSERT INTO sentinel_jurisdiction_config "
                        "(jurisdiction_key, is_active, is_primary) VALUES (%s, 1, 0) ON CONFLICT DO NOTHING",
                        (reg,),
                    )
            conn.commit()
        elif not conn.execute(
            "SELECT 1 FROM sentinel_jurisdiction_config WHERE is_primary=1"
        ).fetchone():
            # Existing install with no primary — promote the first active one
            first = conn.execute(
                "SELECT jurisdiction_key FROM sentinel_jurisdiction_config "
                "WHERE is_active=1 LIMIT 1"
            ).fetchone()
            if first:
                conn.execute(
                    "UPDATE sentinel_jurisdiction_config SET is_primary=1 "
                    "WHERE jurisdiction_key=%s", (first[0],),
                )
            conn.commit()
    except Exception:
        pass

    # ── Seed AIIA impact dimensions (PLAN-20) ────────────────────────────────
    try:
        existing_aiia_dims = conn.execute(
            "SELECT COUNT(*) FROM sentinel_aiia_dimensions"
        ).fetchone()[0]
        if existing_aiia_dims == 0:
            for idx, name in enumerate([
                "Financial", "Operational", "Reputational", "Regulatory/Legal",
                "Privacy", "Security", "Ethical/Fairness", "Societal",
            ], start=1):
                conn.execute(
                    "INSERT INTO sentinel_aiia_dimensions (name, order_idx) VALUES (%s,%s)",
                    (name, idx),
                )
            conn.commit()
    except Exception:
        pass

    # ── Seed AI controls catalogue (PLAN-21) ─────────────────────────────────
    # The app never reads the source xlsx; only the committed JSON that
    # scripts/extract_ai_controls.py produced from it once, on a dev machine.
    try:
        existing_aicc = conn.execute("SELECT COUNT(*) FROM ai_control_catalogue").fetchone()[0]
        if existing_aicc == 0:
            import json as _json
            seed_path = os.path.join(os.path.dirname(__file__), "seeds", "ai_controls_seed.json")
            if os.path.exists(seed_path):
                with open(seed_path, encoding="utf-8") as f:
                    _ai_controls = _json.load(f)
                for row in _ai_controls:
                    conn.execute(
                        "INSERT INTO ai_control_catalogue (ref, title, description, pillar, source) "
                        "VALUES (%s,%s,%s,%s,'built_in') ON CONFLICT DO NOTHING",
                        (row["ref"], row["title"], row.get("description"), row["pillar"]),
                    )
                conn.commit()
            else:
                import logging as _logging
                _logging.getLogger(__name__).warning(
                    "AI controls seed file not found at %s -- catalogue starts empty", seed_path
                )
    except Exception:
        pass

    # ── Seed ERM risk appetite defaults ──────────────────────────────────────
    try:
        existing_appetite = conn.execute("SELECT COUNT(*) FROM erm_risk_appetite").fetchone()[0]
        if existing_appetite == 0:
            _APPETITE_SEEDS = [
                ("Strategic Risk",          "low",    9,  "Strategic risks are treated with a low appetite, board-level review required"),
                ("Operational Risk",        "medium", 12, "Operational risks tolerated up to medium level with appropriate controls"),
                ("Compliance & Legal Risk", "low",    6,  "Zero tolerance for compliance breaches, immediate escalation required"),
                ("Financial Risk",          "medium", 12, "Financial risks managed within approved budget and insurance cover"),
                ("Reputational Risk",       "low",    9,  "Reputational risks actively managed, proactive communication required"),
                ("Technology Risk",         "medium", 15, "Technology risks mitigated through redundancy and security controls"),
                ("Third Party Risk",        "medium", 12, "Vendor/supplier risks managed through due diligence and contracts"),
                ("Environmental Risk",      "high",   20, "Environmental risks accepted within regulatory limits"),
            ]
            for cat, lvl, max_s, desc in _APPETITE_SEEDS:
                conn.execute(
                    "INSERT INTO erm_risk_appetite (category, appetite_level, max_score, description) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                    (cat, lvl, max_s, desc),
                )
            conn.commit()
    except Exception:
        pass

    # ── Seed ERM risk library ─────────────────────────────────────────────────
    try:
        existing_library = conn.execute("SELECT COUNT(*) FROM erm_risk_library").fetchone()[0]
        if existing_library == 0:
            _LIBRARY_SEEDS = [
                # (title, description, category, likelihood, impact, treatment, controls, industries, regulations, tags)
                ("Ransomware Attack","Malicious encryption of critical systems demanding payment","Technology Risk",4,5,"mitigate","MFA, backups, EDR, patch management","all","ISO 27001, NIST CSF","cyber,ransomware,critical"),
                ("Data Breach - PII Exposure","Unauthorised access to or disclosure of personal data","Compliance & Legal Risk",3,5,"mitigate","Access controls, encryption, DLP","all","Zimbabwe CDPA, POPIA, HIPAA","data,privacy,cdpa"),
                ("Key Person Dependency","Critical operations reliant on single individual","Operational Risk",3,4,"mitigate","Knowledge transfer, cross-training, succession planning","all","","hr,operational"),
                ("Cloud Provider Outage","Primary cloud/SaaS provider unavailability","Technology Risk",3,4,"mitigate","Multi-cloud, SLA monitoring, DR plan","all","ISO 22301","cloud,availability,dr"),
                ("Supplier Bankruptcy / Failure","Key supplier ceases operations unexpectedly","Third Party Risk",2,5,"mitigate","Supplier due diligence, alternative suppliers, contracts","all","","vendor,supply_chain"),
                ("Internal Fraud","Employee misappropriation of funds or assets","Operational Risk",2,5,"mitigate","Segregation of duties, audit trails, background checks","financial,telecom","","fraud,internal"),
                ("Regulatory Non-Compliance","Failure to meet legal or regulatory requirements","Compliance & Legal Risk",3,5,"avoid","Compliance register, legal review, training","all","Zimbabwe CDPA, ISO 27001, POPIA","regulatory,compliance"),
                ("Pandemic / Health Crisis","Widespread illness impacting workforce availability","Strategic Risk",2,4,"mitigate","Remote work capability, succession planning, BCM","all","ISO 22301","pandemic,bcm,strategic"),
                ("Natural Disaster","Flood, earthquake, fire affecting primary facilities","Strategic Risk",2,5,"mitigate","Business continuity plan, off-site backups, insurance","all","ISO 22301","disaster,bcm"),
                ("Zero-Day Vulnerability","Exploitation of previously unknown software vulnerability","Technology Risk",3,5,"mitigate","Vulnerability management, threat intelligence, patch SLAs","all","ISO 27001, NIST","cyber,vulnerability"),
                ("Currency / FX Exposure","Adverse exchange rate movements impacting financials","Financial Risk",3,3,"mitigate","Hedging, multi-currency accounts, FX policy","financial","","financial,fx"),
                ("Liquidity Risk","Inability to meet short-term financial obligations","Financial Risk",2,5,"mitigate","Cash flow forecasting, credit facilities, reserves","financial","","financial,liquidity"),
                ("Reputational Damage - Social Media","Viral negative content damaging brand perception","Reputational Risk",3,4,"mitigate","Social media policy, PR response plan, monitoring","all","","reputation,social"),
                ("Phishing / Social Engineering","Staff tricked into disclosing credentials or transferring funds","Operational Risk",4,4,"mitigate","Security awareness training, MFA, email filtering","all","ISO 27001","phishing,human_error"),
                ("Access Control Failure","Inappropriate access to sensitive systems or data","Compliance & Legal Risk",3,4,"mitigate","IAM, privilege review, PAM, access logging","all","ISO 27001, Zimbabwe CDPA","access,iam"),
                ("Third-Party Data Breach","Vendor or partner suffers breach exposing shared data","Third Party Risk",3,5,"mitigate","Vendor assessments, DPAs, contract clauses","all","Zimbabwe CDPA, POPIA","vendor,data,privacy"),
                ("Business Email Compromise (BEC)","Fraudulent email redirection of payments","Operational Risk",3,5,"mitigate","Email authentication, payment verification, training","financial,telecom","","bec,fraud,email"),
                ("Data Subject Consent Failure","Processing personal data without a valid consent basis or lawful ground","Compliance & Legal Risk",3,4,"avoid","Consent management, privacy notices, DPO oversight","all","Zimbabwe CDPA, POPIA","cdpa,consent,privacy"),
                ("IT Disaster Recovery Gap","Critical systems lack tested recovery procedures","Technology Risk",3,4,"mitigate","DR plan, regular testing, RTO/RPO definition","all","ISO 22301, ISO 27001","dr,it,recovery"),
                ("Talent Retention Risk","Loss of skilled staff to competitors","Operational Risk",3,3,"mitigate","Competitive compensation, engagement, succession planning","all","","hr,talent,operational"),
                ("Regulatory Action / Fine","Regulator investigates or fines the organisation","Compliance & Legal Risk",2,5,"avoid","Compliance programme, legal monitoring, self-assessment","all","Zimbabwe CDPA, POPIA, ISO","regulatory,fine"),
                ("Payment System Failure","Critical payment processing unavailable","Technology Risk",3,5,"mitigate","Redundant payment rails, manual fallback, monitoring","financial,telecom","ISO 22301","payments,availability"),
                ("SIM Swap / Telecoms Fraud","Fraudulent number porting enabling account takeover","Operational Risk",4,4,"mitigate","Multi-factor auth, verification controls, fraud monitoring","telecom","","telecom,fraud,sim"),
                ("Contact Centre Data Leak","Agent accidentally or intentionally discloses customer PII","Operational Risk",3,4,"mitigate","Screen recording policy, CRM access controls, training","telecom,financial","Zimbabwe CDPA","contact_centre,data,privacy"),
                ("AI / Model Risk","AI model produces harmful, biased, or incorrect outputs","Technology Risk",3,4,"mitigate","AI governance, model validation, human oversight","all","ISO 42001","ai,model,technology"),
            ]
            for row in _LIBRARY_SEEDS:
                conn.execute(
                    "INSERT INTO erm_risk_library "
                    "(title, description, category, default_likelihood, default_impact, "
                    "typical_treatment, suggested_controls, applicable_industries, "
                    "regulatory_references, tags) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                    row,
                )
            conn.commit()
    except Exception:
        pass

    # ── Migrate ERM library regulation references to active jurisdiction ───────
    try:
        _GDPR_REPL = [
            ("GDPR, POPIA, HIPAA",  "Zimbabwe CDPA, POPIA, HIPAA"),
            ("GDPR, ISO 27001, POPIA", "Zimbabwe CDPA, ISO 27001, POPIA"),
            ("ISO 27001, GDPR",     "ISO 27001, Zimbabwe CDPA"),
            ("GDPR, POPIA",         "Zimbabwe CDPA, POPIA"),
            ("GDPR, POPIA, ISO",    "Zimbabwe CDPA, POPIA, ISO"),
            ("GDPR",                "Zimbabwe CDPA"),
        ]
        for old_ref, new_ref in _GDPR_REPL:
            conn.execute(
                "UPDATE erm_risk_library SET regulatory_references=%s "
                "WHERE regulatory_references=%s",
                (new_ref, old_ref),
            )
        conn.execute(
            "UPDATE erm_risk_library SET title=%s, description=%s, tags=%s "
            "WHERE title='GDPR Consent Failure'",
            ("Data Subject Consent Failure",
             "Processing personal data without a valid consent basis or lawful ground",
             "cdpa,consent,privacy"),
        )
        conn.commit()
    except Exception:
        pass

    # ── Seed ERM Risk Rating Framework (OmniContact default template) ────────
    try:
        existing_fw = conn.execute("SELECT COUNT(*) FROM erm_risk_frameworks").fetchone()[0]
        if existing_fw == 0:
            fw_id = insert_returning_id(
                conn,
                "INSERT INTO erm_risk_frameworks (name, description, is_active, is_default, source) "
                "VALUES (%s,%s,1,1,'built_in')",
                ("OmniContact Rating System",
                 "Default multi-dimension risk rating methodology: financial and qualitative "
                 "impact scoring across 7 factors, frequency-based likelihood, a 5-band risk "
                 "matrix, control effectiveness, and a 2-level risk taxonomy."),
            )

            # impact dimensions — Financial Exposure's 3 sub-metrics first, then the
            # qualitative dimensions, matching the source template's order. Each level
            # tuple is (description, threshold_label, threshold_min, threshold_max).
            _DIMENSIONS = [
                ("Financial Exposure — % Revenue", [
                    ("X < 0.1%", "X < 0.1% (< $583,170)", None, 0.001),
                    ("0.1% ≤ X < 0.4%", "0.1% ≤ X < 0.4% ($583,170–$2,332,681)", 0.001, 0.004),
                    ("0.4% ≤ X < 0.6%", "0.4% ≤ X < 0.6% ($2,332,681–$3,499,022)", 0.004, 0.006),
                    ("0.6% ≤ X < 0.8%", "0.6% ≤ X < 0.8% ($3,499,022–$4,665,363)", 0.006, 0.008),
                    ("X ≥ 0.8%", "X ≥ 0.8% (> $4,665,363)", 0.008, None),
                ]),
                ("Financial Exposure — % EBITDA", [
                    ("X < 0.5%", "X < 0.5% (< $1,350,444)", None, 0.005),
                    ("0.5% ≤ X < 1.0%", "0.5% ≤ X < 1.0% ($1,350,444–$2,700,888)", 0.005, 0.01),
                    ("1.0% ≤ X < 1.5%", "1.0% ≤ X < 1.5% ($2,700,888–$4,051,332)", 0.01, 0.015),
                    ("1.5% ≤ X < 2.0%", "1.5% ≤ X < 2.0% ($4,051,332–$5,401,777)", 0.015, 0.02),
                    ("X ≥ 2.0%", "X ≥ 2.0% (> $5,401,777)", 0.02, None),
                ]),
                ("Financial Exposure — % Total Assets", [
                    ("X < 0.05%", "X < 0.05% (< $500,200)", None, 0.0005),
                    ("0.05% ≤ X < 0.15%", "0.05% ≤ X < 0.15% ($500,200–$1,500,600)", 0.0005, 0.0015),
                    ("0.15% ≤ X < 0.25%", "0.15% ≤ X < 0.25% ($1,500,600–$2,501,000)", 0.0015, 0.0025),
                    ("0.25% ≤ X < 0.35%", "0.25% ≤ X < 0.35% ($2,501,000–$3,501,400)", 0.0025, 0.0035),
                    ("X ≥ 0.35%", "X ≥ 0.35% (> $3,501,400)", 0.0035, None),
                ]),
                ("Brand Damage", [
                    ("No impact on brand.", None, None, None),
                    ("Impact is isolated to a small group of existing customers. Damage is reversible.", None, None, None),
                    ("Negative impact is regional, is in the public domain, but with limited publicity.", None, None, None),
                    ("Negative impact is regional with widespread publicity, or national/global with limited publicity.", None, None, None),
                    ("Long-term irreparable damage. Negative impact is national or global and is widely publicised.", None, None, None),
                ]),
                ("Regulatory / Legal Action", [
                    ("No breaches of regulatory or contractual obligations.", None, None, None),
                    ("Breaches of regulatory or contractual obligations are confined to an isolated incident or incidents. Not systemic.", None, None, None),
                    ("Breach of regulatory or contractual obligations with costs to the business or client, and increased scrutiny from the regulator or the customer.", None, None, None),
                    ("Regulatory censure or action. Significant breach of rules or contract. Possibility of action against specific member(s) of senior management.", None, None, None),
                    ("Public regulatory fines, censure, or major litigation potential. Possibility of imprisonment for senior management.", None, None, None),
                ]),
                ("Customer / Operations", [
                    ("Failures are isolated or limited to a small number of internal personnel.", None, None, None),
                    ("Failure limited to a small group of customers or one business relationship.", None, None, None),
                    ("Systemic failure, impacts a specific customer group, transaction types or agents. Excludes sales practices.", None, None, None),
                    ("Systemic failure impacts multiple product groups, transaction types, or an entire distribution channel. Includes sales practices.", None, None, None),
                    ("Catastrophic failure impacting a broad spectrum of customer groups and distribution channels (e.g. core system failure, systemic fraud).", None, None, None),
                ]),
                ("Environment", [
                    ("Impact can be managed as part of daily activity, minimum environmental harm.", None, None, None),
                    ("Short-term (less than 1 year), localised environmental damage or loss of ecological amenities that could be reversed with minimal effort.", None, None, None),
                    ("Medium-term (1–10 years), localised environmental damage or loss of ecological amenities that might be reversed with intensive efforts.", None, None, None),
                    ("Long-term (greater than 10 years), widespread environmental damage or loss of ecological amenity.", None, None, None),
                    ("Permanent (greater than 100 years), widespread and significant environmental damage or loss of ecological amenity.", None, None, None),
                ]),
                ("People", [
                    ("Impact can be managed as part of daily activities; no injury potential, limited to first aid with a maximum impact of 1 day lost time. Localised HR problems resulting in employee dissatisfaction.", None, None, None),
                    ("Single lost time injury. Medium scale loss or unavailability of critical staff for under 1 week (industrial action, pandemic, worker dissatisfaction or terminations). Inability to attract and retain qualified personnel in non-critical roles.", None, None, None),
                    ("Isolated instances of chronic disease; multiple lost time injuries. Medium scale loss or unavailability of critical staff for under 1 week. Inability to attract and retain qualified personnel in critical roles.", None, None, None),
                    ("Single fatality or multiple permanent disabilities; multiple cases of chronic disease. Large scale loss or unavailability of critical staff (1 week to 1 month).", None, None, None),
                    ("Multiple fatalities. Large scale loss or unavailability of critical staff for more than 1 month.", None, None, None),
                ]),
                ("Media", [
                    ("No press reporting. Stakeholder concerns resulting in an informal warning to employees.", None, None, None),
                    ("State media reporting for more than 3 days. Stakeholder concerns resulting in disciplinary action on employees.", None, None, None),
                    ("State media reporting for more than 3 days. Stakeholder concerns resulting in a Manager resigning.", None, None, None),
                    ("Days of national media reporting. Shareholding Ministers' concerns resulting in reduction of delegated authority.", None, None, None),
                    ("Sustained adverse national/international media reporting. Shareholding Ministers' concerns resulting in intervention/take-over of decision making; COO departs and Board is restructured.", None, None, None),
                ]),
            ]
            for dim_idx, (dim_name, levels) in enumerate(_DIMENSIONS):
                dim_id = insert_returning_id(
                    conn,
                    "INSERT INTO erm_framework_impact_dimensions (framework_id, name, order_idx) VALUES (%s,%s,%s)",
                    (fw_id, dim_name, dim_idx),
                )
                for lvl, (desc, thresh_label, tmin, tmax) in enumerate(levels, start=1):
                    conn.execute(
                        "INSERT INTO erm_framework_impact_levels "
                        "(dimension_id, level, description, threshold_label, threshold_min, threshold_max) "
                        "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                        (dim_id, lvl, desc, thresh_label, tmin, tmax),
                    )

            # flat 5-point scales: likelihood + generic impact labels + control effectiveness.
            # Control effectiveness is seeded 1=Ineffective..5=Effective (ORM's existing
            # direction, orm_rcsa_risks/data_service.py:554 residual=inherent*(1-eff/5)) —
            # the source template's own 1=Strong..5=Weak direction is incompatible with that
            # formula (it would zero out residual risk for the weakest controls), so the
            # narrative labels below are the template's, deliberately reassigned to the
            # opposite level numbers.
            _SCALES = {
                "likelihood": [
                    (1, "Rare", "In more than / every 5 years"),
                    (2, "Infrequent", "Within the next / every 3-5 years"),
                    (3, "Occasional", "Within the next / every 1-3 years"),
                    (4, "Frequent", "Within the next / every 1 year"),
                    (5, "Imminent", "Within the next / every quarter"),
                ],
                "impact": [
                    (1, "Minor", None),
                    (2, "Moderate", None),
                    (3, "Significant", None),
                    (4, "Severe", None),
                    (5, "Catastrophic", None),
                ],
                "control_effectiveness": [
                    (1, "Weak or Non-existent",
                     "The control processes and management's mitigating activities do not allow for "
                     "effective management of the risk; there is no reduction in the frequency and/or "
                     "impact of the risk event."),
                    (2, "Marginally Adequate",
                     "The processes and management's mitigating activities allow for marginal management "
                     "of the risk; there is minimal reduction in frequency and/or impact. Major gaps and "
                     "deficiencies have been identified."),
                    (3, "Adequate",
                     "The control processes and management's mitigating activities allow for effective "
                     "management of the risk, reducing the frequency and/or impact of the risk event "
                     "occurring. Opportunities remain for improvement or additional compensating controls."),
                    (4, "Reasonably Strong",
                     "The control processes and management's mitigating activities are more than adequate "
                     "and allow for management of the risk, reducing frequency and/or impact; incremental "
                     "opportunities for improvement remain."),
                    (5, "Strong",
                     "The control processes and management's mitigating procedures are strong and allow "
                     "for effective management of the risk, significantly reducing the frequency and/or "
                     "impact of the risk. This does not mean there is no exposure to risk or that risk has "
                     "been reduced to zero."),
                ],
            }
            for scale_type, rows in _SCALES.items():
                for level, label, desc in rows:
                    conn.execute(
                        "INSERT INTO erm_framework_scales (framework_id, scale_type, level, label, description) "
                        "VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                        (fw_id, scale_type, level, label, desc),
                    )

            # 5-band matrix — colors match the source template's own cell fills.
            _BANDS = [
                ("very_low", "Very Low", "#00B050", 0),
                ("low",      "Low",      "#92D050", 1),
                ("moderate", "Moderate", "#FFFF00", 2),
                ("high",     "High",     "#FFC000", 3),
                ("critical", "Critical", "#FF0000", 4),
            ]
            for band_key, label, color, sort_order in _BANDS:
                conn.execute(
                    "INSERT INTO erm_framework_bands (framework_id, band_key, label, color, sort_order) "
                    "VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                    (fw_id, band_key, label, color, sort_order),
                )
            _valid_bands = {b[0] for b in _BANDS}

            # matrix is asymmetric (a hand-tuned governance grid, not a formula) — stored
            # explicitly rather than derived from a likelihood*impact cutoff.
            _MATRIX = {
                1: ["very_low", "very_low", "low",      "low",      "moderate"],
                2: ["very_low", "very_low", "low",      "moderate", "moderate"],
                3: ["very_low", "low",      "moderate", "high",     "high"],
                4: ["low",      "moderate", "high",     "high",     "critical"],
                5: ["low",      "moderate", "high",     "critical", "critical"],
            }
            for likelihood, row in _MATRIX.items():
                for impact, band_key in enumerate(row, start=1):
                    if band_key not in _valid_bands:
                        raise ValueError(f"seed error: unknown band_key {band_key!r}")
                    conn.execute(
                        "INSERT INTO erm_framework_matrix_bands (framework_id, likelihood, impact, band_key) "
                        "VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                        (fw_id, likelihood, impact, band_key),
                    )

            # 2-level taxonomy — Strategic/Reputational/Legal & Regulatory/Credit/Financial
            # have no sub-categories in the source template (left blank there too).
            _TAXONOMY = [
                ("Strategic Risk", []),
                ("Operational Risk", ["People", "Processes", "Systems", "Fraud", "Physical Assets"]),
                ("Compliance & Legal Risk", []),
                ("Credit Risk", []),
                ("Financial Risk", []),
                ("Reputational Risk", []),
                ("Technology Risk", ["Cybersecurity", "Infrastructure", "Data"]),
                ("Third Party Risk", ["Vendor Management", "Outsourcing", "Supply Chain"]),
                ("Environmental Risk", []),
                ("Market Risk", ["Exchange Rate", "Liquidity", "Interest Rate", "Competition"]),
            ]
            for idx, (name, children) in enumerate(_TAXONOMY):
                parent_id = insert_returning_id(
                    conn,
                    "INSERT INTO erm_framework_taxonomy (framework_id, parent_id, name, order_idx) "
                    "VALUES (%s,NULL,%s,%s)",
                    (fw_id, name, idx),
                )
                for cidx, child_name in enumerate(children):
                    conn.execute(
                        "INSERT INTO erm_framework_taxonomy (framework_id, parent_id, name, order_idx) "
                        "VALUES (%s,%s,%s,%s)",
                        (fw_id, parent_id, child_name, cidx),
                    )
            conn.commit()
    except Exception:
        pass

    # ── Idempotent taxonomy extension: add missing L1 nodes + rename ─────────
    # The original seed had 7 L1 taxonomy nodes; this migration adds the 3 new
    # ones and renames "Legal & Regulatory Risk" to "Compliance & Legal Risk".
    try:
        fw_row = conn.execute(
            "SELECT id FROM erm_risk_frameworks WHERE is_active=1"
        ).fetchone()
        if fw_row:
            _fw_id = fw_row[0] if isinstance(fw_row, (tuple, list)) else fw_row["id"]
            conn.execute(
                "UPDATE erm_framework_taxonomy SET name=%s WHERE framework_id=%s AND name=%s",
                ("Compliance & Legal Risk", _fw_id, "Legal & Regulatory Risk"),
            )
            _NEW_TAXONOMY_NODES = [
                ("Technology Risk", ["Cybersecurity", "Infrastructure", "Data"]),
                ("Third Party Risk", ["Vendor Management", "Outsourcing", "Supply Chain"]),
                ("Environmental Risk", []),
            ]
            for _t_name, _t_children in _NEW_TAXONOMY_NODES:
                exists = conn.execute(
                    "SELECT id FROM erm_framework_taxonomy WHERE framework_id=%s AND name=%s AND parent_id IS NULL",
                    (_fw_id, _t_name),
                ).fetchone()
                if not exists:
                    _max_ord = conn.execute(
                        "SELECT COALESCE(MAX(order_idx),0) FROM erm_framework_taxonomy WHERE framework_id=%s AND parent_id IS NULL",
                        (_fw_id,),
                    ).fetchone()
                    _next_ord = ((_max_ord[0] if isinstance(_max_ord, (tuple, list)) else _max_ord["COALESCE(MAX(order_idx),0)"]) or 0) + 1
                    _parent_id = insert_returning_id(
                        conn,
                        "INSERT INTO erm_framework_taxonomy (framework_id, parent_id, name, order_idx) VALUES (%s,%s,%s,%s)",
                        (_fw_id, None, _t_name, _next_ord),
                    )
                    for _ci, _cname in enumerate(_t_children):
                        conn.execute(
                            "INSERT INTO erm_framework_taxonomy (framework_id, parent_id, name, order_idx) VALUES (%s,%s,%s,%s)",
                            (_fw_id, _parent_id, _cname, _ci),
                        )
            conn.commit()
    except Exception:
        pass

    # ── Idempotent category rename: old slug-style -> taxonomy names ─────────
    # Safe: if already migrated, WHERE matches zero rows. Runs every startup.
    try:
        _CATEGORY_RENAMES = {
            "strategic": "Strategic Risk", "operational": "Operational Risk",
            "compliance": "Compliance & Legal Risk", "financial": "Financial Risk",
            "reputational": "Reputational Risk", "technology": "Technology Risk",
            "third_party": "Third Party Risk", "environmental": "Environmental Risk",
            "data_breach": "Technology Risk", "privacy": "Compliance & Legal Risk",
        }
        for old, new in _CATEGORY_RENAMES.items():
            conn.execute("UPDATE erm_enterprise_risks SET category=%s WHERE category=%s", (new, old))
            conn.execute("UPDATE erm_risk_appetite SET category=%s WHERE category=%s", (new, old))
            conn.execute("UPDATE erm_risk_library SET category=%s WHERE category=%s", (new, old))
        conn.commit()
    except Exception:
        pass

    # ── Recompute qualitative_score against the active framework matrix ──────
    # Unconditional (not count-gated): the seeded matrix is asymmetric so it
    # won't reproduce the old flat likelihood*impact cutoffs cell-for-cell.
    # Safe to run every startup since it's a pure function of stored
    # likelihood/impact. Kept in its own try/except so a failure here can
    # never suppress the framework-seeding block above, or vice versa.
    try:
        band_map = {(r[0], r[1]): r[2] for r in conn.execute(
            "SELECT mb.likelihood, mb.impact, mb.band_key FROM erm_framework_matrix_bands mb "
            "JOIN erm_risk_frameworks f ON f.id=mb.framework_id WHERE f.is_active=1"
        ).fetchall()}
        if band_map:
            for rid, likelihood, impact in conn.execute(
                "SELECT id, likelihood, impact FROM erm_enterprise_risks"
            ).fetchall():
                band = band_map.get((likelihood or 3, impact or 3), "moderate")
                conn.execute(
                    "UPDATE erm_enterprise_risks SET qualitative_score=%s WHERE id=%s",
                    (band, rid),
                )
            conn.commit()
    except Exception:
        pass

    # ── ERM v2 (PLAN-23): pillar seed + IRR/risk_ref backfill ────────────────
    try:
        existing_pillars = conn.execute("SELECT COUNT(*) FROM erm_pillars").fetchone()[0]
        if existing_pillars == 0:
            for name, desc in [
                ("People", "Workforce, culture, skills and safety"),
                ("Financial", "Revenue, cost, liquidity and capital"),
                ("Operational Excellence", "Processes, delivery and quality"),
                ("Customer", "Customer trust, service and retention"),
                ("Technology & Innovation", "Systems, data and innovation capacity"),
                ("Reputation & Brand", "Public image and stakeholder confidence"),
            ]:
                conn.execute(
                    "INSERT INTO erm_pillars (name, description) VALUES (%s,%s)",
                    (name, desc))
            conn.commit()
    except Exception:
        pass

    # IRR backfill: runs every startup, matches zero rows once populated.
    try:
        conn.execute(
            "UPDATE erm_enterprise_risks "
            "SET irr_score = COALESCE(inherent_score, likelihood*impact, 9) "
            "WHERE irr_score IS NULL")
        conn.commit()
    except Exception:
        pass

    # risk_ref backfill: assign RSK-0001-style refs to legacy rows, continuing
    # from the current maximum numeric suffix. Looped in Python (not one SQL
    # statement) since each row needs a distinct, sequential ref.
    try:
        existing_refs = conn.execute(
            "SELECT risk_ref FROM erm_enterprise_risks WHERE risk_ref IS NOT NULL"
        ).fetchall()
        max_seq = 0
        for row in existing_refs:
            m = re.match(r"^RSK-(\d+)$", row[0] or "")
            if m:
                max_seq = max(max_seq, int(m.group(1)))
        unref_rows = conn.execute(
            "SELECT id FROM erm_enterprise_risks WHERE risk_ref IS NULL ORDER BY id"
        ).fetchall()
        for row in unref_rows:
            max_seq += 1
            conn.execute(
                "UPDATE erm_enterprise_risks SET risk_ref=%s WHERE id=%s",
                (f"RSK-{max_seq:04d}", row[0]))
        if unref_rows:
            conn.commit()
    except Exception:
        pass

    # Keep aria_frameworks in sync (backward compat)
    try:
        existing_aria = {row[0] for row in conn.execute(
            "SELECT name FROM aria_frameworks"
        ).fetchall()}
        for name, desc, color, modules in _EXPECTED_FRAMEWORKS:
            if name not in existing_aria:
                conn.execute(
                    "INSERT INTO aria_frameworks (name, description, color, relevant_modules, is_active) "
                    "VALUES (%s, %s, %s, %s, 1)",
                    (name, desc, color, modules),
                )
        conn.commit()
    except Exception:
        pass


    # ── Seed ORM Event Templates ──────────────────────────────────────────────
    # (title, description, category, event_type, severity, department,
    #  process_affected, root_cause_category, corrective_action, preventive_action,
    #  basel_category, tags)
    _ORM_EVENT_TEMPLATES = [
        # ── Cybersecurity ──────────────────────────────────────────────────────
        ("Ransomware Attack",
         "Ransomware has encrypted critical systems or files, preventing normal business operations. Multiple systems may be affected.",
         "Cybersecurity", "system_failure", "critical", "IT / Security",
         "Server & File Management", "system",
         "1. Immediately isolate affected systems from the network.\n2. Engage incident response team and notify senior management.\n3. Assess scope using unaffected systems — identify encrypted files/servers.\n4. Check backups for integrity; initiate restore from last clean backup.\n5. Notify law enforcement and relevant regulators if personal data is involved.",
         "1. Enforce offline/immutable backups tested monthly.\n2. Deploy endpoint detection and response (EDR) on all devices.\n3. Implement network segmentation to limit lateral movement.\n4. Run quarterly phishing and security awareness training.\n5. Maintain and test an up-to-date incident response playbook.",
         "business_disruption", "ransomware,cyber,encryption,malware"),

        ("Phishing / Social Engineering Attack",
         "One or more employees received targeted phishing emails, resulting in credential compromise or malicious software installation.",
         "Cybersecurity", "fraud", "high", "IT / Security",
         "Email & Communications", "people",
         "1. Reset compromised credentials immediately and enforce MFA.\n2. Quarantine affected devices for forensic analysis.\n3. Notify affected users and HR.\n4. Scan mail gateway logs for similar messages and block sender.",
         "1. Deploy advanced email filtering (DMARC, SPF, DKIM).\n2. Run regular simulated phishing exercises.\n3. Enforce MFA on all systems and accounts.\n4. Establish a clear 'report suspicious email' process.",
         "external_fraud", "phishing,social-engineering,email,credentials"),

        ("Unauthorised System Access",
         "Unauthorised access to a system, application, or data store was detected, potentially resulting in data theft or modification.",
         "Cybersecurity", "system_failure", "critical", "IT / Security",
         "Access Management", "system",
         "1. Immediately revoke compromised credentials and active sessions.\n2. Preserve system logs for forensic investigation.\n3. Determine scope of access and identify any data exfiltrated.\n4. Notify DPO if personal data was accessed.",
         "1. Enforce principle of least privilege across all systems.\n2. Implement privileged access management (PAM) tooling.\n3. Enable real-time alerting on unusual login patterns.\n4. Conduct quarterly access rights reviews.",
         "internal_fraud", "unauthorised-access,intrusion,credentials"),

        ("DDoS / Service Disruption Attack",
         "A Distributed Denial of Service attack has overwhelmed internet-facing infrastructure, causing service degradation or complete outage.",
         "Cybersecurity", "outage", "high", "IT / Security",
         "Network & Infrastructure", "external",
         "1. Engage DDoS mitigation provider and activate scrubbing services.\n2. Notify ISP and CDN provider.\n3. Switch to backup connectivity or rate-limit traffic at perimeter.\n4. Update stakeholders on service restoration ETA.",
         "1. Subscribe to a managed DDoS mitigation service.\n2. Maintain a DDoS response runbook with ISP contact numbers.\n3. Deploy rate limiting and bot-detection on all public endpoints.\n4. Conduct annual resilience testing including DDoS simulation.",
         "business_disruption", "ddos,network,outage,cyber"),

        ("Malware / Virus Detection",
         "Malware or a virus has been detected on one or more endpoints or servers. System integrity may be compromised.",
         "Cybersecurity", "system_failure", "high", "IT / Security",
         "Endpoint Management", "system",
         "1. Quarantine infected device(s) from the network immediately.\n2. Run full antivirus/EDR scan across the environment.\n3. Identify the malware variant and assess scope of compromise.\n4. Wipe and rebuild affected systems from clean images if necessary.",
         "1. Maintain up-to-date antivirus and EDR on all endpoints.\n2. Disable AutoRun and restrict USB/removable media.\n3. Patch all operating systems and software on a defined schedule.\n4. Restrict administrative rights to IT-approved accounts only.",
         "business_disruption", "malware,virus,endpoint,security"),

        ("Insider Threat",
         "An employee or contractor has intentionally or negligently accessed, modified, or exfiltrated sensitive data or systems beyond their authorisation.",
         "Cybersecurity", "fraud", "critical", "HR / Legal",
         "Data Governance", "people",
         "1. Suspend the individual's access pending investigation.\n2. Preserve all relevant logs, emails, and access records.\n3. Engage HR, Legal, and if warranted, law enforcement.\n4. Notify affected parties and regulators if required by law.",
         "1. Implement data loss prevention (DLP) tooling.\n2. Monitor privileged user activity with UEBA tools.\n3. Enforce separation of duties for sensitive processes.\n4. Conduct background checks and periodic recertification of access rights.",
         "internal_fraud", "insider-threat,data-theft,privilege-abuse"),

        # ── Data & Privacy ─────────────────────────────────────────────────────
        ("Personal Data Breach",
         "Personal data has been accidentally or unlawfully accessed, disclosed, altered, or destroyed. Regulatory notification obligations may apply.",
         "Data & Privacy", "system_failure", "critical", "Privacy / Legal",
         "Data Processing", "system",
         "1. Contain the breach — stop ongoing access or disclosure.\n2. Notify DPO within 72 hours of discovery.\n3. Assess risk to data subjects and determine notification obligation.\n4. Document the breach in the breach register.",
         "1. Implement data encryption at rest and in transit.\n2. Apply strict access controls and regular access reviews.\n3. Train all staff on data handling and breach reporting procedures.\n4. Conduct annual DPIA reviews of high-risk processing activities.",
         "clients_products", "data-breach,privacy,gdpr,personal-data"),

        ("Data Exfiltration",
         "Sensitive data has been transferred outside the organisation without authorisation, either through malicious action or misconfiguration.",
         "Data & Privacy", "fraud", "critical", "IT / Security",
         "Data Transfer Controls", "system",
         "1. Immediately block the exfiltration channel (cloud upload, email, USB).\n2. Determine what data was exfiltrated and who it belongs to.\n3. Engage legal counsel and notify DPO.\n4. Preserve evidence for forensic analysis and potential litigation.",
         "1. Deploy data loss prevention (DLP) tools across endpoints and email.\n2. Restrict access to bulk data exports via RBAC.\n3. Monitor for unusual large-volume data transfers in SIEM.\n4. Classify sensitive data and apply protective labels.",
         "clients_products", "exfiltration,data-theft,dlp"),

        ("Unauthorised Data Disclosure",
         "Sensitive data was inadvertently disclosed to an unauthorised party, e.g., email sent to wrong recipient, public cloud bucket misconfigured.",
         "Data & Privacy", "human_error", "high", "Operations",
         "Data Sharing", "people",
         "1. Recall the email or request deletion by recipient where possible.\n2. Restrict the exposed asset (e.g., set cloud bucket to private).\n3. Assess nature and sensitivity of data disclosed.\n4. Notify DPO and evaluate regulatory reporting obligation.",
         "1. Implement email recipient verification tools (e.g., Egress, Mimecast).\n2. Require approval for bulk data exports or external file sharing.\n3. Conduct annual data classification and handling training.\n4. Audit cloud storage permissions quarterly.",
         "execution_delivery", "disclosure,data-handling,email,cloud"),

        ("Regulatory Data Compliance Violation",
         "A breach of data protection obligations has been identified, e.g., unlawful retention, processing without consent, or international transfer violation.",
         "Data & Privacy", "process_failure", "high", "Compliance / Legal",
         "Regulatory Compliance", "process",
         "1. Cease the non-compliant processing activity immediately.\n2. Notify DPO and document the violation in the compliance register.\n3. Assess need for regulatory self-reporting (e.g., ICO, POTRAZ).\n4. Review and remediate related processes and policies.",
         "1. Maintain an up-to-date Record of Processing Activities (RoPA).\n2. Conduct DPIAs for all high-risk processing activities.\n3. Schedule annual compliance audits against applicable data regulations.\n4. Enforce data minimisation principles in all new systems.",
         "clients_products", "compliance,gdpr,data-protection,regulatory"),

        # ── Process & Operations ───────────────────────────────────────────────
        ("Payment Processing Failure",
         "The payment processing system has failed or produced errors, preventing transactions from completing and resulting in revenue loss.",
         "Process & Operations", "system_failure", "high", "Finance / Operations",
         "Payment Processing", "system",
         "1. Switch to manual payment processing or fallback gateway immediately.\n2. Identify the root cause — network, gateway, or application failure.\n3. Communicate downtime to customers and merchants.\n4. Reconcile all failed transactions after restoration.",
         "1. Implement payment gateway redundancy with automatic failover.\n2. Test payment systems as part of DR exercises quarterly.\n3. Maintain a manual payment fallback procedure.\n4. Monitor payment success rates in real time with auto-alerting.",
         "business_disruption", "payment,transaction,gateway,revenue"),

        ("SLA / Service Level Breach",
         "A key service level agreement has been breached, falling below the contracted performance metrics. Penalties and customer dissatisfaction may result.",
         "Process & Operations", "process_failure", "medium", "Operations",
         "Service Delivery", "process",
         "1. Notify affected client(s) immediately and acknowledge the breach.\n2. Conduct root cause analysis and document contributing factors.\n3. Provide a remediation plan with a timeline to the client.\n4. Review SLA terms to confirm penalty or cure provisions.",
         "1. Implement real-time SLA monitoring dashboards.\n2. Set internal early-warning thresholds at 80% of SLA limit.\n3. Review SLA feasibility at contract renewal for all key accounts.\n4. Conduct monthly SLA performance reviews with operations leadership.",
         "clients_products", "sla,service-level,contract,performance"),

        ("Manual Processing Error",
         "A human error in a manual process resulted in incorrect data entry, miscalculation, or incorrect execution of a business transaction.",
         "Process & Operations", "human_error", "medium", "Operations",
         "Manual Operations", "people",
         "1. Identify and reverse the erroneous transaction where possible.\n2. Notify affected parties (customers, counterparts, management).\n3. Document the error and the corrective steps taken.\n4. Review other recent manual transactions for similar errors.",
         "1. Implement dual-control (four-eyes) checks on high-risk manual transactions.\n2. Automate recurring manual processes where feasible.\n3. Maintain clear, step-by-step procedural guides for critical tasks.\n4. Provide refresher training on high-risk manual procedures.",
         "execution_delivery", "manual-process,human-error,data-entry"),

        ("Workflow / Approval Process Breakdown",
         "A key internal workflow has broken down due to system failure, missing approvals, or process bypass, resulting in unauthorised or uncontrolled actions.",
         "Process & Operations", "process_failure", "medium", "Operations",
         "Internal Controls", "process",
         "1. Halt all in-flight transactions using the affected workflow.\n2. Identify what bypassed the process and assess the impact.\n3. Apply emergency manual controls until the workflow is restored.\n4. Review all decisions made during the breakdown period.",
         "1. Implement automated workflow enforcement with mandatory approval gates.\n2. Generate alerts when approvals are bypassed or overridden.\n3. Conduct regular process walkthroughs with control owners.\n4. Test workflow controls as part of annual internal audits.",
         "execution_delivery", "workflow,approval,internal-controls"),

        ("Document / Records Control Failure",
         "Critical business documents, contracts, or records were lost, misfiled, improperly modified, or inaccessible, impacting operations or compliance.",
         "Process & Operations", "process_failure", "medium", "Compliance / Operations",
         "Records Management", "process",
         "1. Attempt to recover the document from backups, version history, or email.\n2. Assess business and compliance impact of the missing/corrupted record.\n3. Notify legal if contracts or regulated documents are affected.\n4. Document the incident and any recovery actions taken.",
         "1. Implement a document management system with versioning and access controls.\n2. Define and enforce document retention policies.\n3. Back up critical records separately from general file storage.\n4. Conduct annual records management audits.",
         "execution_delivery", "records,documents,compliance,version-control"),

        # ── Technology & Systems ───────────────────────────────────────────────
        ("System / Application Outage",
         "A core business application or platform is unavailable, preventing users from carrying out business operations.",
         "Technology & Systems", "outage", "high", "IT",
         "Application Management", "system",
         "1. Trigger the incident response and escalate to IT management.\n2. Attempt restart/failover to standby systems.\n3. Communicate estimated recovery time to affected business units.\n4. Invoke business continuity procedures for critical processes.",
         "1. Implement high-availability (HA) architecture for critical systems.\n2. Maintain a tested disaster recovery (DR) plan with RTO/RPO targets.\n3. Monitor system availability 24/7 with automated alerting.\n4. Conduct regular DR failover tests at least annually.",
         "business_disruption", "outage,downtime,availability,application"),

        ("Database Failure / Corruption",
         "A critical database has failed, become unavailable, or data corruption has been detected, affecting dependent applications and data integrity.",
         "Technology & Systems", "system_failure", "critical", "IT",
         "Database Management", "system",
         "1. Take the affected application offline to prevent further data corruption.\n2. Engage database administrator to assess scope of failure or corruption.\n3. Restore from last verified clean backup.\n4. Validate data integrity after restoration before returning to production.",
         "1. Implement database replication with automated failover.\n2. Schedule and test database backups daily; verify integrity monthly.\n3. Use database integrity monitoring tools.\n4. Apply database change management through a controlled process.",
         "business_disruption", "database,corruption,backup,data-integrity"),

        ("Network / Connectivity Failure",
         "A network outage or connectivity failure has disrupted communications between systems, branches, or to cloud services.",
         "Technology & Systems", "outage", "high", "IT",
         "Network Infrastructure", "system",
         "1. Identify the affected network segment and scope of the outage.\n2. Activate backup or failover connectivity (secondary ISP, 4G/5G).\n3. Notify affected business units and provide estimated resolution time.\n4. Engage ISP or network vendor for support if external cause.",
         "1. Implement redundant network paths with automatic failover.\n2. Monitor network availability and latency in real time.\n3. Maintain and test backup connectivity options.\n4. Include network failure scenarios in annual DR testing.",
         "business_disruption", "network,connectivity,outage,isp"),

        ("Software Deployment Failure",
         "A software release or patch deployment has caused system instability, application errors, or data issues in production.",
         "Technology & Systems", "system_failure", "high", "IT",
         "Software Delivery", "process",
         "1. Roll back to the previous stable version immediately.\n2. Assess impact on data integrity — check for corrupted records.\n3. Conduct post-mortem to identify the cause of the deployment failure.\n4. Communicate impact and resolution timeline to affected users.",
         "1. Enforce mandatory testing in staging environment before production deployment.\n2. Implement automated rollback capability in CI/CD pipeline.\n3. Require change approval from IT and business owners for significant releases.\n4. Deploy during low-traffic maintenance windows.",
         "execution_delivery", "deployment,release,rollback,ci-cd"),

        ("Hardware Failure",
         "Critical hardware (server, storage, network device) has failed, impacting system availability and potentially causing data loss.",
         "Technology & Systems", "system_failure", "high", "IT",
         "Infrastructure Management", "system",
         "1. Identify failed hardware component and switch to standby/spare.\n2. Procure replacement hardware and initiate vendor SLA if under warranty.\n3. Restore from backup if data loss has occurred.\n4. Document the failure and update asset register.",
         "1. Maintain hot/warm spare hardware for critical components.\n2. Monitor hardware health metrics proactively (SMART, temperature, fan).\n3. Enforce hardware lifecycle management and replacement schedules.\n4. Maintain a hardware inventory with warranty and end-of-life dates.",
         "physical_assets", "hardware,server,storage,infrastructure"),

        # ── People & HR ────────────────────────────────────────────────────────
        ("Employee Error Causing Financial Loss",
         "An employee made an error resulting in financial loss, incorrect disbursement, or erroneous commitment to a third party.",
         "People & HR", "human_error", "high", "Operations / Finance",
         "Financial Operations", "people",
         "1. Halt any further payments or commitments related to the error.\n2. Quantify the financial impact and notify Finance and senior management.\n3. Pursue recovery from counterparty where feasible.\n4. Document the error and remediation steps.",
         "1. Implement dual-control on all significant financial transactions.\n2. Enforce transaction limits with mandatory escalation above threshold.\n3. Ensure adequate coverage and backup for critical financial roles.\n4. Provide regular training on financial procedures and controls.",
         "execution_delivery", "human-error,financial,disbursement,employee"),

        ("Key Person Unavailability",
         "A key employee in a critical role is unexpectedly unavailable, creating a single point of failure and disrupting business operations.",
         "People & HR", "human_error", "medium", "HR / Operations",
         "People Management", "people",
         "1. Activate the documented cover/backup arrangement for the role.\n2. Brief the acting person on urgent priorities and ongoing matters.\n3. Notify key stakeholders of the temporary coverage arrangement.\n4. Escalate to management if cover cannot be provided within required timeframe.",
         "1. Document deputy/succession arrangements for all critical roles.\n2. Cross-train team members to cover critical processes.\n3. Maintain current procedure guides for all time-sensitive tasks.\n4. Include key person risk in annual business impact analysis.",
         "people_practices", "key-person,single-point-of-failure,succession,hr"),

        ("Unauthorised Action by Employee",
         "An employee has performed an action outside their authorised scope, including system changes, financial transactions, or disclosure of information.",
         "People & HR", "fraud", "high", "HR / Legal",
         "Access & Authorisation Controls", "people",
         "1. Suspend the employee's access and place on administrative leave pending investigation.\n2. Preserve evidence of the unauthorised action.\n3. Engage HR, Legal, and where warranted, law enforcement.\n4. Assess impact of the unauthorised action and implement remediation.",
         "1. Enforce strict role-based access control and least-privilege principles.\n2. Implement activity logging and anomaly detection for privileged actions.\n3. Conduct regular access recertification reviews.\n4. Establish a clear disciplinary policy for policy violations.",
         "internal_fraud", "unauthorised-action,employee,policy-breach,hr"),

        ("Staff Training Non-Compliance",
         "A significant number of employees have failed to complete mandatory training (e.g., AML, data protection, security awareness), creating regulatory and operational risk.",
         "People & HR", "process_failure", "medium", "HR / Compliance",
         "Training & Development", "people",
         "1. Generate a report of all non-compliant staff and notify their line managers.\n2. Set a firm deadline for completion with escalation to senior management.\n3. Block access to sensitive systems for critically non-compliant staff where proportionate.\n4. Report non-compliance rate to the relevant governance committee.",
         "1. Automate training assignment and deadline tracking in an LMS.\n2. Include training compliance metrics in quarterly HR reports.\n3. Tie mandatory training completion to performance review process.\n4. Schedule refresher training before regulatory deadlines.",
         "people_practices", "training,compliance,mandatory-training,regulatory"),

        # ── Financial & Fraud ──────────────────────────────────────────────────
        ("Internal Fraud",
         "An employee has committed or is suspected of committing fraud, including falsification of records, misappropriation of funds, or misuse of company assets.",
         "Financial & Fraud", "fraud", "critical", "Finance / HR",
         "Financial Controls", "people",
         "1. Suspend the employee's access immediately.\n2. Preserve all relevant records and refrain from confronting the individual.\n3. Engage Legal and HR; consider involving law enforcement.\n4. Quantify financial loss and pursue recovery options including insurance.",
         "1. Implement segregation of duties in all financial processes.\n2. Conduct regular internal audits and unannounced spot checks.\n3. Maintain a confidential whistleblowing channel.\n4. Perform pre-employment background checks for financial roles.",
         "internal_fraud", "fraud,internal,misappropriation,financial-crime"),

        ("External Payment Fraud",
         "Fraudsters have exploited payment channels (wire transfer, cheque, online banking) to redirect funds or make unauthorised payments.",
         "Financial & Fraud", "fraud", "critical", "Finance",
         "Payment Processing", "external",
         "1. Contact the bank immediately to recall the payment.\n2. Freeze affected accounts and change authentication credentials.\n3. Notify law enforcement and file a fraud report.\n4. Review all recent payment transactions for additional fraudulent activity.",
         "1. Implement callback verification for all large or unusual payments.\n2. Enforce dual authorisation for all payments above a defined threshold.\n3. Train Finance staff to recognise Business Email Compromise (BEC) tactics.\n4. Use out-of-band verification for changes to payee bank details.",
         "external_fraud", "payment-fraud,wire-fraud,bec,financial-crime"),

        ("Card Fraud / Skimming",
         "Fraudulent use of customer or company payment cards has been detected, resulting in unauthorised transactions or financial loss.",
         "Financial & Fraud", "fraud", "high", "Finance / Operations",
         "Card Management", "external",
         "1. Cancel affected cards immediately and issue replacements.\n2. Notify customers of the fraud and advise them to check statements.\n3. Report to card scheme (Visa/Mastercard) and acquiring bank.\n4. Inspect all card terminals and ATMs for skimming devices if applicable.",
         "1. Implement real-time transaction monitoring with fraud scoring.\n2. Migrate to chip-and-PIN/contactless for all card transactions.\n3. Inspect ATMs and card terminals regularly for tampering.\n4. Educate customers on secure card usage and reporting mechanisms.",
         "external_fraud", "card-fraud,skimming,payment-card,pci"),

        ("Financial Misstatement / Reporting Error",
         "A material error has been identified in financial statements, management accounts, or regulatory reports, requiring restatement or correction.",
         "Financial & Fraud", "process_failure", "high", "Finance / Compliance",
         "Financial Reporting", "process",
         "1. Notify CFO and Audit Committee immediately.\n2. Halt distribution of the erroneous report.\n3. Quantify the error and prepare a corrected version.\n4. Assess regulatory reporting obligations (e.g., mandatory restatement).",
         "1. Implement automated reconciliation and exception reporting.\n2. Enforce independent review of all financial reports before publication.\n3. Conduct a quarterly ledger review by internal audit.\n4. Maintain a clear financial close checklist with sign-off requirements.",
         "execution_delivery", "financial-reporting,misstatement,restatement,audit"),

        # ── Vendor & Third Party ───────────────────────────────────────────────
        ("Vendor Service Disruption",
         "A key vendor or service provider has experienced an outage or service degradation that is impacting your organisation's operations.",
         "Vendor & Third Party", "vendor_failure", "high", "Procurement / Operations",
         "Vendor Management", "external",
         "1. Activate alternative supplier or manual workaround procedures.\n2. Contact vendor account manager and escalate to their incident management team.\n3. Assess business impact and communicate to affected stakeholders.\n4. Document the disruption for vendor performance review.",
         "1. Qualify and maintain approved secondary/backup vendors for critical services.\n2. Include business continuity requirements in all vendor contracts.\n3. Conduct annual vendor risk assessments and business continuity testing.\n4. Monitor vendor SLA performance on a monthly basis.",
         "execution_delivery", "vendor,third-party,service-disruption,supplier"),

        ("Third Party Data Breach",
         "A vendor or data processor has experienced a data breach that includes your organisation's data or that of your customers.",
         "Vendor & Third Party", "vendor_failure", "critical", "Privacy / Legal",
         "Vendor Data Management", "external",
         "1. Contact the vendor immediately to obtain a full incident report.\n2. Notify DPO and assess notification obligations under data protection law.\n3. Terminate or restrict data access to the affected vendor.\n4. Notify affected customers if their personal data was involved.",
         "1. Include mandatory breach notification obligations in all data processor contracts.\n2. Conduct annual data processor due diligence and security audits.\n3. Minimise data shared with third parties to what is strictly necessary.\n4. Maintain a third-party data processing register.",
         "clients_products", "third-party,data-breach,vendor,data-processor"),

        ("Supplier Delivery Failure",
         "A supplier has failed to deliver goods, services, or materials on time, impacting production, customer commitments, or operations.",
         "Vendor & Third Party", "vendor_failure", "medium", "Operations / Procurement",
         "Supply Chain Management", "external",
         "1. Contact supplier urgently to establish cause and revised delivery date.\n2. Activate alternative suppliers or substitute goods where available.\n3. Notify affected customers or internal teams of the delay.\n4. Assess any penalty clauses in the supplier contract.",
         "1. Maintain a panel of pre-approved alternative suppliers for critical inputs.\n2. Hold safety stock levels for high-criticality materials.\n3. Monitor supplier lead times and flag at-risk deliveries proactively.\n4. Include delivery performance KPIs in supplier contracts.",
         "execution_delivery", "supply-chain,delivery,supplier,procurement"),

        ("Outsourced Process Failure",
         "A business process outsourced to a third party has failed or produced errors, impacting service quality, compliance, or financial outcomes.",
         "Vendor & Third Party", "vendor_failure", "high", "Operations / Compliance",
         "Outsourced Operations", "external",
         "1. Suspend the outsourced process pending investigation.\n2. Quantify impact on customers, finances, and compliance obligations.\n3. Invoke contractual escalation and remedy provisions.\n4. Take the process in-house temporarily if required.",
         "1. Define and monitor KPIs for all outsourced processes.\n2. Conduct regular governance meetings and quarterly business reviews with outsourcers.\n3. Maintain the ability to bring the process in-house within a defined timeframe.\n4. Include right-to-audit clauses in outsourcing contracts.",
         "execution_delivery", "outsourcing,bpo,third-party,process"),

        # ── Compliance & Regulatory ────────────────────────────────────────────
        ("Regulatory Reporting Failure",
         "A statutory or regulatory report has been filed late, incompletely, or with material errors, potentially triggering regulatory sanction.",
         "Compliance & Regulatory", "process_failure", "high", "Compliance / Finance",
         "Regulatory Reporting", "process",
         "1. Notify the regulator proactively before the deadline where possible.\n2. File the corrected or late report as soon as practicable.\n3. Prepare a written explanation for the regulator.\n4. Conduct root cause analysis and implement remediation.",
         "1. Maintain a regulatory reporting calendar with early-warning alerts.\n2. Assign a named owner and backup for each regulatory submission.\n3. Automate data extraction for recurring regulatory reports where possible.\n4. Conduct dry-run submissions one week before regulatory deadlines.",
         "execution_delivery", "regulatory-reporting,compliance,filing,regulator"),

        ("Licence / Permit Breach",
         "The organisation has operated outside the conditions of a regulatory licence, permit, or authorisation, creating regulatory and reputational risk.",
         "Compliance & Regulatory", "process_failure", "critical", "Compliance / Legal",
         "Licensing & Permits", "process",
         "1. Immediately cease the activity that breaches the licence conditions.\n2. Notify the board and legal counsel.\n3. Proactively report to the relevant regulator before they identify it.\n4. Prepare a remediation plan demonstrating how compliance will be restored.",
         "1. Maintain a register of all licences, permits, and authorisations with expiry dates.\n2. Conduct quarterly compliance reviews against licence conditions.\n3. Assign a named compliance officer responsible for each licence.\n4. Brief relevant staff on licence conditions and required controls.",
         "clients_products", "licence,permit,regulatory,authorisation"),

        ("Anti-Money Laundering (AML) Alert",
         "A transaction or customer activity pattern has triggered an AML alert indicating potential money laundering, requiring investigation and possible regulatory reporting.",
         "Compliance & Regulatory", "fraud", "critical", "Compliance / MLRO",
         "AML Monitoring", "process",
         "1. Place an immediate hold on the flagged account or transaction.\n2. Escalate to the Money Laundering Reporting Officer (MLRO) within 24 hours.\n3. Conduct an Enhanced Due Diligence (EDD) review of the customer.\n4. If suspicion is confirmed, file a Suspicious Activity Report (SAR) with the Financial Intelligence Unit.",
         "1. Implement an automated transaction monitoring system with risk-based rules.\n2. Ensure all customer due diligence (CDD/KYC) files are current and complete.\n3. Conduct annual AML training for all relevant staff.\n4. Review and update AML risk appetite and monitoring rules annually.",
         "clients_products", "aml,money-laundering,compliance,sar,kyc"),
    ]
    try:
        existing_tmpl = conn.execute(
            "SELECT COUNT(*) FROM orm_event_templates"
        ).fetchone()[0]
        if existing_tmpl == 0:
            for (title, description, category, event_type, severity, department,
                 process_affected, rcc, corrective, preventive, basel, tags) in _ORM_EVENT_TEMPLATES:
                conn.execute(
                    "INSERT INTO orm_event_templates "
                    "(title, description, category, event_type, severity, department, "
                    "process_affected, root_cause_category, corrective_action, preventive_action, "
                    "basel_category, tags, is_active) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1)",
                    (title, description, category, event_type, severity, department,
                     process_affected, rcc, corrective, preventive, basel, tags),
                )
            conn.commit()
    except Exception:
        pass

    # ── Governance Graph (Tier 1 T1.1): seed root org entities ──────────────
    # Idempotent per-table: only seed if the table is empty.
    # Provides a valid starting graph so every scoped entity has something to
    # reference, and downstream tiers (T1.2 controls, T2 advisories) can rely
    # on these anchors existing.
    try:
        bu_root_id = None
        if conn.execute("SELECT COUNT(*) FROM business_units").fetchone()[0] == 0:
            bu_root_id = insert_returning_id(
                conn,
                "INSERT INTO business_units (name, code, description, parent_id, is_active) "
                "VALUES (%s, %s, %s, NULL, 1)",
                ("Company", "ROOT", "Root business unit — represents the whole organisation. "
                 "Sub-units (SBUs, subsidiaries, divisions) hang off this node."),
            )
        else:
            row = conn.execute(
                "SELECT id FROM business_units WHERE parent_id IS NULL ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if row:
                bu_root_id = row[0]

        if conn.execute("SELECT COUNT(*) FROM departments").fetchone()[0] == 0:
            conn.execute(
                "INSERT INTO departments (name, code, description, business_unit_id, is_active) "
                "VALUES (%s, %s, %s, %s, 1)",
                ("General", "GEN",
                 "Default department for entities not yet assigned to a specific team.",
                 bu_root_id),
            )

        if conn.execute("SELECT COUNT(*) FROM business_processes").fetchone()[0] == 0:
            conn.execute(
                "INSERT INTO business_processes "
                "(name, code, description, business_unit_id, criticality, is_active) "
                "VALUES (%s, %s, %s, %s, %s, 1)",
                ("Unassigned", "UNASSIGNED",
                 "Placeholder process — assign existing risks/incidents/audits here until "
                 "the real process catalogue is defined.",
                 bu_root_id, "medium"),
            )

        if conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 0:
            conn.execute(
                "INSERT INTO applications "
                "(name, description, application_type, hosting, business_unit_id, criticality, is_active) "
                "VALUES (%s, %s, %s, %s, %s, %s, 1)",
                ("Manual Process", "Non-application entry — for controls, risks, and "
                 "processes that are executed manually without a supporting system.",
                 "manual", "n/a", bu_root_id, "low"),
            )

        if conn.execute("SELECT COUNT(*) FROM data_assets").fetchone()[0] == 0:
            conn.execute(
                "INSERT INTO data_assets "
                "(name, description, category, classification, business_unit_id, is_active) "
                "VALUES (%s, %s, %s, %s, %s, 1)",
                ("General Business Data", "Default data asset for entities not yet mapped to a "
                 "specific data category. Update classification and PII/PHI flags per real asset.",
                 "operational", "internal", bu_root_id),
            )
        conn.commit()

        # ── Backfill audit_log.org_id from the acting user (idempotent) ───────
        # GRID's log_activity() historically inserted without org_id; those rows
        # are invisible to org users under RLS. After the first run this UPDATE
        # matches zero rows.
        try:
            conn.execute(
                "UPDATE audit_log SET org_id = ("
                "SELECT u.org_id FROM users u WHERE u.id = audit_log.user_id) "
                "WHERE audit_log.org_id IS NULL AND audit_log.user_id IS NOT NULL"
            )
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass

        # ── Backfill webhooks.org_id from the creating admin (idempotent) ─────
        # org_id was added to webhooks after the table existed in production;
        # any row created before that migration ran has org_id=NULL. Without
        # this, dispatch_event()'s org_id filter would silently stop
        # delivering events to those legacy webhooks forever. After the
        # first run this UPDATE matches zero rows.
        try:
            conn.execute(
                "UPDATE webhooks SET org_id = ("
                "SELECT u.org_id FROM users u WHERE u.id = webhooks.created_by) "
                "WHERE webhooks.org_id IS NULL AND webhooks.created_by IS NOT NULL"
            )
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass


def _ensure_pg_link_dedup_index(conn) -> None:
    """cross_module_links is one row per edge. The unique index behind that, and behind every ON CONFLICT DO
    NOTHING on the table, was created only by the SQLite path (_POST_MIGRATION_INDEXES), so PostgreSQL stored an
    edge as many times as it was linked. Collapse the exact duplicates that exist (keeping the oldest row of each
    edge), then enforce the index. Runs in the public schema and in every tenant schema, and is skipped once the
    index is there."""
    import logging as _log
    log = _log.getLogger("oneforall.migrations")
    try:
        if conn.execute(
            "SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() AND indexname = 'idx_xlinks_dedup_uq'"
        ).fetchone():
            return
        removed = conn.execute(
            "DELETE FROM cross_module_links a USING cross_module_links b WHERE a.id > b.id "
            "AND a.source_module = b.source_module AND a.source_type = b.source_type AND a.source_id = b.source_id "
            "AND a.target_module = b.target_module AND a.target_type = b.target_type AND a.target_id = b.target_id "
            "AND a.relationship = b.relationship"
        ).rowcount
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_xlinks_dedup_uq ON cross_module_links("
            "source_module, source_type, source_id, target_module, target_type, target_id, relationship)"
        )
        conn.commit()
        if removed:
            log.warning("Collapsed %d duplicate cross_module_links rows (kept the oldest of each edge)", removed)
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        log.warning("Could not enforce one row per cross-module link (duplicates remain possible): %s", exc)


# Every column that holds a canonical_vendors.id. The first three are foreign keys, so a duplicate that any of them
# still names cannot be deleted. applications.vendor_id has no foreign key: only this list keeps it from pointing at a
# vanished row. tests/test_postgres_init.py fails when a foreign key into canonical_vendors is missing from here.
_CANONICAL_VENDOR_REFS = (
    ("sentinel_vendors", "canonical_id"),
    ("grid_vendors", "canonical_id"),
    ("bcm_vendors", "canonical_id"),
    ("applications", "vendor_id"),
)
# The descriptive columns a merge can fill. risk_level and status always hold a value (they default), so the kept
# row's stay.
_CANONICAL_VENDOR_FILL = ("contact_name", "contact_email", "website", "country", "services", "notes")


def _ensure_pg_canonical_vendor_name_index(conn) -> None:
    """canonical_vendors is one row per company: core.vendor_link.ensure_canonical finds a name by lower(trim(name))
    and, when two creates race, relies on the unique index on that expression to reject the loser. That index was
    created only by the SQLite path (_POST_MIGRATION_INDEXES), so PostgreSQL could hold two rows for one company.
    Unlike cross_module_links the duplicates cannot just be deleted, vendor records and applications point at them.
    For each name the oldest row is kept, everything that named a duplicate is repointed to it, a descriptive field
    only a duplicate had is carried over, and then the duplicates go and the index is created, all in one
    transaction. Runs in the public schema and in every tenant schema, and is skipped once the index is there."""
    import logging as _log
    log = _log.getLogger("oneforall.migrations")
    # (duplicate id, id of the oldest row of that name) for every row that is not the oldest of its name
    pairs = (
        "(SELECT d.id AS dup_id, k.keep_id FROM canonical_vendors d "
        "JOIN (SELECT lower(trim(name)) AS norm, min(id) AS keep_id FROM canonical_vendors GROUP BY 1) k "
        "ON k.norm = lower(trim(d.name)) AND d.id <> k.keep_id)"
    )
    try:
        if conn.execute(
            "SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() AND indexname = 'idx_canonical_vendors_name_uq'"
        ).fetchone():
            return
        for table, column in _CANONICAL_VENDOR_REFS:
            conn.execute(f"UPDATE {table} SET {column} = p.keep_id FROM {pairs} p WHERE {table}.{column} = p.dup_id")
        # The oldest duplicate that has a value fills a NULL or empty field of the kept row; the kept row's own wins.
        conn.execute(
            "UPDATE canonical_vendors k SET "
            + ", ".join(f"{c} = COALESCE(NULLIF(k.{c}, ''), s.{c}, k.{c})" for c in _CANONICAL_VENDOR_FILL)
            + " FROM (SELECT p.keep_id, "
            + ", ".join(f"(array_agg(c.{c} ORDER BY c.id) FILTER (WHERE c.{c} <> ''))[1] AS {c}"
                        for c in _CANONICAL_VENDOR_FILL)
            + f" FROM {pairs} p JOIN canonical_vendors c ON c.id = p.dup_id GROUP BY p.keep_id) s WHERE k.id = s.keep_id"
        )
        merged = conn.execute(f"DELETE FROM canonical_vendors WHERE id IN (SELECT dup_id FROM {pairs} p)").rowcount
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_canonical_vendors_name_uq ON canonical_vendors(lower(trim(name)))"
        )
        conn.commit()
        if merged:
            log.warning("Merged %d duplicate canonical_vendors rows into the oldest row of each name", merged)
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        log.warning("Could not enforce one canonical vendor per name (duplicates remain possible): %s", exc)


def _run_pg_alters(conn) -> None:
    """PG equivalent of _run_sqlite_alters: adds schema-evolution columns using ADD COLUMN IF NOT EXISTS."""
    for table, column, definition in _COLUMN_MIGRATIONS:
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {definition}")
        except Exception:
            pass
    _backfill_grid_first_signed_at(conn)
    try:
        _ensure_grid_assignment_active_control(conn)
        from modules.governance.dpia_controls import quarantine_legacy_guesses
        quarantine_legacy_guesses(conn)
        conn.execute("SELECT control_review_json FROM bcm_plan_activations LIMIT 0")
        conn.execute("SELECT source_bytes,source_evidence_id FROM aria_document_register_batches LIMIT 0")
    except Exception as exc:
        raise RequiredTenantMigrationError("GRID reservation or DPIA link quarantine failed") from exc
    conn.execute("UPDATE sentinel_aiia SET ever_approved=1 WHERE status='approved' AND ever_approved=0")
    # A group grant may now be for figures as well as documents (plan 21). The check was created with two values.
    try:
        conn.execute("ALTER TABLE public.group_view_grants DROP CONSTRAINT IF EXISTS group_view_grants_capability_check")
        conn.execute("ALTER TABLE public.group_view_grants ADD CONSTRAINT group_view_grants_capability_check "
                     "CHECK(capability IN ('document.view','document.download','figure.view','issue.view'))")
        conn.commit()
    except Exception:
        conn.rollback()
    conn.execute(
        "UPDATE workflow_instances SET org_id=(SELECT org_id FROM users WHERE id=started_by) "
        "WHERE org_id IS NULL AND started_by IS NOT NULL"
    )
    try:
        _backfill_board_pack_business_units(conn)
    except Exception:
        pass
    _backfill_owner_units(conn)
    _backfill_evidence_owner(conn)
    _backfill_grid_audit_team(conn)
    _backfill_grid_nc_refs(conn)
    conn.commit()
    # PLAN-35: correctness constraints on version-keyed evidence columns that
    # were just added above. _run_sqlite_alters' _POST_MIGRATION_INDEXES has
    # no PG equivalent runner, so these two are duplicated verbatim here to
    # actually reach production Postgres — keep both copies in sync.
    for idx_sql in (
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_evidence_items_policy_version ON evidence_items(aria_policy_version_id) WHERE aria_policy_version_id IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_grid_evidence_control_version ON grid_evidence_files(control_id, aria_policy_version_id) WHERE aria_policy_version_id IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_grid_nc_ref ON grid_non_conformances(audit_id, ref_no) WHERE ref_no IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_events_dedup_key ON events(dedup_key) WHERE dedup_key IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_notifications_event_user ON notifications(source_event_id, user_id) WHERE source_event_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_aiia_application ON sentinel_aiia(application_id)",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_intake_source ON ai_use_intake_requests(source_key, source_fingerprint) WHERE source_key IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_profile_external_ref ON ai_use_profiles(lower(external_ref)) WHERE external_ref IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_task_board_source_event ON task_board(source_event_id) WHERE source_event_id IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_task_board_reminder_key ON task_board(reminder_key) WHERE reminder_key IS NOT NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_workflow_instances_defn_event ON workflow_instances(definition_id, source_event_id) WHERE source_event_id IS NOT NULL",
        "CREATE INDEX IF NOT EXISTS idx_erm_board_packs_bu ON erm_board_packs(business_unit_id)",
        # PLAN-36 T03: erm_risk_library title uniqueness, scoped instead of
        # global -- see the matching comment in _run_sqlite_alters above.
        "DROP INDEX IF EXISTS idx_erm_library_title",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_erm_library_title_global ON erm_risk_library(title) WHERE org_id IS NULL",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_erm_library_title_org ON erm_risk_library(org_id, title) WHERE org_id IS NOT NULL",
    ):
        try:
            conn.execute(idx_sql)
        except Exception:
            pass
    conn.commit()
    _ensure_pg_link_dedup_index(conn)
    _ensure_pg_canonical_vendor_name_index(conn)

    # PLAN-35 acceptance fix: restore and validate every policy-version FK.
    # This includes the three draft FKs deliberately stripped by
    # _break_pg_fk_cycle and three projection-column FKs that a partial
    # migration can lose. Never suppress failures here: starting with a
    # schema that claims to support the workflow but lacks referential
    # integrity is worse than a loud, actionable startup failure.
    try:
        _ensure_pg_policy_fks(conn)
        conn.commit()
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        raise RuntimeError(
            "Required ARIA policy workflow foreign keys could not be ensured"
        ) from exc


def _run_pg_fk_cascades(conn) -> None:
    """PostgreSQL: ensure critical FK constraints have correct ON DELETE behaviour.

    Inline REFERENCES in CREATE TABLE get auto-named constraints. This function
    finds them via information_schema, drops them, and re-adds with the correct
    ON DELETE rule. Safe to call multiple times - skips if rule already correct.
    """
    _FK_FIXES = [
        # Child rows that cannot exist without their parent
        ("workflow_actions",    "instance_id",       "workflow_instances",   "id", "CASCADE"),
        ("report_runs",         "definition_id",      "report_definitions",   "id", "CASCADE"),
        ("webhook_logs",        "webhook_id",         "webhooks",             "id", "CASCADE"),
        ("sla_instances",       "definition_id",      "sla_definitions",      "id", "CASCADE"),
        ("grid_controls",       "audit_id",           "grid_audits",          "id", "CASCADE"),
        ("grid_evidence_items", "control_id",         "grid_controls",        "id", "CASCADE"),
        ("grid_evidence_files", "evidence_item_id",   "grid_evidence_items",  "id", "CASCADE"),
        ("grid_evidence_files", "control_id",         "grid_controls",        "id", "CASCADE"),
        ("aria_controls",       "framework_id",       "aria_frameworks",      "id", "CASCADE"),
        # User-owned records: remove when user is deleted
        ("user_preferences",    "user_id",            "users",                "id", "CASCADE"),
        ("api_keys",            "user_id",            "users",                "id", "CASCADE"),
        # Audit trail references: nullify (don't delete) when user is removed
        ("audit_log",           "user_id",            "users",                "id", "SET NULL"),
        ("task_board",          "assigned_to",        "users",                "id", "SET NULL"),
        ("task_board",          "created_by",         "users",                "id", "SET NULL"),
        ("workflow_instances",  "started_by",         "users",                "id", "SET NULL"),
        ("workflow_actions",    "assigned_to",        "users",                "id", "SET NULL"),
        ("calendar_events",     "assigned_to",        "users",                "id", "SET NULL"),
        ("calendar_events",     "created_by",         "users",                "id", "SET NULL"),
        ("email_reminders",     "recipient_id",       "users",                "id", "SET NULL"),
        ("email_reminders",     "created_by",         "users",                "id", "SET NULL"),
        ("risk_register",       "owner_id",           "users",                "id", "SET NULL"),
        ("risk_register",       "created_by",         "users",                "id", "SET NULL"),
    ]
    import logging as _log
    _logger = _log.getLogger("oneforall.migrations")
    for table, col, ref_table, ref_col, action in _FK_FIXES:
        try:
            rows = conn.execute("""
                SELECT tc.constraint_name, rc.delete_rule
                FROM information_schema.table_constraints tc
                JOIN information_schema.key_column_usage kcu
                    ON tc.constraint_name = kcu.constraint_name
                    AND tc.table_schema = kcu.table_schema
                JOIN information_schema.referential_constraints rc
                    ON tc.constraint_name = rc.constraint_name
                    AND tc.table_schema = rc.constraint_schema
                WHERE tc.constraint_type = 'FOREIGN KEY'
                    AND tc.table_name = %s
                    AND kcu.column_name = %s
                    AND tc.table_schema = current_schema()
            """, (table, col)).fetchall()
            for row in rows:
                cname, current_rule = row["constraint_name"], row["delete_rule"]
                expected = action.replace(" ", "_")
                if current_rule == expected:
                    continue
                conn.execute(f'ALTER TABLE "{table}" DROP CONSTRAINT IF EXISTS "{cname}"')
                conn.execute(
                    f'ALTER TABLE "{table}" ADD FOREIGN KEY ({col}) '
                    f'REFERENCES "{ref_table}"({ref_col}) ON DELETE {action}'
                )
            conn.commit()
        except Exception as exc:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            _logger.warning("FK cascade fix skipped for %s.%s: %s", table, col, exc)


def _apply_tenant_schema_ddl(conn) -> None:
    """Create/upgrade every module table + column and seed baseline data in
    whatever tenant schema the connection's search_path currently points at.

    Fully idempotent. Assumes search_path is already set to the target tenant
    schema (plus public). Shared by provision_tenant_schema (new tenants) and
    _migrate_all_tenant_schemas (bring already-provisioned tenants current), so
    both paths apply exactly the same canonical structure.
    """
    conn.executescript(_PLATFORM_TABLES_PG)
    conn.executescript(_ARIA_TABLES_PG)
    conn.executescript(_GRID_TABLES_PG)
    conn.executescript(_BCM_TABLES_PG)
    conn.executescript(_SENTINEL_TABLES_PG)
    conn.executescript(_ERM_ORM_TABLES_PG)
    conn.commit()
    # Column migrations (idempotent — ADD COLUMN IF NOT EXISTS).
    _run_pg_alters(conn)
    _run_pg_fk_cascades(conn)
    # Baseline reference data (frameworks, regulations, etc.) — count-gated.
    _seed_baseline_data(conn)
    conn.commit()


_ARIA_POLICY_WORKFLOW_TABLES = (
    "aria_policy_drafts", "aria_policy_versions", "aria_document_approvals",
    "aria_document_number_sequence", "aria_policy_publication_jobs",
)
_ARIA_POLICY_WORKFLOW_COLUMNS = (
    ("aria_documents", "current_policy_version_id"),
    ("aria_documents", "policy_workflow_managed"),
    ("aria_doc_templates", "is_active"),
    ("evidence_items", "aria_policy_version_id"),
    ("grid_evidence_files", "aria_policy_version_id"),
)


def _pg_policy_fk_rows(conn, table: str, column: str):
    """Return current-schema foreign keys attached to one source column."""
    return conn.execute(
        "SELECT tc.constraint_name, kcu.column_name, "
        "ccu.table_schema AS referenced_schema, "
        "ccu.table_name AS referenced_table, "
        "ccu.column_name AS referenced_column "
        "FROM information_schema.table_constraints tc "
        "JOIN information_schema.key_column_usage kcu "
        "ON tc.constraint_catalog=kcu.constraint_catalog "
        "AND tc.constraint_schema=kcu.constraint_schema "
        "AND tc.constraint_name=kcu.constraint_name "
        "AND tc.table_schema=kcu.table_schema "
        "AND tc.table_name=kcu.table_name "
        "JOIN information_schema.constraint_column_usage ccu "
        "ON tc.constraint_catalog=ccu.constraint_catalog "
        "AND tc.constraint_schema=ccu.constraint_schema "
        "AND tc.constraint_name=ccu.constraint_name "
        "WHERE tc.constraint_type='FOREIGN KEY' "
        "AND tc.table_schema=current_schema() "
        "AND tc.table_name=%s AND kcu.column_name=%s",
        (table, column),
    ).fetchall()


def _pg_policy_fk_is_valid(conn, spec, current_schema: "str | None" = None) -> bool:
    _, table, column, ref_table, ref_column = spec
    if current_schema is None:
        current_schema = conn.execute(
            "SELECT current_schema() AS schema_name"
        ).fetchone()["schema_name"]
    rows = _pg_policy_fk_rows(conn, table, column)
    return bool(rows) and all(
        row["referenced_schema"] == current_schema
        and row["referenced_table"] == ref_table
        and row["referenced_column"] == ref_column
        for row in rows
    )


def _ensure_pg_policy_fks(conn) -> None:
    """Create missing required policy FKs and reject conflicting shapes.

    A correct existing FK may have a PostgreSQL-generated name, so identity is
    validated by source column and same-schema target rather than name alone.
    The declared name is used when this repair path creates the constraint.
    """
    current_schema = conn.execute(
        "SELECT current_schema() AS schema_name"
    ).fetchone()["schema_name"]
    for cname, table, column, ref_table, ref_column in _ARIA_POLICY_REQUIRED_FKS:
        rows = _pg_policy_fk_rows(conn, table, column)
        correct = [
            row for row in rows
            if row["referenced_schema"] == current_schema
            and row["referenced_table"] == ref_table
            and row["referenced_column"] == ref_column
        ]
        conflicting = [
            row for row in rows
            if row["referenced_schema"] != current_schema
            or row["referenced_table"] != ref_table
            or row["referenced_column"] != ref_column
        ]
        if conflicting:
            raise RuntimeError(
                f"Conflicting foreign key exists on {table}.{column}"
            )
        if correct:
            continue
        conn.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {cname} "
            f"FOREIGN KEY ({column}) REFERENCES {ref_table}({ref_column})"
        )

    missing = [
        spec[0] for spec in _ARIA_POLICY_REQUIRED_FKS
        if not _pg_policy_fk_is_valid(conn, spec, current_schema)
    ]
    if missing:
        raise RuntimeError(
            "Required policy foreign keys are still missing: " + ", ".join(missing)
        )


def aria_policy_workflow_schema_ready(conn) -> tuple[bool, list[str]]:
    """PLAN-35 T01: verify every required relation exists in THIS
    connection's current schema specifically, not merely somewhere on a
    PostgreSQL search_path (e.g. found only in 'public' while the intended
    tenant schema is missing it). Returns (ready, missing) where missing
    names each absent table/column. Read-only; safe to call on every
    request path that is about to enable authoring for a tenant."""
    missing: list[str] = []
    is_pg = settings.is_postgres()

    for table in _ARIA_POLICY_WORKFLOW_TABLES:
        if is_pg:
            row = conn.execute(
                "SELECT COUNT(*) FROM pg_tables "
                "WHERE schemaname = current_schema() AND tablename = %s",
                (table,),
            ).fetchone()
            found = bool(row and row[0])
        else:
            row = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name = %s",
                (table,),
            ).fetchone()
            found = bool(row and row[0])
        if not found:
            missing.append(f"table:{table}")

    for table, column in _ARIA_POLICY_WORKFLOW_COLUMNS:
        try:
            conn.execute(f"SELECT {column} FROM {table} LIMIT 0")
        except Exception:
            missing.append(f"column:{table}.{column}")

    if is_pg:
        for spec in _ARIA_POLICY_REQUIRED_FKS:
            if not _pg_policy_fk_is_valid(conn, spec):
                missing.append(f"constraint:{spec[0]}")

    return (len(missing) == 0, missing)


def provision_tenant_schema(slug: str) -> None:
    """Create a new tenant schema with all module tables and baseline seed data.

    Only runs on PostgreSQL. Safe to call multiple times (CREATE IF NOT EXISTS).
    slug='public' is the default org and maps to the existing public schema;
    no schema creation is needed for it.
    """
    if not settings.is_postgres():
        return
    if slug == "public":
        return

    safe = re.sub(r"[^a-z0-9_]", "", slug.lower())
    schema_name = f"tenant_{safe}"

    # Use a raw pool connection so we can control search_path manually.
    pool = _get_pg_pool()
    pg_conn = pool.getconn()
    wrapper = _PgConnWrapper(pg_conn)
    if not wrapper._is_alive():
        pool.putconn(pg_conn, close=True)
        pg_conn = pool.getconn()
        wrapper = _PgConnWrapper(pg_conn)
    pg_conn.autocommit = False
    conn = wrapper
    try:
        # Provisioning needs full access to public schema tables (users, licenses).
        wrapper.set_rls_bypass()
        from psycopg2 import sql as psql
        pg_conn.cursor().execute(psql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(psql.Identifier(schema_name)))
        conn.commit()
        pg_conn.cursor().execute(psql.SQL("SET search_path TO {}, public").format(psql.Identifier(schema_name)))
        _apply_tenant_schema_ddl(conn)
    finally:
        # close() resets search_path and every app.* setting before the pool sees the connection again.
        wrapper.close()


def _migrate_all_tenant_schemas() -> None:
    """Replay the idempotent tenant-schema DDL against every existing
    tenant_* schema, so forward migrations (tables/columns added to the
    canonical definitions over time) reach already-provisioned tenants and
    not just public.

    Historically new tables and _COLUMN_MIGRATIONS were applied to public in
    init_db() but never replayed against existing tenant schemas, leaving them
    behind (PLAN-31 recon found the tenant schemas ~45 tables short of public).
    This makes the app self-heal that drift on startup. Fully idempotent
    (CREATE TABLE IF NOT EXISTS / ADD COLUMN IF NOT EXISTS / count-gated
    seeds). Defensive: a failure on one tenant schema is logged and skipped so
    it can never block startup.
    """
    if not settings.is_postgres():
        return
    from psycopg2 import sql as psql
    import logging as _logging
    log = _logging.getLogger(__name__)
    pool = _get_pg_pool()
    pg_conn = pool.getconn()
    wrapper = _PgConnWrapper(pg_conn)
    if not wrapper._is_alive():
        pool.putconn(pg_conn, close=True)
        pg_conn = pool.getconn()
        wrapper = _PgConnWrapper(pg_conn)
    pg_conn.autocommit = False
    conn = wrapper
    try:
        wrapper.set_rls_bypass()
        cur = pg_conn.cursor()
        cur.execute(
            "SELECT schema_name FROM information_schema.schemata "
            "WHERE schema_name LIKE 'tenant_%%' ORDER BY schema_name"
        )
        schemas = [r[0] for r in cur.fetchall()]
        for schema_name in schemas:
            try:
                pg_conn.cursor().execute(
                    psql.SQL("SET search_path TO {}, public").format(
                        psql.Identifier(schema_name))
                )
                _apply_tenant_schema_ddl(conn)
                log.info("Tenant schema %s brought up to current structure.", schema_name)
            except Exception as exc:
                try:
                    conn.rollback()
                except Exception:
                    pass
                if isinstance(exc, RequiredTenantMigrationError):
                    raise
                log.warning("Could not migrate tenant schema %s (skipped): %s",
                            schema_name, exc)
    finally:
        # close() resets search_path and every app.* setting before the pool sees the connection again.
        wrapper.close()


def init_db():
    """Create all tables if they don't exist, then run migrations and seed data."""
    _ensure_dir()
    conn = get_db_bypass_rls()
    try:
        if settings.is_postgres():
            conn.executescript(_SHARED_TABLES_PG)
            conn.executescript(_ARIA_TABLES_PG)
            conn.executescript(_GRID_TABLES_PG)
            conn.executescript(_BCM_TABLES_PG)
            conn.executescript(_SENTINEL_TABLES_PG)
            conn.executescript(_ERM_ORM_TABLES_PG)
        else:
            conn.executescript(_SHARED_TABLES)
            conn.executescript(_ARIA_TABLES)
            conn.executescript(_GRID_TABLES)
            conn.executescript(_BCM_TABLES)
            conn.executescript(_SENTINEL_TABLES)
            conn.executescript(_ERM_ORM_TABLES)
        conn.commit()
        if settings.is_postgres():
            _run_pg_alters(conn)
            _run_pg_fk_cascades(conn)
        else:
            _run_sqlite_alters(conn)
        _seed_baseline_data(conn)
        _backfill_legacy_seeded_admin(conn)
        _backfill_evidence_org_id(conn)
        conn.commit()
        if settings.is_postgres():
            from core.rls import apply_rls_policies
            apply_rls_policies(conn)
    finally:
        conn.close()
    # Self-heal historical migration drift: replay the idempotent tenant DDL
    # against every existing tenant schema so they carry the same tables and
    # columns as public. Runs on its own pooled connection; wrapped so it can
    # never block app startup.
    if settings.is_postgres():
        try:
            _migrate_all_tenant_schemas()
        except Exception as exc:
            import logging as _logging
            _logging.getLogger(__name__).warning(
                "Tenant schema migration pass failed (non-fatal): %s", exc)
