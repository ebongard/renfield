"""Real-Postgres round trip for ``pc20261214_obl_plugin_rem`` (#1748).

Harness as in ``test_pc20261111_push_subscriptions_migration.py``: a throwaway
schema with a minimal ``users`` table and the real ``upgrade()`` /
``downgrade()`` bound to a MigrationContext. Checks the table, the
idempotency key ``(user, source, item_key, milestone)``, the NOT NULL owner,
the CASCADE on the user, the reverse path (forward -> reverse -> forward),
that an upgrade over a table the baseline's ``create_all`` already built is a
no-op, and that migration and model describe the same table.
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

pytestmark = [pytest.mark.database]

TABLE = "obligation_plugin_reminders"


def _load_migration():
    import services.database as _db

    path = Path(_db.__file__).resolve().parents[1] / "alembic" / "versions" / "pc20261214_obligation_plugin_reminders.py"
    spec = importlib.util.spec_from_file_location("pc20261214_obligation_plugin_reminders_under_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture
async def schema_conn(pg_url):
    engine = create_async_engine(pg_url, poolclass=NullPool, future=True)
    schema = f"pcopr_{uuid.uuid4().hex[:12]}"
    conn = await engine.connect()
    try:
        await conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        await conn.exec_driver_sql(f'SET search_path TO "{schema}", public')
        await conn.commit()
        yield conn, schema
    finally:
        try:
            await conn.rollback()
        except Exception:
            pass
        try:
            await conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await conn.commit()
        except Exception:
            pass
        await conn.close()
        await engine.dispose()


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


async def _has_table(conn, schema) -> bool:
    return bool(
        (
            await conn.execute(
                text(f"SELECT to_regclass(quote_ident(:s) || '.{TABLE}') IS NOT NULL"),
                {"s": schema},
            )
        ).scalar()
    )


async def _indexes(conn, schema) -> dict[str, str]:
    rows = await conn.execute(
        text("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = :s AND tablename = :t"),
        {"s": schema, "t": TABLE},
    )
    return {r[0]: r[1] for r in rows}


async def _count(conn) -> int:
    return (await conn.execute(text(f"SELECT count(*) FROM {TABLE}"))).scalar()


async def _add(conn, user_id, key="period:1", milestone="7d", source="billing") -> None:
    await conn.execute(
        text(
            f"INSERT INTO {TABLE} (user_id, source, item_key, milestone, created_at)"
            " VALUES (:u, :s, :k, :m, now())"
        ),
        {"u": user_id, "s": source, "k": key, "m": milestone},
    )
    await conn.commit()


async def _users(conn) -> None:
    await conn.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY)")
    await conn.execute(text("INSERT INTO users VALUES (1), (2)"))
    await conn.commit()


async def test_round_trip_idempotency_key_and_user_cascade(schema_conn):
    conn, schema = schema_conn
    await _users(conn)

    await _run(conn, "upgrade")
    assert await _has_table(conn, schema)
    indexes = await _indexes(conn, schema)
    assert "UNIQUE" in indexes["uq_obligation_plugin_reminder"]
    assert "(user_id, source, item_key, milestone)" in indexes["uq_obligation_plugin_reminder"]

    await _add(conn, 1)
    # Each of the four parts of the key distinguishes a row.
    await _add(conn, 2)
    await _add(conn, 1, key="period:2")
    await _add(conn, 1, milestone="3d")
    await _add(conn, 1, source="other")
    # The same reminder twice is refused: that is the idempotency.
    with pytest.raises(IntegrityError):
        await _add(conn, 1)
    await conn.rollback()
    # A reminder without an owner cannot exist.
    with pytest.raises(IntegrityError):
        await _add(conn, None, key="period:3")
    await conn.rollback()

    await conn.execute(text("DELETE FROM users WHERE id = 1"))
    await conn.commit()
    assert await _count(conn) == 1

    await _run(conn, "downgrade")
    assert not await _has_table(conn, schema)
    # The rest of the schema is untouched by the reverse path.
    assert (await conn.execute(text("SELECT count(*) FROM users"))).scalar() == 1

    await _run(conn, "upgrade")
    assert await _has_table(conn, schema)
    assert await _count(conn) == 0


async def test_upgrade_over_an_existing_table_is_a_no_op(schema_conn):
    """A fresh install's baseline already built the table from the models."""
    conn, _schema = schema_conn
    await _users(conn)
    await _run(conn, "upgrade")
    await _add(conn, 1)

    await _run(conn, "upgrade")
    assert await _count(conn) == 1


async def test_downgrade_without_the_table_is_a_no_op(schema_conn):
    conn, schema = schema_conn
    await _users(conn)
    await _run(conn, "downgrade")
    assert not await _has_table(conn, schema)


async def test_migration_and_model_describe_the_same_table(schema_conn):
    """The baseline builds the table from the MODEL on a fresh install, the
    migration on an existing one. Both must yield the same columns, the same
    unique key and the same delete rule."""
    conn, schema = schema_conn
    await _users(conn)
    await _run(conn, "upgrade")
    rows = await conn.execute(
        text(
            "SELECT column_name, is_nullable, character_maximum_length"
            " FROM information_schema.columns WHERE table_schema = :s AND table_name = :t"
        ),
        {"s": schema, "t": TABLE},
    )
    migrated = {r[0]: (r[1] == "YES", r[2]) for r in rows}

    from sqlalchemy import UniqueConstraint

    from models.database import ObligationPluginReminder

    table = ObligationPluginReminder.__table__
    modelled = {c.name: (bool(c.nullable), getattr(c.type, "length", None)) for c in table.columns}
    assert migrated == modelled

    indexes = await _indexes(conn, schema)
    assert set(indexes) == {f"{TABLE}_pkey", "uq_obligation_plugin_reminder"}
    (unique,) = [c for c in table.constraints if isinstance(c, UniqueConstraint)]
    assert unique.name == "uq_obligation_plugin_reminder"
    assert [c.name for c in unique.columns] == ["user_id", "source", "item_key", "milestone"]
    assert not table.indexes

    rule = (
        await conn.execute(
            text(
                "SELECT confdeltype FROM pg_constraint WHERE contype = 'f'"
                " AND conrelid = to_regclass(quote_ident(:s) || '." + TABLE + "')"
            ),
            {"s": schema},
        )
    ).scalar()
    assert rule in ("c", b"c")  # CASCADE, as the model's ondelete says
    (fk,) = table.foreign_keys
    assert fk.ondelete == "CASCADE"


def test_revision_continues_the_single_head():
    from alembic.script import ScriptDirectory

    import services.database as _db

    mig = _load_migration()
    assert mig.revision == "pc20261214_obl_plugin_rem"
    assert mig.down_revision == "pc20261203_telephony_calls"
    assert len(mig.revision) <= 32, "alembic_version.version_num is VARCHAR(32)"
    script = ScriptDirectory(str(Path(_db.__file__).resolve().parents[1] / "alembic"))
    heads = script.get_heads()
    # One head, and this revision on the path to it (a later migration, #1753,
    # chains after it -- being the head itself is not the invariant).
    assert len(heads) == 1, heads
    assert mig.revision in {r.revision for r in script.iterate_revisions(heads[0], "base")}
