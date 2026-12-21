"""Addressee ownership of ingested documents (#1850).

Additive changes, no backfill (the backfill is the separate, approved
``bin/backfill_document_addressee_ownership.py``):

* ``atom_permission_grants`` -- a grant to every user whose role holds a
  permission, evaluated at query time by ``circle_sql`` (so it follows the role:
  a former admin loses access with the same statement);
* ``atom_explicit_grants.origin`` -- NULL for the existing (share-derived) grants,
  ``'addressee'`` for a co-addressee grant, which a document move and a share
  revoke keep;
* ``documents.addressee_owner_id`` -- the owner the addressee rule last gave the
  document; a later difference means it was moved by hand;
* ``documents.ingest_owner_id`` -- who delivered the document (the provisional
  owner), the addressee rule's fallback owner; SET NULL when the user goes;
* ``documents.addressee_hold`` -- why the rule holds a document where it is
  (``'target_duplicate'``), so a re-run does not retry the move;
* ``users.addressee_aliases`` -- further names an admin maintains per person
  (JSONB list, ``'[]'`` for every existing user);
* ``document_addressee_reviews`` -- one review row per document whose addressee
  is ambiguous (ids and a reason code only).

Idempotency: a fresh install's baseline builds the current models, so every
step checks first. Fully transactional (transaction_per_migration). Downgrade
drops everything in reverse order; neither new table is referenced by anything.

Revision ID: pc20261220b_addressee_ownership
Revises: pc20261220_post_ingest_marker
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "pc20261220b_addressee_ownership"
down_revision = "pc20261220_post_ingest_marker"
branch_labels = None
depends_on = None

TABLE = "atom_permission_grants"
REVIEWS = "document_addressee_reviews"
FK_NAME = "fk_documents_addressee_owner_id_users"
INGEST_FK_NAME = "fk_documents_ingest_owner_id_users"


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
    if "ingest_owner_id" not in _columns("documents"):
        op.add_column("documents", sa.Column("ingest_owner_id", sa.Integer(), nullable=True))
        op.create_foreign_key(
            INGEST_FK_NAME, "documents", "users", ["ingest_owner_id"], ["id"], ondelete="SET NULL",
        )
    if "addressee_hold" not in _columns("documents"):
        op.add_column("documents", sa.Column("addressee_hold", sa.String(32), nullable=True))
    if "addressee_aliases" not in _columns("users"):
        op.add_column("users", sa.Column(
            "addressee_aliases", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb"),
        ))
    if REVIEWS not in _tables():
        op.create_table(
            REVIEWS,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "document_id", sa.Integer(),
                sa.ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, unique=True,
            ),
            sa.Column("reason", sa.String(32), nullable=False),
            sa.Column("candidate_user_ids", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
            sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
            sa.Column(
                "resolved_user_id", sa.Integer(),
                sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
            ),
            sa.Column(
                "resolved_by", sa.Integer(),
                sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
            ),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")),
            sa.Column("resolved_at", sa.DateTime(), nullable=True),
        )


def downgrade() -> None:
    if REVIEWS in _tables():
        op.drop_table(REVIEWS)
    if "addressee_aliases" in _columns("users"):
        op.drop_column("users", "addressee_aliases")
    if "addressee_hold" in _columns("documents"):
        op.drop_column("documents", "addressee_hold")
    for column in ("ingest_owner_id", "addressee_owner_id"):
        if column in _columns("documents"):
            # Drop whatever FK sits on the column (a fresh install names it by
            # the default convention, an upgraded one by FK_NAME / INGEST_FK_NAME).
            for fk in sa.inspect(op.get_bind()).get_foreign_keys("documents"):
                if fk.get("constrained_columns") == [column] and fk.get("name"):
                    op.drop_constraint(fk["name"], "documents", type_="foreignkey")
            op.drop_column("documents", column)
    if "origin" in _columns("atom_explicit_grants"):
        op.drop_column("atom_explicit_grants", "origin")
    if TABLE in _tables():
        op.drop_table(TABLE)
