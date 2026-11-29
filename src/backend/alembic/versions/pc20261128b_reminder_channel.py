"""reminders.delivery_channel: a reminder may ring its owner instead of a notification (#1683, Phase 4).

Additive, nullable, no backfill: NULL = notification, exactly as before.

Revision ID: pc20261128b_reminder_channel
Revises: pc20261128_user_call_number
"""

import sqlalchemy as sa
from alembic import op

revision = "pc20261128b_reminder_channel"
down_revision = "pc20261128_user_call_number"
branch_labels = None
depends_on = None


def _has_column(name: str) -> bool:
    insp = sa.inspect(op.get_bind())
    return name in {c["name"] for c in insp.get_columns("reminders")}


def upgrade() -> None:
    if not _has_column("delivery_channel"):
        op.add_column("reminders", sa.Column("delivery_channel", sa.String(20), nullable=True))


def downgrade() -> None:
    if _has_column("delivery_channel"):
        op.drop_column("reminders", "delivery_channel")
