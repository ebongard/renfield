"""documents.post_ingest_completed_at: durable marker for the post-ingest chain (#1827).

The chain (KG -> Schicht A facts/title/date -> Paperless filing) runs as a
background task after a document reaches 'completed'. A rollout or crash in the
middle lost it without a trace. The new column records that the chain finished;
the document worker's catch-up sweep re-runs it for completed documents whose
marker is NULL.

Backfill: every document that is already 'completed' gets the marker set to its
``processed_at`` (``created_at`` when that is missing). Those documents ran the
chain when they were processed; which of them lost it cannot be told from the
database (a document can legitimately end with no facts, Schicht A may be off on
an instance, meeting transcripts are skipped by design). Leaving them NULL would
make the sweep re-parse and re-extract the whole corpus after the deploy. The
marker is honest from this revision on.

Idempotency: a fresh install's baseline builds the column from the current
models, so the column is only added (and backfilled) when it is missing. Fully
transactional (transaction_per_migration).

Revision ID: pc20261220_post_ingest_marker
Revises: pc20261214b_kg_desc_proposals
"""
import sqlalchemy as sa
from alembic import op

revision = "pc20261220_post_ingest_marker"
down_revision = "pc20261214b_kg_desc_proposals"
branch_labels = None
depends_on = None

COLUMN = "post_ingest_completed_at"


def _has_column() -> bool:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("documents")}
    return COLUMN in cols


def upgrade() -> None:
    if _has_column():
        return
    op.add_column("documents", sa.Column(COLUMN, sa.DateTime(), nullable=True))
    op.execute(
        sa.text(
            f"UPDATE documents SET {COLUMN} = COALESCE(processed_at, created_at, now()) "
            "WHERE status = 'completed'"
        )
    )


def downgrade() -> None:
    if _has_column():
        op.drop_column("documents", COLUMN)
