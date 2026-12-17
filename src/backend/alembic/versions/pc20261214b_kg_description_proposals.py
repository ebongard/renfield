"""kg_description_proposals: owner-approved descriptions for shared entities (#1753).

A description / extra types a private source suggests for an entity that is
shared more widely than the source is kept here for the source's owner to
approve or reject (docs/design/kg-description-proposals.md). New table, no
backfill. Not an atom: no tier, no embedding.

Revision ID: pc20261214b_kg_desc_proposals
Revises: pc20261214_obl_plugin_rem
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "pc20261214b_kg_desc_proposals"
down_revision = "pc20261214_obl_plugin_rem"
branch_labels = None
depends_on = None

TABLE = "kg_description_proposals"


def _has_table() -> bool:
    """A fresh install's baseline runs ``create_all`` and already has the table."""
    return TABLE in sa.inspect(op.get_bind()).get_table_names()


def upgrade() -> None:
    if _has_table():
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("entity_id", sa.Integer, sa.ForeignKey("kg_entities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("proposed_description", sa.Text, nullable=True),
        sa.Column("proposed_types", postgresql.JSONB, nullable=False, server_default="[]"),
        sa.Column("source_kind", sa.String(16), nullable=False),
        sa.Column("document_id", sa.Integer, sa.ForeignKey("documents.id", ondelete="CASCADE"), nullable=True),
        sa.Column(
            "conversation_id", sa.Integer,
            sa.ForeignKey("conversations.id", ondelete="CASCADE"), nullable=True,
        ),
        sa.Column("rejected_digests", postgresql.JSONB, nullable=False, server_default="[]"),
        sa.Column("source_tier", sa.Integer, nullable=False, server_default="0"),
        sa.Column("entity_tier_at_capture", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime, nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime, nullable=False, server_default=sa.text("now()")),
        sa.Column("resolved_at", sa.DateTime, nullable=True),
        sa.Column(
            "resolved_by_user_id", sa.Integer,
            sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
        ),
    )
    op.create_index("ix_kg_description_proposals_user_status", TABLE, ["user_id", "status"])
    op.create_index("ix_kg_description_proposals_entity_id", TABLE, ["entity_id"])
    op.create_index("ix_kg_description_proposals_document_id", TABLE, ["document_id"])
    op.create_index("ix_kg_description_proposals_conversation_id", TABLE, ["conversation_id"])
    op.create_index(
        "uq_kg_description_proposals_pending", TABLE, ["user_id", "entity_id"],
        unique=True, postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    if _has_table():
        op.drop_table(TABLE)
