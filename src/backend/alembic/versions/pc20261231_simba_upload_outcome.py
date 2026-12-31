"""simba_ingest_proposals: what an upload was sent as, to look it up in the portal.

Two nullable columns, no backfill: a row without them is looked up by file name
and creation time. Idempotent (a fresh install's baseline builds the current models).

Revision ID: pc20261231_simba_upload_outcome
Revises: pc20261229_document_transfers
"""
import sqlalchemy as sa
from alembic import op

revision = "pc20261231_simba_upload_outcome"
down_revision = "pc20261229_document_transfers"
branch_labels = None
depends_on = None

TABLE = "simba_ingest_proposals"
COLUMNS = (("upload_started_at", sa.DateTime()), ("upload_description", sa.String(100)))


def _present() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade() -> None:
    present = _present()
    for name, kind in COLUMNS:
        if name not in present:
            op.add_column(TABLE, sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    present = _present()
    for name, _ in COLUMNS:
        if name in present:
            op.drop_column(TABLE, name)
