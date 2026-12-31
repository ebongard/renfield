"""simba_ingest_proposals: what an upload was sent as, to look it up in the portal.

Two nullable columns, no backfill: a row without them stays as it is. The unique
index now covers an upload under way as well as a pending proposal. Idempotent (a fresh install's baseline builds the current models).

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
OPEN, PENDING = "uq_simba_ingest_proposals_open_doc", "uq_simba_ingest_proposals_pending_doc"
COLUMNS = (("upload_started_at", sa.DateTime()), ("upload_description", sa.String(100)))


def _present() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade() -> None:
    present = _present()
    for name, kind in COLUMNS:
        if name not in present:
            op.add_column(TABLE, sa.Column(name, kind, nullable=True))
    # One open row per document: the newest upload under way stays, for its owner to
    # settle. Next to it a pending proposal would be the second upload, and an older
    # upload would keep the index from being built.
    op.execute(
        f"UPDATE {TABLE} p SET status = 'rejected' WHERE p.status IN ('pending', 'uploading') AND EXISTS "
        f"(SELECT 1 FROM {TABLE} u WHERE u.document_id = p.document_id AND u.status = 'uploading' "
        f"AND (p.status = 'pending' OR u.id > p.id))"
    )
    op.execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS {OPEN} ON {TABLE} (document_id) "
        "WHERE status IN ('pending', 'uploading')"
    )
    op.execute(f"DROP INDEX IF EXISTS {PENDING}")


def downgrade() -> None:
    op.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {PENDING} ON {TABLE} (document_id) WHERE status = 'pending'")
    op.execute(f"DROP INDEX IF EXISTS {OPEN}")
    present = _present()
    for name, _ in COLUMNS:
        if name in present:
            op.drop_column(TABLE, name)
