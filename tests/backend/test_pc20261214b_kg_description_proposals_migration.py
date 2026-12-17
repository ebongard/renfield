"""Real-Postgres tests for ``pc20261214b_kg_desc_proposals`` (#1753).

Harness as in ``test_pc20261126_kg_contact_points_migration.py``: a throwaway
schema with the pre-migration shape of the referenced tables, and the real
``upgrade()`` / ``downgrade()`` bound to a MigrationContext.

What must hold:
- it chains after ``pc20261214_obl_plugin_rem`` and is the single head;
- upgrade creates the table; a bare INSERT gets status, empty lists, timestamps;
- one PENDING row per (owner, entity), closed rows may repeat;
- every source reference deletes the row with it (FK CASCADE), the delete rules
  equal the model's;
- upgrade -> downgrade -> upgrade is clean, a second upgrade is a no-op.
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

TABLE = "kg_description_proposals"


def _load_migration():
    import services.database as _db

    path = (Path(_db.__file__).resolve().parents[1] / "alembic" / "versions"
            / "pc20261214b_kg_description_proposals.py")
    spec = importlib.util.spec_from_file_location("pc20261214b_under_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module, path.parent.parent


@pytest.fixture
async def schema_conn(pg_url):
    schema = f"pc1753_{uuid.uuid4().hex[:12]}"
    setup = create_async_engine(pg_url, poolclass=NullPool, future=True)
    async with setup.connect() as c:
        await c.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        await c.commit()
    await setup.dispose()
    # The test schema ALONE on the search_path (``public`` already has the table).
    engine = create_async_engine(
        pg_url, poolclass=NullPool, future=True,
        connect_args={"server_settings": {"search_path": f'"{schema}"'}},
    )
    conn = await engine.connect()
    try:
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


_PRE_DDL = [
    "CREATE TABLE users (id SERIAL PRIMARY KEY)",
    "CREATE TABLE documents (id SERIAL PRIMARY KEY)",
    "CREATE TABLE conversations (id SERIAL PRIMARY KEY)",
    "CREATE TABLE kg_entities (id SERIAL PRIMARY KEY)",
]


async def _setup(conn) -> dict[str, int]:
    for stmt in _PRE_DDL:
        await conn.exec_driver_sql(stmt)
    ids = {}
    for name in ("users", "documents", "conversations", "kg_entities"):
        ids[name] = (await conn.execute(text(f"INSERT INTO {name} DEFAULT VALUES RETURNING id"))).scalar()
    await conn.commit()
    return ids


async def _run(conn, direction: str) -> None:
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext

    mig, _ = _load_migration()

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
    try:
        await conn.run_sync(_apply)
    except Exception:
        await conn.rollback()
        raise
    await conn.commit()


async def _has_table(conn, schema) -> bool:
    return bool((await conn.execute(text(
        "SELECT 1 FROM information_schema.tables WHERE table_schema = :s AND table_name = :t"),
        {"s": schema, "t": TABLE})).first())


async def _insert(conn, ids, *, status: str | None = None, document: bool = False) -> int:
    return (await conn.execute(text(
        f"INSERT INTO {TABLE} (user_id, entity_id, source_kind, document_id, conversation_id"
        + (", status" if status else "") + ") VALUES (:u, :e, :k, :d, :c"
        + (", :s" if status else "") + ") RETURNING id"),
        {"u": ids["users"], "e": ids["kg_entities"], "k": "document" if document else "turn",
         "d": ids["documents"] if document else None,
         "c": None if document else ids["conversations"], **({"s": status} if status else {})},
    )).scalar()


def test_builds_on_the_single_head():
    from alembic.script import ScriptDirectory

    mig, alembic_dir = _load_migration()
    assert mig.down_revision == "pc20261214_obl_plugin_rem"
    assert len(mig.revision) <= 32, "alembic_version.version_num is VARCHAR(32)"
    script = ScriptDirectory(str(alembic_dir))
    heads = script.get_heads()
    assert len(heads) == 1, heads
    assert mig.revision in {r.revision for r in script.iterate_revisions(heads[0], "base")}


async def test_upgrade_defaults_and_one_pending_per_owner_and_entity(schema_conn):
    conn, schema = schema_conn
    ids = await _setup(conn)
    await _run(conn, "upgrade")
    assert await _has_table(conn, schema)

    pid = await _insert(conn, ids)
    row = (await conn.execute(text(
        f"SELECT status, proposed_description IS NULL, proposed_types::text, rejected_digests::text, "
        f"source_tier, entity_tier_at_capture, created_at IS NOT NULL, updated_at IS NOT NULL, "
        f"resolved_at IS NULL FROM {TABLE} WHERE id = :i"), {"i": pid})).one()
    assert tuple(row) == ("pending", True, "[]", "[]", 0, 0, True, True, True)
    indexes = set((await conn.execute(text(
        "SELECT indexname FROM pg_indexes WHERE schemaname = :s AND tablename = :t"),
        {"s": schema, "t": TABLE})).scalars().all())
    assert {"uq_kg_description_proposals_pending", "ix_kg_description_proposals_user_status",
            "ix_kg_description_proposals_entity_id", "ix_kg_description_proposals_document_id",
            "ix_kg_description_proposals_conversation_id"} <= indexes
    # Closed rows may repeat (negative control for the partial index) ...
    await _insert(conn, ids, status="rejected")
    await _insert(conn, ids, status="rejected")
    await conn.commit()
    # ... a second OPEN one may not.
    with pytest.raises(IntegrityError):
        await _insert(conn, ids)
    await conn.rollback()


async def test_delete_rules_match_the_model_and_cascade(schema_conn):
    from models.database import KgDescriptionProposal

    conn, schema = schema_conn
    ids = await _setup(conn)
    await _run(conn, "upgrade")

    live = dict((await conn.execute(text(
        "SELECT a.attname, c.confdeltype::text FROM pg_constraint c "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1] "
        "WHERE c.contype = 'f' AND c.conrelid = to_regclass(:t)"),
        {"t": f'"{schema}".{TABLE}'})).all())
    codes = {"CASCADE": "c", "SET NULL": "n", None: "a"}
    model = {
        fk.parent.name: codes[fk.ondelete]
        for fk in KgDescriptionProposal.__table__.foreign_keys
    }
    assert live == model
    assert model == {"user_id": "c", "entity_id": "c", "document_id": "c",
                     "conversation_id": "c", "resolved_by_user_id": "n"}

    by_turn = await _insert(conn, ids)
    await conn.execute(text(f"UPDATE {TABLE} SET status = 'approved' WHERE id = :i"), {"i": by_turn})
    by_doc = await _insert(conn, ids, document=True)
    await conn.commit()

    async def _alive() -> set[int]:
        return set((await conn.execute(text(f"SELECT id FROM {TABLE}"))).scalars().all())

    await conn.execute(text("DELETE FROM documents"))
    assert await _alive() == {by_turn}
    await conn.execute(text("DELETE FROM conversations"))
    assert await _alive() == set()
    await conn.rollback()

    # Entity and owner take their rows along too.
    for parent in ("kg_entities", "users"):
        assert await _alive() == {by_turn, by_doc}
        await conn.execute(text(f"DELETE FROM {parent}"))
        assert await _alive() == set()
        await conn.rollback()


async def test_round_trip_is_clean_and_idempotent(schema_conn):
    conn, schema = schema_conn
    ids = await _setup(conn)
    await _run(conn, "upgrade")
    await _insert(conn, ids)
    await conn.commit()
    await _run(conn, "downgrade")
    assert not await _has_table(conn, schema)
    # The referenced rows are untouched by the reverse path.
    for name in ("users", "documents", "conversations", "kg_entities"):
        assert (await conn.execute(text(f"SELECT count(*) FROM {name}"))).scalar() == 1
    await _run(conn, "upgrade")
    await _run(conn, "upgrade")  # the fresh-install case: the table is already there
    assert await _has_table(conn, schema)
    assert (await conn.execute(text(f"SELECT count(*) FROM {TABLE}"))).scalar() == 0
