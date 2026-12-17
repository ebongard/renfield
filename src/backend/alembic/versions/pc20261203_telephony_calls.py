"""telephony_calls: calls Renfield answered itself, note + transcript (#1696, Telefonie Phase 5).

Additive, no backfill. Rows expire after TELEPHONY_AGENT_RETENTION_DAYS (cleanup task).

Revision ID: pc20261203_telephony_calls
Revises: pc20261130_peer_tier_floor
"""
import sqlalchemy as sa
from alembic import op

revision = "pc20261203_telephony_calls"
down_revision = "pc20261130_peer_tier_floor"
branch_labels = None
depends_on = None


def _has_table() -> bool:
    return "telephony_calls" in sa.inspect(op.get_bind()).get_table_names()


def upgrade() -> None:
    if _has_table():
        return
    op.create_table(
        "telephony_calls",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("call_id", sa.String(64), nullable=False, unique=True),
        sa.Column("line", sa.String(32), nullable=True),
        sa.Column("caller", sa.String(32), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")),
        sa.Column("ended_at", sa.DateTime(), nullable=True),
        sa.Column("end_reason", sa.String(24), nullable=True),
        sa.Column("note", sa.JSON(), nullable=True),
        sa.Column("transcript", sa.JSON(), nullable=False, server_default=sa.text("'[]'::json")),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_telephony_calls_expires_at", "telephony_calls", ["expires_at"])


def downgrade() -> None:
    if _has_table():
        op.drop_index("ix_telephony_calls_expires_at", table_name="telephony_calls")
        op.drop_table("telephony_calls")
