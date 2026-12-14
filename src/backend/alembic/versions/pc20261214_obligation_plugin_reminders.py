"""obligation_plugin_reminders: reminder ledger for obligations a plugin contributes (#1748).

Additive, no backfill. One row per (user, source, item_key, milestone): the
deadline notifier's idempotency key for an obligation that has no
``document_facts`` row. ``obligation_acknowledgements`` cannot hold it — its
``document_fact_id`` is NOT NULL with a foreign key.

Revision ID: pc20261214_obl_plugin_rem
Revises: pc20261203_telephony_calls
"""
import sqlalchemy as sa
from alembic import op

revision = "pc20261214_obl_plugin_rem"
down_revision = "pc20261203_telephony_calls"
branch_labels = None
depends_on = None

TABLE = "obligation_plugin_reminders"


def _has_table() -> bool:
    """A fresh install's baseline runs ``create_all`` from the CURRENT models
    and already built it. Qualified with current_schema(), as in
    ``pc20261111_push_subscriptions``."""
    return bool(op.get_bind().execute(sa.text(
        "SELECT to_regclass(quote_ident(current_schema()) || '.' || :t) IS NOT NULL"
    ), {"t": TABLE}).scalar())


def upgrade() -> None:
    if _has_table():
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("item_key", sa.String(128), nullable=False),
        sa.Column("milestone", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint(
            "user_id", "source", "item_key", "milestone",
            name="uq_obligation_plugin_reminder",
        ),
    )


def downgrade() -> None:
    if _has_table():
        op.drop_table(TABLE)
