"""email_triage_items: verdicts on attachments of a triaged mailbox.

One new table, no backfill. Idempotent: a fresh install's baseline builds the
current models. Fully transactional; nothing references the table.

Revision ID: pc20261228_email_triage
Revises: pc20261220b_addressee_ownership
"""
import sqlalchemy as sa
from alembic import op

revision = "pc20261228_email_triage"
down_revision = "pc20261220b_addressee_ownership"
branch_labels = None
depends_on = None

TABLE = "email_triage_items"


def _exists() -> bool:
    return TABLE in sa.inspect(op.get_bind()).get_table_names()


def upgrade() -> None:
    if _exists():
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("mailbox_id", sa.String(120), nullable=False),
        sa.Column("message_key", sa.String(64), nullable=False),
        sa.Column("attachment_sha256", sa.String(64), nullable=False),
        sa.Column("owner_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("verdict", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("message_id", sa.String(998), nullable=True),
        sa.Column("sender", sa.String(500), nullable=True),
        sa.Column("subject", sa.String(998), nullable=True),
        sa.Column("filename", sa.String(), nullable=True),
        sa.Column(
            "document_id", sa.Integer(),
            sa.ForeignKey("documents.id", ondelete="SET NULL"), nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(), nullable=True),
        sa.Column("resolved_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.UniqueConstraint(
            "mailbox_id", "message_key", "attachment_sha256", name="uq_email_triage_mailbox_msg_attachment",
        ),
    )
    op.create_index("ix_email_triage_items_status", TABLE, ["status"])
    op.create_index("ix_email_triage_items_attachment_sha256", TABLE, ["attachment_sha256"])


def downgrade() -> None:
    if _exists():
        op.drop_table(TABLE)
