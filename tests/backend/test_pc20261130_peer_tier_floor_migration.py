"""Real-Postgres round trip for ``pc20261130_peer_tier_floor`` (#1689).

Harness as in ``test_pc20261113_peer_instance_name_migration.py``: a throwaway
schema holding ``peer_users`` in its PRE-migration shape (no CHECK), and the
real ``upgrade()`` / ``downgrade()`` bound to a MigrationContext.

Checked: a pairing at 0 is narrowed to 4 and the others keep their tier; the
CHECK then refuses 0; the reverse drops only the CHECK and keeps every row;
forward again is clean; migration and model name the same constraint.
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

pytestmark = [pytest.mark.database]

CHECK = "ck_peer_users_granted_tier"


def _load_migration():
    import services.database as _db

    path = (Path(_db.__file__).resolve().parents[1] / "alembic" / "versions"
            / "pc20261130_peer_tier_floor.py")
    spec = importlib.util.spec_from_file_location("pc20261130_peer_tier_floor_under_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture
async def schema_conn(pg_url):
    """A connection that sees ONE throwaway schema (``public`` deliberately off
    the path, see the sibling test for why)."""
    schema = f"pctf_{uuid.uuid4().hex[:12]}"
    admin = create_async_engine(pg_url, poolclass=NullPool, future=True)
    async with admin.connect() as setup:
        await setup.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        await setup.commit()
    engine = create_async_engine(
        pg_url, poolclass=NullPool, future=True,
        connect_args={"server_settings": {"search_path": f'"{schema}"'}},
    )
    conn = await engine.connect()
    try:
        assert (await conn.execute(text("SELECT current_schema()"))).scalar() == schema
        await conn.commit()
        yield conn
    finally:
        try:
            await conn.rollback()
        except Exception:
            pass
        await conn.close()
        await engine.dispose()
        try:
            async with admin.connect() as teardown:
                await teardown.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
                await teardown.commit()
        finally:
            await admin.dispose()


async def _run(conn, direction: str) -> None:
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext

    mig = _load_migration()

    def _apply(sync_conn):
        ctx = MigrationContext.configure(connection=sync_conn, opts={"transaction_per_migration": True})
        prev = mig.op
        mig.op = Operations(ctx)
        try:
            with ctx.begin_transaction(_per_migration=True):
                getattr(mig, direction)()
        finally:
            mig.op = prev

    await conn.commit()
    await conn.run_sync(_apply)
    await conn.commit()


async def _pre_migration(conn) -> None:
    await conn.exec_driver_sql(
        "CREATE TABLE peer_users ("
        " id SERIAL PRIMARY KEY,"
        " remote_pubkey VARCHAR(64) NOT NULL,"
        " granted_tier INTEGER NOT NULL DEFAULT 4)"
    )
    for key, tier in (("aa", 0), ("bb", 2), ("cc", 4)):
        await conn.execute(
            text("INSERT INTO peer_users (remote_pubkey, granted_tier) VALUES (:k, :t)"),
            {"k": key * 32, "t": tier},
        )
    await conn.commit()


async def _tiers(conn) -> list[int]:
    return list((await conn.execute(
        text("SELECT granted_tier FROM peer_users ORDER BY id"))).scalars())


async def _has_check(conn) -> bool:
    return bool((await conn.execute(text(
        "SELECT 1 FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid "
        "JOIN pg_namespace n ON n.oid = t.relnamespace "
        "WHERE n.nspname = current_schema() AND t.relname = 'peer_users' AND c.conname = :c"),
        {"c": CHECK})).scalar())


async def _zero_is_refused(conn) -> bool:
    try:
        await conn.execute(text("UPDATE peer_users SET granted_tier = 0 WHERE id = 2"))
        await conn.commit()
        return False
    except DBAPIError:
        await conn.rollback()
        return True


@pytest.mark.asyncio
async def test_round_trip(schema_conn):
    conn = schema_conn
    await _pre_migration(conn)
    assert await _tiers(conn) == [0, 2, 4]

    await _run(conn, "upgrade")
    assert await _tiers(conn) == [4, 2, 4]   # 0 narrowed, the rest untouched
    assert await _has_check(conn)
    assert await _zero_is_refused(conn)

    await _run(conn, "downgrade")
    assert not await _has_check(conn)
    assert await _tiers(conn) == [4, 2, 4]   # the reverse keeps every row

    await _run(conn, "upgrade")
    assert await _has_check(conn)
    assert await _tiers(conn) == [4, 2, 4]


@pytest.mark.asyncio
async def test_upgrade_twice_is_a_no_op(schema_conn):
    conn = schema_conn
    await _pre_migration(conn)
    await _run(conn, "upgrade")
    await _run(conn, "upgrade")
    assert await _tiers(conn) == [4, 2, 4]
    assert await _has_check(conn)


@pytest.mark.unit
def test_migration_and_model_name_the_same_check():
    from models.database import PeerUser

    names = {c.name for c in PeerUser.__table__.constraints}
    assert CHECK in names
    assert _load_migration()._CHECK == CHECK
