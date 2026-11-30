"""peer_users.granted_tier: a federation pairing never grants tier 0 ("self").

Tier 0 is owner-only. A pairing at 0 would open everything the owner keeps for
themselves to another instance. The routes and the pairing service refuse it;
this CHECK makes the database refuse it too.

A row that already holds 0 (none on either instance at 2026-11-30) is narrowed
to 4, the narrowest grant, before the constraint goes on — fail closed. The
downgrade drops the constraint only; it cannot know which rows were narrowed.

Revision ID: pc20261130_peer_tier_floor
Revises: pc20261128b_reminder_channel
"""

import sqlalchemy as sa
from alembic import op

revision = "pc20261130_peer_tier_floor"
down_revision = "pc20261128b_reminder_channel"
branch_labels = None
depends_on = None

_TABLE = "peer_users"
_CHECK = "ck_peer_users_granted_tier"


def _has_check() -> bool:
    return bool(op.get_bind().execute(sa.text(
        "SELECT 1 FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid "
        "JOIN pg_namespace n ON n.oid = t.relnamespace "
        "WHERE n.nspname = current_schema() AND t.relname = :t AND c.conname = :c"),
        {"t": _TABLE, "c": _CHECK}).scalar())


def upgrade() -> None:
    narrowed = op.get_bind().execute(sa.text(
        "UPDATE peer_users SET granted_tier = 4 WHERE granted_tier < 1 OR granted_tier > 4"
    )).rowcount
    if narrowed:
        print(f"pc20261130_peer_tier_floor: narrowed {narrowed} pairing(s) to tier 4")
    if not _has_check():
        op.create_check_constraint(_CHECK, _TABLE, "granted_tier BETWEEN 1 AND 4")


def downgrade() -> None:
    if _has_check():
        op.drop_constraint(_CHECK, _TABLE, type_="check")
