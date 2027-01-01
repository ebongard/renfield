"""Real-Postgres tests for ``pc20261220b_addressee_ownership`` (#1850).

Harness as in ``test_pc20261214b_kg_description_proposals_migration.py``: a
throwaway schema with the pre-migration shape of the touched tables, and the
real ``upgrade()`` / ``downgrade()`` bound to a MigrationContext.

What must hold:
- it chains after ``pc20261220_post_ingest_marker`` and is the single head;
- upgrade adds ``atom_permission_grants`` (cascading with its atom), the NULL
  ``atom_explicit_grants.origin`` on existing rows, and
  ``documents.addressee_owner_id`` and ``documents.ingest_owner_id`` (both SET
  NULL when the user goes, as the model);
- it also adds ``documents.addressee_hold``, ``users.addressee_aliases``
  (``[]`` for every existing user) and ``document_addressee_reviews`` (one row
  per document, cascading with it, SET NULL on the users);
- upgrade -> downgrade -> upgrade is clean, existing rows survive, a second
  upgrade is a no-op (the fresh-install case).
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


def _load_migration():
    import services.database as _db

    path = (Path(_db.__file__).resolve().parents[1] / "alembic" / "versions"
            / "pc20261220b_addressee_ownership.py")
    spec = importlib.util.spec_from_file_location("pc20261220b_under_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module, path.parent.parent


@pytest.fixture
async def schema_conn(pg_url):
    schema = f"pc1850_{uuid.uuid4().hex[:12]}"
    setup = create_async_engine(pg_url, poolclass=NullPool, future=True)
    async with setup.connect() as c:
        await c.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        await c.commit()
    await setup.dispose()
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
    "CREATE TABLE atoms (atom_id VARCHAR(36) PRIMARY KEY)",
    "CREATE TABLE documents (id SERIAL PRIMARY KEY)",
    "CREATE TABLE atom_explicit_grants (atom_id VARCHAR(36) REFERENCES atoms(atom_id) ON DELETE CASCADE,"
    " granted_to_user_id INTEGER REFERENCES users(id), permission_level VARCHAR(16) NOT NULL,"
    " granted_by INTEGER NOT NULL REFERENCES users(id), granted_at TIMESTAMP,"
    " PRIMARY KEY (atom_id, granted_to_user_id))",
]


async def _setup(conn) -> int:
    for stmt in _PRE_DDL:
        await conn.exec_driver_sql(stmt)
    uid = (await conn.execute(text("INSERT INTO users DEFAULT VALUES RETURNING id"))).scalar()
    await conn.execute(text("INSERT INTO atoms VALUES ('a-1')"))
    await conn.execute(text("INSERT INTO documents DEFAULT VALUES"))
    await conn.execute(text(
        "INSERT INTO atom_explicit_grants VALUES ('a-1', :u, 'read', :u, now())"), {"u": uid})
    await conn.commit()
    return uid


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


async def _shape(conn, schema) -> tuple[bool, ...]:
    async def _col(table, col):
        return bool((await conn.execute(text(
            "SELECT 1 FROM information_schema.columns WHERE table_schema = :s "
            "AND table_name = :t AND column_name = :c"), {"s": schema, "t": table, "c": col})).first())

    async def _table(name):
        return bool((await conn.execute(text(
            "SELECT 1 FROM information_schema.tables WHERE table_schema = :s AND table_name = :t"),
            {"s": schema, "t": name})).first())
    return (
        await _table("atom_permission_grants"), await _col("atom_explicit_grants", "origin"),
        await _col("documents", "addressee_owner_id"), await _col("documents", "addressee_hold"),
        await _col("users", "addressee_aliases"), await _table("document_addressee_reviews"),
        await _col("documents", "ingest_owner_id"),
    )


ALL = (True,) * 7
NONE = (False,) * 7


def test_builds_on_the_single_head():
    from alembic.script import ScriptDirectory

    mig, alembic_dir = _load_migration()
    assert mig.down_revision == "pc20261220_post_ingest_marker"
    assert len(mig.revision) <= 32, "alembic_version.version_num is VARCHAR(32)"
    script = ScriptDirectory(str(alembic_dir))
    heads = script.get_heads()
    assert len(heads) == 1, heads
    assert mig.revision in {r.revision for r in script.iterate_revisions(heads[0], "base")}


async def test_upgrade_shape_and_delete_rules(schema_conn):
    from models.database import AtomPermissionGrant, Document, DocumentAddresseeReview

    conn, schema = schema_conn
    uid = await _setup(conn)
    await _run(conn, "upgrade")
    assert await _shape(conn, schema) == ALL
    # The existing grant is share-derived: origin NULL.
    assert (await conn.execute(text("SELECT origin FROM atom_explicit_grants"))).scalar() is None

    live = dict((await conn.execute(text(
        "SELECT c.conrelid::regclass::text || '.' || a.attname, c.confdeltype::text FROM pg_constraint c "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1] "
        "WHERE c.contype = 'f' AND c.conrelid IN (to_regclass('atom_permission_grants'), "
        "to_regclass('documents'), to_regclass('document_addressee_reviews'))"))).all())
    assert live == {
        "atom_permission_grants.atom_id": "c", "documents.addressee_owner_id": "n",
        "documents.ingest_owner_id": "n",
        "document_addressee_reviews.document_id": "c", "document_addressee_reviews.resolved_user_id": "n",
        "document_addressee_reviews.resolved_by": "n",
    }
    model = {fk.parent.name: fk.ondelete for fk in AtomPermissionGrant.__table__.foreign_keys}
    assert model == {"atom_id": "CASCADE"}
    assert Document.__table__.c.addressee_owner_id.foreign_keys.pop().ondelete == "SET NULL"
    assert Document.__table__.c.ingest_owner_id.foreign_keys.pop().ondelete == "SET NULL"
    reviews = {fk.parent.name: fk.ondelete for fk in DocumentAddresseeReview.__table__.foreign_keys}
    assert reviews == {"document_id": "CASCADE", "resolved_user_id": "SET NULL", "resolved_by": "SET NULL"}
    # Every existing user starts with no alias; one review per document.
    assert (await conn.execute(text("SELECT addressee_aliases FROM users"))).scalar() == []
    doc_id = (await conn.execute(text("SELECT id FROM documents"))).scalar()
    await conn.execute(text("INSERT INTO document_addressee_reviews (document_id, reason) VALUES (:d, 'x')"),
                       {"d": doc_id})
    row = (await conn.execute(text(
        "SELECT status, candidate_user_ids, created_at IS NOT NULL FROM document_addressee_reviews"))).one()
    assert tuple(row) == ("pending", [], True)
    with pytest.raises(IntegrityError):
        async with conn.begin_nested():
            await conn.execute(text(
                "INSERT INTO document_addressee_reviews (document_id, reason) VALUES (:d, 'y')"), {"d": doc_id})
    await conn.execute(text("DELETE FROM document_addressee_reviews"))

    await conn.execute(text("INSERT INTO atom_permission_grants VALUES ('a-1', 'admin', now())"))
    await conn.execute(text("UPDATE documents SET addressee_owner_id = :u, ingest_owner_id = :u"), {"u": uid})
    await conn.commit()
    await conn.execute(text("DELETE FROM atom_explicit_grants"))
    await conn.execute(text("DELETE FROM users"))
    assert tuple((await conn.execute(text(
        "SELECT addressee_owner_id, ingest_owner_id FROM documents"))).one()) == (None, None)
    await conn.execute(text("DELETE FROM atoms"))
    assert (await conn.execute(text("SELECT count(*) FROM atom_permission_grants"))).scalar() == 0
    await conn.rollback()


async def test_round_trip_is_clean_and_idempotent(schema_conn):
    conn, schema = schema_conn
    await _setup(conn)
    await _run(conn, "upgrade")
    await conn.execute(text("INSERT INTO atom_permission_grants VALUES ('a-1', 'admin', now())"))
    await conn.commit()
    await _run(conn, "downgrade")
    assert await _shape(conn, schema) == NONE
    for table in ("users", "atoms", "documents", "atom_explicit_grants"):
        assert (await conn.execute(text(f"SELECT count(*) FROM {table}"))).scalar() == 1, table
    await _run(conn, "upgrade")
    await _run(conn, "upgrade")
    assert await _shape(conn, schema) == ALL
