"""The semantic duplicate check is scoped to the recipient (#1754).

Real PG with pgvector. Like the hash key (which contains ``target_user_id``)
the similarity search compares a notification only with earlier ones for the
SAME recipient; a broadcast only with broadcasts. Unscoped, a per-user sender
reached only the first of several users with near-identical texts.
``semantic_dedup_on`` (conftest) makes every text look like every other.
"""
from __future__ import annotations

import pytest
from sqlalchemy import text

from models.database import Role, User
from services.notification_service import NotificationService

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

_KW = dict(event_type="test.semantic", source="test", urgency="info")


async def _user(db, name: str) -> User:
    role = Role(name=f"{name}_role")
    db.add(role)
    await db.flush()
    u = User(username=name, email=f"{name}@ex.test", password_hash="x",
             role_id=role.id, is_active=True)
    db.add(u)
    await db.flush()
    return u


async def _count(db, user_id: int | None) -> int:
    r = await db.execute(
        text("SELECT count(*) FROM notifications WHERE source = 'test' "
             "AND target_user_id IS NOT DISTINCT FROM :u"), {"u": user_id})
    return int(r.scalar())


@pytest.fixture
def svc(pg_db_session, monkeypatch, semantic_dedup_on):
    monkeypatch.setattr(pg_db_session, "commit", pg_db_session.flush)
    return NotificationService(pg_db_session)


async def test_look_alike_for_another_recipient_is_not_a_duplicate(svc, pg_db_session):
    a = await _user(pg_db_session, "sem_scope_a")
    b = await _user(pg_db_session, "sem_scope_b")
    await svc.process_webhook(title="one", message="m1", privacy="personal",
                              target_user_id=a.id, **_KW)
    await svc.process_webhook(title="two", message="m2", privacy="personal",
                              target_user_id=b.id, **_KW)
    assert await _count(pg_db_session, a.id) == 1
    assert await _count(pg_db_session, b.id) == 1


async def test_look_alike_for_the_same_recipient_is_still_a_duplicate(svc, pg_db_session):
    """Control: the check itself still works, and ``dedup=False`` skips it."""
    a = await _user(pg_db_session, "sem_same")
    await svc.process_webhook(title="one", message="m1", privacy="personal",
                              target_user_id=a.id, **_KW)
    with pytest.raises(ValueError, match="Semantic duplicate"):
        await svc.process_webhook(title="two", message="m2", privacy="personal",
                                  target_user_id=a.id, **_KW)
    await svc.process_webhook(title="two", message="m2", privacy="personal",
                              target_user_id=a.id, dedup=False, **_KW)
    assert await _count(pg_db_session, a.id) == 2


async def test_broadcasts_are_compared_with_broadcasts_only(svc, pg_db_session):
    a = await _user(pg_db_session, "sem_bc")
    await svc.process_webhook(title="one", message="m1", privacy="personal",
                              target_user_id=a.id, **_KW)
    # A personal look-alike does not hide the broadcast ...
    await svc.process_webhook(title="two", message="m2", **_KW)
    # ... but a second look-alike broadcast is a duplicate, as before.
    with pytest.raises(ValueError, match="Semantic duplicate"):
        await svc.process_webhook(title="three", message="m3", **_KW)
    assert await _count(pg_db_session, None) == 1
