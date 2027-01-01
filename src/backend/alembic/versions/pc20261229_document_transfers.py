"""document_transfers: documents moving to a paired instance.

One new table and two nullable columns, no backfill. Idempotent: a fresh install's baseline builds the
current models. Fully transactional; nothing references the table.

Revision ID: pc20261229_document_transfers
Revises: pc20261228_email_triage
"""
import sqlalchemy as sa
from alembic import op

revision = "pc20261229_document_transfers"
down_revision = "pc20261228_email_triage"
branch_labels = None
depends_on = None

TABLE = "document_transfers"
COLUMNS = (("documents", "post_ingest_failures", sa.Integer), ("kg_relations", "other_sources", sa.Boolean))


def _exists() -> bool:
    return TABLE in sa.inspect(op.get_bind()).get_table_names()


def _has(table: str, column: str) -> bool:
    return column in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    for table, column, kind in COLUMNS:
        if not _has(table, column):
            op.add_column(table, sa.Column(column, kind(), nullable=True))
    if _exists():
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("document_id", sa.Integer(), sa.ForeignKey("documents.id", ondelete="SET NULL"), nullable=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("ingest_owner_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "triage_item_id", sa.Integer(),
            sa.ForeignKey("email_triage_items.id", ondelete="SET NULL"), nullable=True,
        ),
        sa.Column("peer_user_id", sa.Integer(), sa.ForeignKey("peer_users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("error", sa.String(80), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    for column in ("document_id", "user_id", "status"):
        op.create_index(f"ix_document_transfers_{column}", TABLE, [column])


def downgrade() -> None:
    if _exists():
        op.drop_table(TABLE)
    for table, column, _ in COLUMNS:
        if _has(table, column):
            op.drop_column(table, column)
