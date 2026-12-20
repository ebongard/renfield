"""Addressee ownership of ingested documents (#1850).

Three additive changes, no backfill (the backfill is the separate, approved
``bin/backfill_document_addressee_ownership.py``):

* ``atom_permission_grants`` -- a grant to every user whose role holds a
  permission, evaluated at query time by ``circle_sql`` (so it follows the role:
  a former admin loses access with the same statement);
* ``atom_explicit_grants.origin`` -- NULL for the existing (share-derived) grants,
  ``'addressee'`` for a co-addressee grant, which a document move and a share
  revoke keep;
* ``documents.addressee_owner_id`` -- the owner the addressee rule last gave the
  document; a later difference means it was moved by hand.

Idempotency: a fresh install's baseline builds the current models, so every
step checks first. Fully transactional (transaction_per_migration). Downgrade
drops the three in reverse order; the dropped table only references ``atoms``,
nothing references it.

Revision ID: pc20261220b_addressee_ownership
Revises: pc20261220_post_ingest_marker
"""
import sqlalchemy as sa
from alembic import op

revision = "pc20261220b_addressee_ownership"
down_revision = "pc20261220_post_ingest_marker"
branch_labels = None
depends_on = None

TABLE = "atom_permission_grants"
FK_NAME = "fk_documents_addressee_owner_id_users"


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if TABLE not in _tables():
        op.create_table(
            TABLE,
            sa.Column(
                "atom_id", sa.String(36),
                sa.ForeignKey("atoms.atom_id", ondelete="CASCADE"), primary_key=True,
            ),
            sa.Column("permission", sa.String(64), primary_key=True),
            sa.Column("granted_at", sa.DateTime(), nullable=True),
        )
    if "origin" not in _columns("atom_explicit_grants"):
        op.add_column("atom_explicit_grants", sa.Column("origin", sa.String(32), nullable=True))
    if "addressee_owner_id" not in _columns("documents"):
        op.add_column("documents", sa.Column("addressee_owner_id", sa.Integer(), nullable=True))
        op.create_foreign_key(
            FK_NAME, "documents", "users", ["addressee_owner_id"], ["id"], ondelete="SET NULL",
        )


def downgrade() -> None:
    if "addressee_owner_id" in _columns("documents"):
        # Drop whatever FK sits on the column (a fresh install names it by the
        # default convention, an upgraded one by FK_NAME).
        for fk in sa.inspect(op.get_bind()).get_foreign_keys("documents"):
            if fk.get("constrained_columns") == ["addressee_owner_id"] and fk.get("name"):
                op.drop_constraint(fk["name"], "documents", type_="foreignkey")
        op.drop_column("documents", "addressee_owner_id")
    if "origin" in _columns("atom_explicit_grants"):
        op.drop_column("atom_explicit_grants", "origin")
    if TABLE in _tables():
        op.drop_table(TABLE)
