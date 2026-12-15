"""
Pytest fixtures for the Renfield backend tests.

Provides:
- A REAL Postgres test database (see the note at `RENFIELD_TEST_PG_URL` below).
  This docstring claimed an in-memory sqlite database until 2026-10-30, which
  had not been true since the harness was rebuilt -- and it contradicted the
  rule stated 100 lines further down in this same file.
- Mock services for external dependencies
- A FastAPI TestClient for the API tests
- Async support
"""

import os as _os

# ============================================================================
# No real external service from a test (#1577)
# ============================================================================
# The suite runs inside the dev stack's backend container and inherits its
# environment. Measured 2026-11-19 (every outbound httpx request recorded per
# test): with PAPERLESS_API_URL/_TOKEN inherited, six upload tests polled a REAL
# Paperless for a made-up task id until the 30 s deadline (~185 s of the run),
# and the folder-ingest tests searched its documents; the docling chunker
# re-checked its tokenizer on huggingface.co 58 times.
# Removed HERE, before `utils.config` is imported below, because `settings`
# reads the environment once. A test that needs Paperless sets its own fake URL
# (monkeypatch), as the Paperless tests already do. The dev stack ALSO mounts
# the token as a secret file, which `settings` reads -- it stays, but every
# reader needs the URL as well (folder_ingest_paperless, chat_upload_tool).
for _var in ("PAPERLESS_API_URL", "PAPERLESS_API_TOKEN"):
    _os.environ.pop(_var, None)
# The tokenizer is in the container's cache; offline mode reads it from there.
# setdefault: a run that deliberately wants the hub can still say so.
_os.environ.setdefault("HF_HUB_OFFLINE", "1")

import re as _re
from collections.abc import AsyncGenerator
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text as _sa_text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# The sqlite compatibility shims that used to live here (TSVECTOR→TEXT,
# BigInteger→INTEGER, a Python `to_tsvector` UDF) are GONE: the test
# database is real Postgres, so the production column types compile as
# themselves and the real functions run.
# Renfield Imports
from models.database import (
    DEFAULT_CAPABILITIES,
    DEVICE_TYPE_SATELLITE,
    DEVICE_TYPE_WEB_BROWSER,
    Base,
    Conversation,
    Document,
    KnowledgeBase,
    Message,
    Role,
    Room,
    RoomDevice,
    Speaker,
    User,
)

# ============================================================================
# Rate-limit isolation
# ============================================================================

# slowapi keeps an in-memory counter keyed by client IP across the test
# session. A long suite that includes many @limiter.limit(...)-decorated
# routes (skills/, tool-health/, trajectories/, ...) accumulates past the
# admin/chat limits and starts returning 429 in tests that were previously
# under-budget. Reset between each test so per-test assertions stay
# deterministic regardless of execution order.
@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    try:
        from services.api_rate_limiter import limiter
    except ImportError:
        yield
        return
    try:
        limiter.reset()
    except Exception:
        pass
    yield
    try:
        limiter.reset()
    except Exception:
        pass


# ============================================================================
# Redis client isolation
# ============================================================================

# The backend caches its async Redis clients per PROCESS (services.redis_client
# ._client, used by login_lockout/task_queue/...; TokenBlacklist._redis). In
# production that is one client on one event loop for the process lifetime. The
# suite, however, runs every test on a FRESH function-scoped loop, so a client
# built in test A's loop carries a pooled connection bound to a loop that is
# already closed by the time test B borrows it — the command raises "Event loop
# is closed". That surfaces as an unrelated-looking failure wherever a Redis
# error is handled rather than raised: get_current_user's blacklist check fails
# CLOSED and returns 401, so an authenticated request in test B gets rejected
# purely because test A opened the connection.
#
# Drop the cached clients around every test so each one builds its own on the
# loop it actually runs on. Teardown is best-effort: a test may have swapped in
# a fake, and closing a client whose loop is gone is itself allowed to fail.
@pytest.fixture(autouse=True)
def _reset_shared_redis_clients():
    def _drop():
        try:
            from services import redis_client as _rc
        except ImportError:
            pass
        else:
            _rc._client = None
        # (TokenBlacklist now delegates to the shared services.redis_client
        # pool — resetting _rc._client above covers it.)

    _drop()
    yield
    _drop()


# A paired instance may change its name once per interval; the record of "this
# pairing just renamed" lives in Redis in production. Every test gets a record
# of its own in memory -- otherwise a rename in one test would block the rename
# in the next, and the build box's Redis would hold test pairing ids.
@pytest.fixture(autouse=True)
def _own_rename_claims():
    try:
        from services import federation_instance_name as _fin
    except ImportError:
        yield
        return
    _fin.set_rename_claims_for_tests(_fin.MemoryRenameClaims())
    yield
    _fin.set_rename_claims_for_tests(None)


# The federation endpoint guard resolves a peer's host name before a request
# goes out. No test may depend on what the build box's resolver happens to
# answer (it answers `*.test` with a LAN address): unless a test pins the
# resolution itself, every name is DEFINITELY unknown (`EAI_NONAME`) -- the one
# resolution failure the guard lets pass.
@pytest.fixture(autouse=True)
def _endpoint_guard_resolves_nothing(monkeypatch):
    try:
        from services import federation_endpoint_guard as _guard
    except ImportError:
        yield
        return

    import socket

    def _unresolvable(host: str) -> list[str]:
        raise socket.gaierror(socket.EAI_NONAME, "name resolution is pinned off in tests")

    monkeypatch.setattr(_guard, "_resolve", _unresolvable)
    yield


# ============================================================================
# Database Fixtures
# ============================================================================

# The test database is REAL POSTGRES, never sqlite.
#
# A sqlite harness forces dialect fallbacks into production code — the circle
# filter is Postgres SQL (`::text` / `::int` casts), the branching walk is a
# recursive CTE, `search_vector` is a GENERATED column — and a fallback is
# untested branch code that hides the behaviour that actually ships. A green
# run against sqlite proves the wrong system. A Postgres test database is cheap
# and equals production.
#
# `RENFIELD_TEST_PG_URL` points at it (on the build box: the dedicated
# `renfield_test` database, NEVER a live one). Without it the database fixtures
# skip rather than quietly fall back to sqlite.


def _point_this_xdist_worker_at_its_own_database() -> None:
    """Under pytest-xdist, give THIS worker its own database (#1577).

    Every worker is a process of its own that builds the schema and empties
    tables between tests -- two workers on one database would pull the tables
    out from under each other (the run lock below would stop the second one,
    with a misleading message). `bin/throwaway_test_db.py --workers N` creates
    `<base>_gw0 .. <base>_gw<N-1>` and names `<base>` in
    RENFIELD_TEST_DB_PER_WORKER; the worker sets its URL HERE, at import,
    before any test or module reads RENFIELD_TEST_PG_URL (two dozen files read
    it directly). The URL is BUILT from that base, never derived from the
    current URL: this module is imported a second time as
    `tests.backend.conftest`, and a suffix may itself end in `_gw1`.
    A worker without that promise stops instead of sharing a database.
    """
    worker = _os.environ.get("PYTEST_XDIST_WORKER")
    if not worker:
        return
    base_name = _os.environ.get("RENFIELD_TEST_DB_PER_WORKER", "")
    if not _TEST_DB_NAME_RE.fullmatch(base_name) or base_name == "renfield_test":
        pytest.exit(
            "pytest-xdist needs a database per worker: run through "
            "bin/run-backend-tests.sh with RENFIELD_TEST_DB_SUFFIX and "
            "RENFIELD_TEST_WORKERS set.",
            returncode=1,
        )
    if not _re.fullmatch(r"gw[0-9]{1,2}", worker):
        pytest.exit(f"unexpected xdist worker id {worker!r}", returncode=1)
    from sqlalchemy.engine import make_url

    url = make_url(_os.environ["RENFIELD_TEST_PG_URL"])
    _os.environ["RENFIELD_TEST_PG_URL"] = url.set(
        database=f"{base_name}_{worker}"
    ).render_as_string(hide_password=False)




def _pg_url_or_skip() -> str:
    dsn = _os.environ.get("RENFIELD_TEST_PG_URL")
    if not dsn:
        pytest.skip(
            "RENFIELD_TEST_PG_URL not set — the test database is real Postgres "
            "(see the Testing section in CLAUDE.md); sqlite is not a fallback."
        )
    if dsn.startswith("postgresql://"):
        dsn = dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
    return dsn


@pytest.fixture
def pg_url() -> str:
    """The test DSN, normalised to the async driver -- or skip.

    Use this instead of reading `RENFIELD_TEST_PG_URL` yourself. The documented
    form is the async scheme, but a sync `postgresql://` is easy to hand in by
    accident, and `create_async_engine` then resolves to the psycopg2 dialect,
    which is not installed in the backend image. The failure reads
    `ModuleNotFoundError: No module named 'psycopg2'` and looks like a broken
    environment.

    Measured on 2026-10-30: that is exactly what produced 15 ERRORS in
    `test_pc20260924_restore_indexes.py` and
    `test_pc20260927_voice_second_factor.py` -- the only two files that read
    the variable raw. Three further files each carried their own copy of the
    normalisation. One helper, one place.
    """
    return _pg_url_or_skip()



_SCHEMA_READY = False


# Which tables exist RIGHT NOW, asked of the catalogue — never of
# `Base.metadata`: the metadata grows as modules import, so a list built at
# first use names tables `create_all` had not seen yet ("relation camera_events
# does not exist").
_EXISTING_TABLES_SQL = """
    SELECT tablename FROM pg_tables WHERE schemaname = 'public'
"""

# Sequences whose counter has moved (`last_value IS NOT NULL` means "called").
_USED_SEQUENCES_SQL = """
    SELECT sequencename FROM pg_sequences
     WHERE schemaname = 'public' AND last_value IS NOT NULL
"""


def _non_empty_tables_sql(tables: list[str]) -> str:
    """One query returning the tables that actually hold rows.

    Truncating ALL ~120 tables costs 1.7 s per test (measured) — each takes an
    ACCESS EXCLUSIVE lock and rewrites its files and sequences. A test touches a
    handful, so ask first. EXISTS is exact (unlike `pg_class.reltuples`, an
    estimate that only VACUUM refreshes — a stale 0 there would leave rows
    standing and poison the next test), and against an empty table it is a scan
    of zero pages.
    """
    parts = [
        f"SELECT '{t}' AS t WHERE EXISTS (SELECT 1 FROM \"{t}\")" for t in tables
    ]
    return " UNION ALL ".join(parts)


def _truncate_sql(names: list[str]) -> str:
    """RESTART IDENTITY so a test that asserts on ids starts at 1; CASCADE
    because the tables reference each other."""
    joined = ", ".join(f'"{n}"' for n in names)
    return f"TRUNCATE {joined} RESTART IDENTITY CASCADE"


# The foreign keys that order the DELETEs, as (child, parent): NO ACTION ('a')
# and RESTRICT ('r') refuse the parent's DELETE while the child holds rows;
# CASCADE ('c') does not refuse it, but deletes the child's rows WITH it, and
# those can have children of their own (`atoms` -> `documents` cascades, and
# `document_chunks` then refuses — 109 fallbacks in one full run). Only SET
# NULL / SET DEFAULT order nothing: they rewrite the child and delete no row.
# Counting those made `conversations` <-> `messages` (the active-leaf pointer,
# SET NULL) a cycle and sent every chat test to the slow TRUNCATE.
# A self-reference orders nothing either: one DELETE removes all its rows.
_FK_EDGES_SQL = """
    SELECT DISTINCT c.relname, p.relname
      FROM pg_constraint con
      JOIN pg_class c ON c.oid = con.conrelid
      JOIN pg_class p ON p.oid = con.confrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE con.contype = 'f' AND n.nspname = 'public' AND c.oid <> p.oid
       AND con.confdeltype IN ('a', 'r', 'c')
"""


def _delete_order(dirty: list[str], edges: list[tuple[str, str]]) -> list[str] | None:
    """The dirty tables, every child before its parent; None on a cycle.

    Only edges between DIRTY tables order anything: an empty child holds no
    row that could block deleting its parent.
    """
    pending = set(dirty)
    children: dict[str, set[str]] = {t: set() for t in pending}
    for child, parent in edges:
        if child in pending and parent in pending:
            children[parent].add(child)
    order: list[str] = []
    while pending:
        free = sorted(t for t in pending if not (children[t] & pending))
        if not free:
            return None
        order.extend(free)
        pending.difference_update(free)
    return order


# Rounds of "delete, then ask again": a DELETE fires row triggers a TRUNCATE
# never fired (the conversation tombstones, #1485), which fill another table.
_MAX_DELETE_ROUNDS = 5

# How often each path emptied the database; printed at the end of the run so a
# fallback that creeps back (a new NO ACTION cycle) shows as a number, not as
# a suite that is quietly an hour slower again.
_CLEANUP_COUNTS = {"delete": 0, "truncate_fallback": 0}


def pytest_sessionfinish(session):
    """An xdist worker hands its counts to the controller, which prints them."""
    workeroutput = getattr(session.config, "workeroutput", None)
    if workeroutput is not None:
        workeroutput["renfield_cleanup_counts"] = dict(_CLEANUP_COUNTS)


@pytest.hookimpl(optionalhook=True)  # an xdist hook; absent without xdist
def pytest_testnodedown(node, error):
    """Controller side of `pytest_sessionfinish` (only called under xdist)."""
    counts = getattr(node, "workeroutput", {}).get("renfield_cleanup_counts", {})
    for key, value in counts.items():
        _CLEANUP_COUNTS[key] = _CLEANUP_COUNTS.get(key, 0) + value


def pytest_terminal_summary(terminalreporter):
    if any(_CLEANUP_COUNTS.values()):
        terminalreporter.write_line(
            "table cleanup between tests: "
            f"{_CLEANUP_COUNTS['delete']} by DELETE, "
            f"{_CLEANUP_COUNTS['truncate_fallback']} by the TRUNCATE fallback"
        )


async def _empty_tables(conn, tables: list[str]) -> None:
    """Leave every table of `public` empty.

    `TRUNCATE … CASCADE` on the dirty tables alone took 2.2–2.5 s per test
    (measured 2026-11-18, #1577): two dirty tables (`users`, `roles`) dragged
    66 of 79 tables into the CASCADE, and a TRUNCATE gives every one of them
    new files. A DELETE of the few rows a test wrote costs milliseconds. The
    TRUNCATE stays as the fallback for what DELETE cannot do in one pass — a
    cycle between dirty tables, a RESTRICT that fires mid-statement, or a
    trigger that keeps refilling a table — so the result is the same either
    way: an empty database.
    """
    edges = [(r[0], r[1]) for r in (await conn.execute(_sa_text(_FK_EDGES_SQL))).all()]
    for round_no in range(_MAX_DELETE_ROUNDS):
        dirty = [
            r[0] for r in (await conn.execute(_sa_text(_non_empty_tables_sql(tables)))).all()
        ]
        if not dirty:
            if round_no:
                _CLEANUP_COUNTS["delete"] += 1
            return
        order = _delete_order(dirty, edges)
        if order is None:
            break
        try:
            async with conn.begin_nested():
                for name in order:
                    await conn.execute(_sa_text(f'DELETE FROM "{name}"'))
        except DBAPIError:
            # The database refused a DELETE (a RESTRICT, a trigger); the
            # savepoint is rolled back and the TRUNCATE below does the job.
            break
    dirty = [
        r[0] for r in (await conn.execute(_sa_text(_non_empty_tables_sql(tables)))).all()
    ]
    if dirty:
        _CLEANUP_COUNTS["truncate_fallback"] += 1
        await conn.execute(_sa_text(_truncate_sql(dirty)))


# `create_all` renders `search_vector` as a plain tsvector column: SQLAlchemy
# does not know it is GENERATED. A plain column is never filled, so every
# full-text search finds nothing and the test that "passes" proves only that
# the sqlite fallback ran. Rebuild the columns with the SAME code the repair
# migration `pc20261031_sv_generated` runs on a fresh install -- this harness
# used to carry its own copy, which is exactly why no test ever saw that a
# fresh install lacked them (2026-10-31).
async def _add_generated_search_vectors(conn) -> None:
    from services.fts_generated_columns import ensure_generated_search_vectors

    await conn.run_sync(ensure_generated_search_vectors)


async def _add_conversation_tombstone_trigger(conn) -> None:
    """`create_all` builds the table but not the trigger that fills it (#1485);
    the same DDL the migration `pc20261106_conv_tombstones` runs."""
    from services.conversation_tombstones import ensure_tombstone_trigger

    await conn.run_sync(ensure_tombstone_trigger)


# One key for the whole run. `_SCHEMA_READY` is a PROCESS flag, and the first
# database test of a process DROPS the schema — so two runs against the same
# database (an xdist worker, or simply a second terminal) would pull the tables
# out from under each other mid-test. The lock makes that impossible: the second
# run stops immediately and says why, instead of producing nonsense.
_RUN_LOCK_KEY = 0x52454E46  # "RENF"
_RUN_LOCK_CONN = None
_RUN_LOCK_ENGINE = None


async def _claim_database(dsn: str) -> None:
    """Hold a session-level advisory lock for the duration of this pytest run.

    On its OWN engine: a session-level lock lives with its connection, and the
    schema engine is disposed as soon as the tables exist — which would hand
    the lock straight back.
    """
    global _RUN_LOCK_CONN, _RUN_LOCK_ENGINE
    from sqlalchemy.pool import NullPool

    # Already ours: a schema build that failed is retried by the next database
    # test, and asking again on a NEW connection would find this run's own lock
    # and abort with "Another pytest run holds this test database" -- which on
    # 2026-11-01 hid the real setup error behind a false one.
    if _RUN_LOCK_CONN is not None:
        return

    _RUN_LOCK_ENGINE = create_async_engine(dsn, poolclass=NullPool, echo=False)
    conn = await _RUN_LOCK_ENGINE.connect()
    got = (await conn.execute(
        _sa_text("SELECT pg_try_advisory_lock(:k)"), {"k": _RUN_LOCK_KEY}
    )).scalar()
    if not got:
        await conn.close()
        pytest.exit(
            "Another pytest run holds this test database "
            f"({_db_name_only(_os.environ.get('RENFIELD_TEST_PG_URL'))}). Use a "
            "database of your own -- a second run would drop this one's schema "
            "mid-test.",
            returncode=1,
        )
    # pg_try_advisory_lock is SESSION-level, so it survives this commit — but the
    # implicit transaction the SELECT opened does not need to. Left open, this
    # connection sat "idle in transaction" for the whole run, and every
    # CREATE INDEX CONCURRENTLY in the test DB (pc20260929, #875) waited on its
    # virtualxid forever: the full suite hung for three days without a line of
    # output. Committing keeps the run lock and drops the transaction.
    await conn.commit()
    _RUN_LOCK_CONN = conn   # released when the process ends


def _db_name_only(url: str | None) -> str:
    """Just the database name -- NEVER the DSN.

    A DSN carries user and password, and the test URL is derived from
    DATABASE_URL, so printing it puts the live Postgres credential into
    terminal and CI output. On 2026-10-30 the run-lock message below did
    exactly that. `bin/run-backend-tests.sh` masks the DSN for the same
    reason; this is the Python half of that rule.
    """
    if not url:
        return "<unset>"
    # Parsed the way the driver parses it: a slash inside the query string
    # (`/renfield?x=/renfield_test`) must not make the guard read the wrong name.
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError

    try:
        return make_url(url).database or ""
    except ArgumentError:
        return ""


# The schema reset DROPS the whole `public` schema, so the harness only ever
# touches a database whose NAME says it is a test database: `renfield_test`, or
# a run's own copy next to it (`renfield_test2`, `renfield_test_<name>`). A
# suffix naming a live role (`prod`, `live`) is refused even so: the name is
# the only thing checked, not the host. A typo, a pasted live DSN or a
# mis-derived URL then stops the run instead of emptying a real database.
_TEST_DB_NAME_RE = _re.compile(r"renfield_test(?:\d+|_(?![a-z0-9_]*(?:prod|live))[a-z0-9_]+)?")

# Here, not at the definition above: it checks the base name with this rule.
_point_this_xdist_worker_at_its_own_database()


def _refuse_the_application_database(dsn: str) -> None:
    """Never run the suite against anything but a dedicated test database."""
    _name = _db_name_only

    if not _TEST_DB_NAME_RE.fullmatch(_name(dsn)):
        pytest.exit(
            f"RENFIELD_TEST_PG_URL names the database {_name(dsn)!r}, which is "
            "not a test database. This harness drops the whole public schema "
            "-- point it at `renfield_test` (or `renfield_test<suffix>`).",
            returncode=1,
        )

    live = _os.environ.get("DATABASE_URL", "")
    if not live:
        return

    if _name(dsn) and _name(dsn) == _name(live):
        pytest.exit(
            f"RENFIELD_TEST_PG_URL points at the application database "
            f"({_name(dsn)}). This harness drops and truncates — use a "
            "dedicated test database.",
            returncode=1,
        )


# Rebuild `public` from nothing instead of `Base.metadata.drop_all`.
#
# The test database is shared between branches. `drop_all` only knows the
# tables of THIS branch's models, so anything another branch left behind
# survives it -- and a leftover table with a foreign key into one of ours makes
# the drop fail outright. Measured 2026-11-01: a `kb_shares` table from another
# branch (FK to `knowledge_bases`) failed every run at setup with "cannot drop
# table knowledge_bases because other objects depend on it" until it was
# dropped by hand. Dropping the reflected tables with CASCADE would fix that
# one case, but leave stale enum types, views and sequences standing, and
# `create_all` silently REUSES an enum type of the same name with old labels.
# Dropping the schema removes every kind of object at once.
#
# The schema is recreated exactly as a fresh Postgres 15+ database has it
# (owner `pg_database_owner`, USAGE for everyone), and `vector` -- whose types
# lived in `public` and went with it -- is installed again. The throwaway
# schemas of the migration tests sit beside `public` and are not touched; they
# find `vector` through `search_path = <schema>, public` as before.
_RESET_PUBLIC_SCHEMA_SQL = (
    "DROP SCHEMA IF EXISTS public CASCADE",
    "CREATE SCHEMA public AUTHORIZATION pg_database_owner",
    "GRANT USAGE ON SCHEMA public TO PUBLIC",
    "COMMENT ON SCHEMA public IS 'standard public schema'",
    "CREATE EXTENSION IF NOT EXISTS vector SCHEMA public",
)


async def _reset_public_schema(conn) -> None:
    """Empty the test database completely, whatever any branch left in it."""
    _refuse_the_application_database(conn.engine.url.render_as_string(hide_password=True))
    for stmt in _RESET_PUBLIC_SCHEMA_SQL:
        await conn.execute(_sa_text(stmt))


async def _build_schema(conn) -> None:
    """A fresh `public` holding exactly this branch's schema."""
    await _reset_public_schema(conn)
    await conn.run_sync(Base.metadata.create_all)
    await _add_generated_search_vectors(conn)
    await _add_conversation_tombstone_trigger(conn)


async def _ensure_schema() -> None:
    """Create the schema ONCE per pytest run (the first database test pays for
    it). Its engine is NullPool'd and disposed immediately, so no connection is
    carried across the per-test event loops pytest-asyncio creates."""
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    from sqlalchemy.pool import NullPool

    # Import every model module BEFORE create_all: a table whose module has not
    # been imported is simply absent from the metadata, and the first test that
    # imports it then queries a table that was never created.
    import ha_glue.models.database  # noqa: F401

    dsn = _pg_url_or_skip()
    _refuse_the_application_database(dsn)
    engine = create_async_engine(dsn, poolclass=NullPool, echo=False)
    await _claim_database(dsn)
    try:
        async with engine.begin() as conn:
            await _build_schema(conn)
    finally:
        await engine.dispose()
    _SCHEMA_READY = True


@pytest.fixture
async def async_engine():
    """Async engine on the real Postgres test database.

    NullPool: pytest-asyncio's auto mode gives every test its own event loop,
    and a pooled asyncpg connection bound to a previous loop raises "got Future
    attached to a different loop". Without a pool each test opens its own
    connection, which costs a millisecond and removes the whole class of
    cross-loop failures.

    The schema is built ONCE per run; between tests the tables that hold rows
    are emptied. Committed data stays visible to code that opens its OWN
    session through `AsyncSessionLocal` — a transaction-rollback harness would
    hide those rows from it.
    """
    from sqlalchemy.pool import NullPool

    await _ensure_schema()
    engine = create_async_engine(_pg_url_or_skip(), poolclass=NullPool, echo=False)

    # Empty every table instead of rebuilding the schema: dropping and creating
    # the tables costs seconds PER TEST, deleting the rows a test wrote costs
    # milliseconds (`_empty_tables`), and both give the same thing that
    # matters — a test starts with an empty database and sees committed rows,
    # including those written by code that opens its own `AsyncSessionLocal`.
    async with engine.begin() as conn:
        tables = [r[0] for r in (await conn.execute(_sa_text(_EXISTING_TABLES_SQL))).all()]
        if tables:
            await _empty_tables(conn, tables)
            # A DELETE leaves the sequences where they were, and a test that
            # INSERTS and rolls back advances one without leaving a row — so
            # the next test's ids would depend on run order. Reset every
            # sequence that has been called: a test that asserts on ids starts
            # at 1.
            used = [
                r[0] for r in (await conn.execute(_sa_text(_USED_SEQUENCES_SQL))).all()
            ]
            for seq in used:
                await conn.execute(_sa_text(f'ALTER SEQUENCE "{seq}" RESTART'))

    yield engine

    await engine.dispose()


@pytest.fixture
async def db_session(async_engine) -> AsyncGenerator[AsyncSession, None]:
    """Create async database session for tests"""
    async_session_maker = async_sessionmaker(
        async_engine,
        class_=AsyncSession,
        expire_on_commit=False
    )

    async with async_session_maker() as session:
        yield session
        await session.rollback()


# ============================================================================
# Postgres test infrastructure (real server, NOT the sqlite shim)
# ============================================================================
#
# The default test stack uses sqlite-in-memory with TSVECTOR/Vector shims —
# fast, hermetic, but cannot exercise Postgres-only behavior:
#   - GENERATED STORED columns (sqlite has them but rejects to_tsvector as
#     non-deterministic; production schema relies on them for search_vector)
#   - websearch_to_tsquery, ts_rank, ts_rank_cd (no sqlite equivalent)
#   - GIN indexes, ANALYZE, CONCURRENTLY DDL
#   - asyncpg-level autobegin semantics that bit env.py during PR #625/#626
#
# Tests that need any of the above mark themselves with @pytest.mark.postgres
# and depend on `pg_db_session` (or `pg_async_engine`). The marker is
# registered in pyproject.toml.
#
# Reachability is gated by the RENFIELD_TEST_PG_URL env var. Set it to a
# DSN like `postgresql+asyncpg://user:pw@host:5432/dbname` to enable. When
# unset, tests requiring the fixture are skipped at collection time —
# CI / local sqlite-only runs are unaffected. On the .159 build box,
# `docker exec renfield-backend pytest …` should set the env var via
# the wrapper script (or run with `--env RENFIELD_TEST_PG_URL=$DATABASE_URL`)
# pointing at the build-box postgres.
#
# Cleanup strategy: each test gets its own savepoint-style transaction
# that rolls back on teardown. That works for everything the FTS tests
# do (INSERT + SELECT). It would NOT work for tests that need to observe
# DDL (e.g., the migration itself); those would need a fresh DB per test
# and aren't in scope here.



def _pg_test_dsn() -> str | None:
    """Return the Postgres test DSN if configured, else None.

    Reads RENFIELD_TEST_PG_URL. Caller is responsible for handling None
    (typically via pytestmark skipif at the module level).
    """
    return _os.environ.get("RENFIELD_TEST_PG_URL")


# Backstop marker registration — the container's pytest invocation doesn't
# pick up pyproject.toml (no copy is present at the right path), so the
# `postgres` marker raises PytestUnknownMarkWarning at collection time.
# Registering here in conftest.py works regardless of pyproject.toml
# discovery and is idempotent with the pyproject.toml registration for
# laptop test runs that DO find it. Keep this description BYTE-IDENTICAL
# to the pyproject.toml entry so grep against either location returns
# the same canonical text.
def pytest_collection_modifyitems(config, items):
    """Refuse a run that would SKIP every database test.

    Without `RENFIELD_TEST_PG_URL` each database fixture calls `pytest.skip`,
    and the run reports green while thousands of tests quietly did nothing —
    the exact outcome the project rule "a failing test is an issue, not noise"
    exists to prevent. Say it once, loudly, at collection time.
    """
    if _os.environ.get("RENFIELD_TEST_PG_URL"):
        return
    needs_db = [
        item for item in items
        if item.get_closest_marker("database") or item.get_closest_marker("postgres")
        or "db_session" in getattr(item, "fixturenames", ())
        or "async_client" in getattr(item, "fixturenames", ())
    ]
    if needs_db:
        raise pytest.UsageError(
            f"{len(needs_db)} tests need the database, and RENFIELD_TEST_PG_URL "
            "is not set. The test database is real Postgres (see CLAUDE.md); "
            "point the variable at a dedicated database — a run that skips them "
            "all would report green while testing nothing."
        )


def _refuse_a_single_process_run_with_a_per_worker_promise(config) -> None:
    """RENFIELD_TEST_DB_PER_WORKER means: N workers, each on `<base>_gw<k>`.
    A run that ends up in ONE process anyway (`-n 0` or `-p no:xdist` among
    the arguments) would test in `<base>` itself, which this run never created
    -- and a concurrent run without workers may have created it under that
    very name. Only an xdist controller (it runs no tests) or a worker may
    carry the promise."""
    if not _os.environ.get("RENFIELD_TEST_DB_PER_WORKER"):
        return
    if _os.environ.get("PYTEST_XDIST_WORKER"):
        return
    distributing = bool(getattr(config.option, "numprocesses", None)) and (
        getattr(config.option, "dist", "no") != "no"
    )
    if not distributing:
        pytest.exit(
            "RENFIELD_TEST_WORKERS is set, but this run does not distribute "
            "(-n 0 or -p no:xdist among the arguments?). It would test in a "
            "database this run did not create -- refused.",
            returncode=1,
        )


def pytest_configure(config):
    _refuse_a_single_process_run_with_a_per_worker_promise(config)
    config.addinivalue_line(
        "markers",
        "postgres: Tests requiring real PostgreSQL + pgvector (skipped on sqlite test harness)",
    )


@pytest.fixture
async def pg_async_engine(async_engine):
    """Kept as a NAME, not as a second mechanism.

    There is only one kind of test database now: real Postgres. This used to
    build and drop the whole schema per test alongside the sqlite default —
    which, in one pytest process, pulled the tables out from under every other
    test that had already seen the schema created ("relation conversations does
    not exist"). Tests that ask for it get exactly the default engine.
    """
    return async_engine


@pytest.fixture
async def pg_db_session(db_session):
    """Alias of `db_session` — see `pg_async_engine`."""
    return db_session


@pytest.fixture
def semantic_dedup_on(monkeypatch):
    """The notification service's semantic duplicate check ON, with an embedder
    that finds every text identical to every other — the strongest form of
    "templated messages look alike". The embedding is stored in the test's own
    session (production stores it from a background task in a session of its
    own)."""
    from models.database import EMBEDDING_DIMENSION
    from services.notification_service import NotificationService
    from utils.config import settings

    monkeypatch.setattr(settings, "proactive_semantic_dedup_enabled", True)
    vector = [1.0] + [0.0] * (EMBEDDING_DIMENSION - 1)

    async def _same(self, text_input):
        return vector

    monkeypatch.setattr(NotificationService, "_get_embedding", _same)
    monkeypatch.setattr(NotificationService, "_store_embedding_background", lambda *a, **k: None)
    original = NotificationService.process_webhook

    async def _store_inline(self, *args, **kwargs):
        result = await original(self, *args, **kwargs)
        await self.db.execute(
            _sa_text("UPDATE notifications SET embedding = CAST(:e AS vector) WHERE id = :i"),
            {"e": str(vector), "i": result["notification_id"]},
        )
        return result

    monkeypatch.setattr(NotificationService, "process_webhook", _store_inline)


@pytest.fixture
def sample_room_data():
    """Sample room data for tests"""
    return {
        "name": "Wohnzimmer",
        "alias": "wohnzimmer",
        "source": "renfield",
        "ha_area_id": None,
        "icon": "mdi:sofa"
    }


@pytest.fixture
def sample_device_data():
    """Sample device data for tests"""
    return {
        "device_id": "web-wohnzimmer-abc123",
        "device_type": DEVICE_TYPE_WEB_BROWSER,
        "device_name": "Test Browser",
        "capabilities": DEFAULT_CAPABILITIES[DEVICE_TYPE_WEB_BROWSER],
        "is_stationary": False,
        "ip_address": "192.168.1.100",
        "user_agent": "Mozilla/5.0 Test"
    }


@pytest.fixture
def sample_satellite_data():
    """Sample satellite device data"""
    return {
        "device_id": "sat-wohnzimmer-main",
        "device_type": DEVICE_TYPE_SATELLITE,
        "device_name": "Living Room Satellite",
        "capabilities": DEFAULT_CAPABILITIES[DEVICE_TYPE_SATELLITE],
        "is_stationary": True,
        "ip_address": "192.168.1.50"
    }


@pytest.fixture
def sample_speaker_data():
    """Sample speaker data for tests"""
    return {
        "name": "Max Mustermann",
        "alias": "max",
        "is_admin": False
    }


@pytest.fixture
def sample_conversation_data():
    """Sample conversation data for tests"""
    return {
        "session_id": "test-session-123"
    }


@pytest.fixture
def sample_message_data():
    """Sample message data for tests"""
    return {
        "role": "user",
        "content": "Schalte das Licht ein",
        "message_metadata": {"intent": "homeassistant.turn_on"}
    }


@pytest.fixture
def sample_intent_data():
    """Sample intent data for tests"""
    return {
        "intent": "homeassistant.turn_on",
        "parameters": {
            "entity_id": "light.wohnzimmer",
            "name": "Wohnzimmer Licht"
        },
        "confidence": 0.95
    }


@pytest.fixture
def sample_ha_areas():
    """Sample Home Assistant areas for tests"""
    return [
        {"area_id": "living_room", "name": "Wohnzimmer", "icon": "mdi:sofa"},
        {"area_id": "kitchen", "name": "Küche", "icon": "mdi:pot"},
        {"area_id": "bedroom", "name": "Schlafzimmer", "icon": "mdi:bed"},
    ]


# ============================================================================
# Database Object Fixtures
# ============================================================================

@pytest.fixture
async def test_room(db_session: AsyncSession, sample_room_data) -> Room:
    """Create a test room in database"""
    room = Room(**sample_room_data)
    db_session.add(room)
    await db_session.commit()
    await db_session.refresh(room)
    return room


@pytest.fixture
async def test_device(db_session: AsyncSession, test_room: Room, sample_device_data) -> RoomDevice:
    """Create a test device in database"""
    device = RoomDevice(
        room_id=test_room.id,
        **sample_device_data
    )
    db_session.add(device)
    await db_session.commit()
    await db_session.refresh(device)
    return device


@pytest.fixture
async def test_satellite(db_session: AsyncSession, test_room: Room, sample_satellite_data) -> RoomDevice:
    """Create a test satellite in database"""
    satellite = RoomDevice(
        room_id=test_room.id,
        **sample_satellite_data
    )
    db_session.add(satellite)
    await db_session.commit()
    await db_session.refresh(satellite)
    return satellite


@pytest.fixture
async def test_speaker(db_session: AsyncSession, sample_speaker_data) -> Speaker:
    """Create a test speaker in database"""
    speaker = Speaker(**sample_speaker_data)
    db_session.add(speaker)
    await db_session.commit()
    await db_session.refresh(speaker)
    return speaker


@pytest.fixture
async def test_conversation(db_session: AsyncSession, sample_conversation_data) -> Conversation:
    """Create a test conversation in database"""
    conversation = Conversation(**sample_conversation_data)
    db_session.add(conversation)
    await db_session.commit()
    await db_session.refresh(conversation)
    return conversation


@pytest.fixture
async def test_message(db_session: AsyncSession, test_conversation: Conversation, sample_message_data) -> Message:
    """Create a test message in database"""
    message = Message(
        conversation_id=test_conversation.id,
        **sample_message_data
    )
    db_session.add(message)
    await db_session.commit()
    await db_session.refresh(message)
    return message


@pytest.fixture
def sample_knowledge_base_data():
    """Sample knowledge base data for tests"""
    return {
        "name": "Test Knowledge Base",
        "description": "A test knowledge base for unit tests",
        "is_active": True,
        "is_public": False
    }


@pytest.fixture
def sample_document_data():
    """Sample document data for tests"""
    return {
        "filename": "test_document.pdf",
        "title": "Test Document",
        "file_path": "/tmp/test_document.pdf",
        "file_type": "pdf",
        "file_size": 12345,
        "file_hash": "abc123def456",
        "status": "completed",
        "chunk_count": 5,
        "page_count": 3
    }


@pytest.fixture
def sample_role_data():
    """Sample role data for tests"""
    return {
        "name": "TestRole",
        "description": "A test role",
        "permissions": ["kb.all", "ha.full", "admin"],
        "is_system": False
    }


@pytest.fixture
def sample_user_data():
    """Sample user data for tests"""
    return {
        "username": "testuser",
        "email": "test@example.com",
        "password_hash": "$2b$12$LQv3c1yqBWVHxkd0LHAkCOYz6TtxMQJqhN8/X4wPpY/ABCDEFGH",  # Fake hash
        "is_active": True
    }


@pytest.fixture
async def test_role(db_session: AsyncSession, sample_role_data) -> Role:
    """Create a test role in database"""
    role = Role(**sample_role_data)
    db_session.add(role)
    await db_session.commit()
    await db_session.refresh(role)
    return role



@pytest.fixture
async def make_user(db_session: AsyncSession):
    """Create real users with the ids a test wants to talk about.

    Postgres enforces `conversations.user_id → users.id`; the old sqlite
    harness did not, so ownership tests happily wrote `user_id=7` for a user
    that never existed. Ask for the users you assert about:

        u = await make_user(7)        # -> User with id 7
    """
    from models.database import Role
    from models.database import User as _User

    role = Role(name="rolle-fixture", permissions=["chat.own"], is_system=False)
    db_session.add(role)
    await db_session.flush()

    async def _make(user_id: int, **kw):
        user = _User(
            id=user_id,
            username=kw.pop("username", f"nutzer{user_id}"),
            password_hash="x",
            role_id=role.id,
            **kw,
        )
        db_session.add(user)
        await db_session.commit()
        await db_session.refresh(user)
        return user

    return _make


@pytest.fixture
async def test_user(db_session: AsyncSession, test_role: Role, sample_user_data) -> User:
    """Create a test user in database"""
    user = User(
        role_id=test_role.id,
        **sample_user_data
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


@pytest.fixture
async def test_knowledge_base(db_session: AsyncSession, sample_knowledge_base_data) -> KnowledgeBase:
    """Create a test knowledge base in database"""
    kb = KnowledgeBase(**sample_knowledge_base_data)
    db_session.add(kb)
    await db_session.commit()
    await db_session.refresh(kb)
    return kb


@pytest.fixture
async def test_knowledge_base_with_owner(
    db_session: AsyncSession,
    test_user: User,
    sample_knowledge_base_data
) -> KnowledgeBase:
    """Create a test knowledge base with an owner"""
    kb = KnowledgeBase(
        owner_id=test_user.id,
        **sample_knowledge_base_data
    )
    db_session.add(kb)
    await db_session.commit()
    await db_session.refresh(kb)
    return kb


@pytest.fixture
async def test_document(
    db_session: AsyncSession,
    test_knowledge_base: KnowledgeBase,
    sample_document_data
) -> Document:
    """Create a test document in database"""
    document = Document(
        knowledge_base_id=test_knowledge_base.id,
        **sample_document_data
    )
    db_session.add(document)
    await db_session.commit()
    await db_session.refresh(document)
    return document


# ============================================================================
# Mock Service Fixtures
# ============================================================================

@pytest.fixture
def mock_ha_client():
    """Mock Home Assistant client"""
    client = AsyncMock()

    # Default responses
    client.get_state.return_value = {
        "state": "off",
        "attributes": {"friendly_name": "Wohnzimmer Licht"}
    }
    client.turn_on.return_value = True
    client.turn_off.return_value = True
    client.toggle.return_value = True
    client.search_entities.return_value = [
        {"entity_id": "light.wohnzimmer", "friendly_name": "Wohnzimmer Licht"}
    ]
    client.get_all_entities.return_value = [
        {"entity_id": "light.wohnzimmer", "state": "off", "attributes": {"friendly_name": "Wohnzimmer Licht"}},
        {"entity_id": "switch.fernseher", "state": "on", "attributes": {"friendly_name": "Fernseher"}},
    ]
    client.get_keywords.return_value = ["wohnzimmer", "licht", "fernseher", "küche"]
    client.is_configured.return_value = True
    client.get_areas.return_value = [
        {"area_id": "living_room", "name": "Wohnzimmer"},
        {"area_id": "kitchen", "name": "Küche"}
    ]

    return client


@pytest.fixture
def mock_ollama_client():
    """Mock Ollama client"""
    client = AsyncMock()

    client.generate.return_value = {
        "response": "Das Licht wurde eingeschaltet."
    }
    client.chat.return_value = {
        "message": {"content": "Das Licht wurde eingeschaltet."}
    }

    return client


@pytest.fixture
def mock_whisper_service():
    """Mock Whisper STT service"""
    service = AsyncMock()

    service.transcribe.return_value = {
        "text": "Schalte das Licht im Wohnzimmer ein",
        "language": "de"
    }
    service.transcribe_with_speaker.return_value = {
        "text": "Schalte das Licht ein",
        "language": "de",
        "speaker_id": 1,
        "speaker_name": "Max"
    }

    return service


@pytest.fixture
def mock_piper_service():
    """Mock Piper TTS service"""
    service = MagicMock()

    # Return fake audio bytes
    service.synthesize.return_value = b"RIFF" + b"\x00" * 100
    service.synthesize_async = AsyncMock(return_value=b"RIFF" + b"\x00" * 100)

    return service


@pytest.fixture
def mock_frigate_client():
    """Mock Frigate client"""
    client = AsyncMock()

    client.get_events.return_value = [
        {
            "id": "event-1",
            "camera": "front_door",
            "label": "person",
            "confidence": 0.85,
            "timestamp": datetime.utcnow().isoformat()
        }
    ]
    client.get_snapshot.return_value = b"\x89PNG" + b"\x00" * 100

    return client


@pytest.fixture
def mock_n8n_client():
    """Mock n8n client"""
    client = AsyncMock()

    client.trigger_workflow.return_value = {
        "success": True,
        "executionId": "exec-123"
    }

    return client


@pytest.fixture
def mock_speaker_service():
    """Mock speaker recognition service"""
    service = AsyncMock()

    service.extract_embedding.return_value = [0.1] * 192  # 192-dimensional embedding
    service.identify_speaker.return_value = {
        "speaker_id": 1,
        "speaker_name": "Max",
        "confidence": 0.85
    }
    service.enroll_speaker.return_value = True

    return service


# ============================================================================
# Service Fixtures
# ============================================================================

@pytest.fixture
def room_service(db_session: AsyncSession):
    """Create RoomService with test database"""
    from ha_glue.services.room_service import RoomService
    return RoomService(db_session)


@pytest.fixture
def mock_mcp_manager():
    """Create a mock MCP manager"""
    manager = AsyncMock()
    manager.execute_tool.return_value = {
        "success": True,
        "message": "MCP tool executed",
        "action_taken": True,
    }
    return manager


@pytest.fixture
def action_executor(mock_mcp_manager):
    """Create ActionExecutor with mocked dependencies"""
    from services.action_executor import ActionExecutor

    executor = ActionExecutor(
        mcp_manager=mock_mcp_manager,
    )

    return executor


# ============================================================================
# FastAPI Test Client Fixtures
# ============================================================================

@pytest.fixture
def override_get_db(db_session: AsyncSession):
    """Override database dependency for FastAPI"""
    async def _override():
        yield db_session
    return _override


# The ha_glue-owned REST routers (camera, homeassistant, satellites, rooms,
# presence, paperless_audit) and the device/satellite WebSockets are mounted
# at runtime by the ``register_routes`` hook fired inside the FastAPI lifespan
# (see api/lifecycle.py). The bare ``from main import app`` used below never
# triggers the lifespan, so without this explicit mount every HA route 404s.
#
# Each router is mounted at most once: we ask whether a known path of it
# answers before calling ``include_router`` so repeated fixture invocations
# don't stack duplicates. A per-router probe (rather than a single global
# flag) makes this self-healing — a transient import failure on the first
# fixture call doesn't permanently disable every HA route for the session.
#
# Asked by MATCHING (``utils.route_table``), never by reading ``app.routes``:
# with a current FastAPI an included router is one entry there, the old
# path/identity search found nothing, and every fixture call mounted all ten
# routers again (#1788).
def _has_route(app, path: str, *, websocket: bool = False) -> bool:
    from utils.route_table import route_is_mounted

    return route_is_mounted(app, path, websocket=websocket)


def _ensure_ha_glue_routes(app):
    """Mount ha_glue REST/WS routers on the shared app, idempotently.

    Mirrors ha_glue.bootstrap.ha_glue_register_routes — replicated here
    (rather than awaited) because this runs inside an already-running
    event loop where the coroutine cannot be driven to completion."""
    # (module import path, include_router kwargs, sentinel path to probe);
    # a sentinel starting with "ws:" is a WebSocket path.
    specs = [
        ("ha_glue.api.admin", {}, "/admin/refresh-keywords"),
        ("ha_glue.api.routes.camera", {"prefix": "/api/camera"}, "/api/camera/events"),
        (
            "ha_glue.api.routes.homeassistant",
            {"prefix": "/api/homeassistant"},
            "/api/homeassistant/states",
        ),
        (
            "ha_glue.api.routes.satellites",
            {"prefix": "/api/satellites"},
            "/api/satellites",
        ),
        (
            "ha_glue.api.routes.satellite_enrollment",
            {},
            "/api/satellite-enrollment",
        ),
        ("ha_glue.api.routes.rooms", {"prefix": "/api/rooms"}, "/api/rooms"),
        ("ha_glue.api.routes.presence", {}, "/api/presence/status"),
        ("ha_glue.api.routes.paperless_audit", {}, "/api/admin/paperless-audit/start"),
        ("ha_glue.api.websocket.device_handler", {}, "ws:/ws/device"),
        ("ha_glue.api.websocket.satellite_handler", {}, "ws:/ws/satellite"),
    ]
    import importlib

    for module_path, kwargs, sentinel in specs:
        websocket = sentinel.startswith("ws:")
        if _has_route(app, sentinel.removeprefix("ws:"), websocket=websocket):
            continue
        try:
            module = importlib.import_module(module_path)
            router = module.router
        except Exception:
            continue
        app.include_router(router, **kwargs)


@pytest.fixture
async def own_session_to_test_db(async_engine, monkeypatch):
    """Point code that opens its OWN session at the test database.

    Some code deliberately opens `AsyncSessionLocal()` instead of taking the
    request-scoped session: a streaming export that must outlive the request, a
    background task that finishes after the response, a WebSocket boundary check
    that must not borrow the caller's transaction. None of that is reached by
    the `Depends(get_db)` override.

    Patching `services.database.AsyncSessionLocal` alone is NOT enough: several
    modules bind the NAME at import time (`from services.database import
    AsyncSessionLocal` — chat_upload, voice, both WS handlers), so they keep
    their own reference. Unswept, such a test reads and writes the REAL database
    behind `DATABASE_URL` — silently, and usually still green, because it finds
    no rows and every answer comes out as the default. (Exactly how the first
    cut of `test_shared_conversations_boundaries.py` "passed".)

    Request this fixture from any test that exercises such code WITHOUT the HTTP
    client; `app_with_test_db` already includes it.
    """
    import services.database as _db_mod

    test_sessionmaker = async_sessionmaker(
        async_engine, class_=AsyncSession, expire_on_commit=False
    )
    _original_sessionmaker = _db_mod.AsyncSessionLocal
    monkeypatch.setattr(_db_mod, "AsyncSessionLocal", test_sessionmaker)
    import sys as _sys

    for _mod in list(_sys.modules.values()):
        # `__dict__`, never getattr: a module with a PEP-562 `__getattr__`
        # (speechbrain's lazy integrations, for one) would IMPORT something on
        # every probe — the sweep would drag half the ML stack into every test.
        if getattr(_mod, "__dict__", None) is None:
            continue
        if _mod.__dict__.get("AsyncSessionLocal") is _original_sessionmaker:
            monkeypatch.setattr(_mod, "AsyncSessionLocal", test_sessionmaker, raising=False)
    return test_sessionmaker


@pytest.fixture
async def app_with_test_db(
    override_get_db, mock_ha_client, async_engine, own_session_to_test_db, monkeypatch
):
    """FastAPI app with test database and mocked services"""
    from main import app
    from services.database import get_db

    # Mount the ha_glue routers that the lifespan would normally register.
    _ensure_ha_glue_routes(app)

    # Override the request-scoped DB dependency (Depends(get_db)). Code that
    # opens its own session is covered by `own_session_to_test_db` above.
    app.dependency_overrides[get_db] = override_get_db

    yield app

    # Cleanup
    app.dependency_overrides.clear()


@pytest.fixture
async def async_client(app_with_test_db) -> AsyncGenerator[AsyncClient, None]:
    """Async HTTP client for API tests"""
    transport = ASGITransport(app=app_with_test_db)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


# ============================================================================
# WebSocket Test Fixtures
# ============================================================================

@pytest.fixture
def mock_websocket():
    """Mock WebSocket connection"""
    ws = AsyncMock()
    ws.accept = AsyncMock()
    ws.send_json = AsyncMock()
    ws.send_bytes = AsyncMock()
    ws.receive_json = AsyncMock()
    ws.receive_bytes = AsyncMock()
    ws.close = AsyncMock()
    ws.client = MagicMock()
    ws.client.host = "127.0.0.1"

    return ws


# ============================================================================
# Utility Fixtures
# ============================================================================

@pytest.fixture
def freeze_time():
    """Fixture for mocking datetime.utcnow()"""
    frozen_time = datetime(2024, 1, 15, 12, 0, 0)

    with patch('datetime.datetime') as mock_datetime:
        mock_datetime.utcnow.return_value = frozen_time
        mock_datetime.side_effect = lambda *args, **kwargs: datetime(*args, **kwargs)
        yield frozen_time


@pytest.fixture
def mock_settings():
    """Mock settings for tests"""
    from utils.config import Settings

    return Settings(
        database_url="sqlite:///:memory:",
        redis_url="redis://localhost:6379",
        ollama_url="http://localhost:11434",
        ollama_model="llama3.2:3b",
        home_assistant_url="http://localhost:8123",
        home_assistant_token="test_token",
        speaker_recognition_enabled=True,
        speaker_auto_enroll=True,
        ws_rate_limit_enabled=False
    )
