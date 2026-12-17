"""Weekly obligation digest — the safety floor under the per-milestone notifier.

Real PG (``pg_db_session``). Verifies the digest gathers OPEN obligations with NO
lower date bound (so a very-overdue, late-extracted deadline the notifier's grace
window missed still surfaces — the F3 floor), is owner-targeted, skips confirmed,
and dedups one send per ISO week (restart-safe via obligation_digest_log).
``process_webhook`` commits internally, so commit→flush is patched.
"""
from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import Atom, Document, DocumentFact, NotificationSuppression, Role, User
from services.notification_service import NotificationService
from services.obligation_digest import EVENT_TYPE, ObligationDigest, period_key
from utils.config import settings

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

_seq = 0
TODAY = dt.date(2026, 6, 6)


@pytest.mark.unit
def test_period_key_iso_week():
    assert period_key(dt.date(2026, 6, 6)) == "2026-W23"
    assert period_key(dt.date(2026, 1, 1)) == "2026-W01"


async def _make_user(db: AsyncSession, name: str) -> User:
    role = Role(name=f"{name}_role")
    db.add(role)
    await db.flush()
    u = User(username=name, email=f"{name}@ex.test", password_hash="x",
             role_id=role.id, is_active=True)
    db.add(u)
    await db.flush()
    return u


async def _mk_obligation(db, owner, *, ob_date, kind="zahlung", legal=False, tier=0) -> int:
    global _seq
    _seq += 1
    doc_atom = f"00000000-0000-0000-0000-{_seq:012d}"
    db.add(Atom(atom_id=doc_atom, atom_type="kb_document", source_table="documents",
                source_id=f"doc-{_seq}", owner_user_id=owner.id, policy={"tier": tier}))
    await db.flush()
    doc = Document(filename="d.pdf", file_path="/x/d.pdf", status="completed",
                   circle_tier=tier, atom_id=doc_atom)
    db.add(doc)
    await db.flush()
    _seq += 1
    fact_atom = f"00000000-0000-0000-0000-{_seq:012d}"
    db.add(Atom(atom_id=fact_atom, atom_type="document_fact", source_table="document_facts",
                source_id=f"fact-{_seq}", owner_user_id=owner.id, policy={"tier": tier}))
    await db.flush()
    fact = DocumentFact(document_id=doc.id, category="obligation", kind=kind,
                        value=kind, obligation_date=ob_date, legal_gate=legal,
                        source="llm", atom_id=fact_atom, circle_tier=tier)
    db.add(fact)
    await db.flush()
    return fact.id


def _commit_as_flush(db, monkeypatch):
    monkeypatch.setattr(db, "commit", db.flush)


async def _digest_notifs(db, user_id) -> list[str]:
    r = await db.execute(
        text("SELECT message FROM notifications WHERE target_user_id=:u AND source='obligation_digest'"),
        {"u": user_id},
    )
    return [row[0] for row in r.fetchall()]


async def _log_count(db, user_id) -> int:
    r = await db.execute(
        text("SELECT count(*) FROM obligation_digest_log WHERE user_id=:u"), {"u": user_id})
    return int(r.scalar())


class TestDigest:
    async def test_sends_summary_of_open_obligations(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "dg_send")
        await _mk_obligation(pg_db_session, owner, ob_date=TODAY + dt.timedelta(days=5))
        await _mk_obligation(pg_db_session, owner, ob_date=TODAY - dt.timedelta(days=2), kind="miete")
        rep = await ObligationDigest(pg_db_session).run_for_user(owner.id, today=TODAY)
        assert rep.sent == 1 and rep.obligations == 2
        msgs = await _digest_notifs(pg_db_session, owner.id)
        assert len(msgs) == 1
        assert "2 offene Fristen" in msgs[0]
        assert await _log_count(pg_db_session, owner.id) == 1

    async def test_includes_very_overdue_late_extracted(self, pg_db_session, monkeypatch):
        # The F3 floor: an obligation 60 days overdue (outside the notifier's
        # 30-day grace window) MUST still appear in the digest.
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "dg_overdue")
        await _mk_obligation(pg_db_session, owner, ob_date=TODAY - dt.timedelta(days=60), kind="widerspruch", legal=True)
        rep = await ObligationDigest(pg_db_session).run_for_user(owner.id, today=TODAY)
        assert rep.sent == 1 and rep.obligations == 1
        msg = (await _digest_notifs(pg_db_session, owner.id))[0]
        assert "widerspruch" in msg and "rechtlich" in msg  # legal flagged in the digest

    async def test_skips_confirmed(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "dg_conf")
        fid = await _mk_obligation(pg_db_session, owner, ob_date=TODAY + dt.timedelta(days=3))
        await pg_db_session.execute(
            text("INSERT INTO obligation_acknowledgements (document_fact_id, user_id, milestone) "
                 "VALUES (:f, :u, 'confirmed')"), {"f": fid, "u": owner.id})
        await pg_db_session.flush()
        rep = await ObligationDigest(pg_db_session).run_for_user(owner.id, today=TODAY)
        assert rep.obligations == 0 and rep.sent == 0  # confirmed obligation excluded
        assert await _log_count(pg_db_session, owner.id) == 0  # nothing open → no log row

    async def test_weekly_dedup_no_resend(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "dg_dedup")
        await _mk_obligation(pg_db_session, owner, ob_date=TODAY + dt.timedelta(days=4))
        svc = ObligationDigest(pg_db_session)
        first = await svc.run_for_user(owner.id, today=TODAY)
        # same ISO week — TODAY is Sat 2026-06-06 (W23); +1 = Sun, still W23.
        second = await svc.run_for_user(owner.id, today=TODAY + dt.timedelta(days=1))
        assert first.sent == 1
        assert second.sent == 0 and second.skipped_already_sent is True
        assert len(await _digest_notifs(pg_db_session, owner.id)) == 1

    async def test_next_week_sends_again(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "dg_nextwk")
        await _mk_obligation(pg_db_session, owner, ob_date=TODAY + dt.timedelta(days=20))
        svc = ObligationDigest(pg_db_session)
        await svc.run_for_user(owner.id, today=TODAY)
        nxt = await svc.run_for_user(owner.id, today=TODAY + dt.timedelta(days=7))
        assert nxt.sent == 1  # new ISO week → fresh digest
        assert len(await _digest_notifs(pg_db_session, owner.id)) == 2

    async def test_no_open_obligations_no_send(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "dg_empty")
        rep = await ObligationDigest(pg_db_session).run_for_user(owner.id, today=TODAY)
        assert rep.sent == 0 and rep.obligations == 0
        assert await _log_count(pg_db_session, owner.id) == 0

    async def test_owner_targeted(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "dg_owner")
        peer = await _make_user(pg_db_session, "dg_peer")
        await _mk_obligation(pg_db_session, owner, ob_date=TODAY + dt.timedelta(days=3), tier=2)
        svc = ObligationDigest(pg_db_session)
        peer_rep = await svc.run_for_user(peer.id, today=TODAY)
        owner_rep = await svc.run_for_user(owner.id, today=TODAY)
        assert peer_rep.sent == 0 and peer_rep.obligations == 0
        assert owner_rep.sent == 1
        assert await _digest_notifs(pg_db_session, peer.id) == []

    async def test_two_users_identical_content_both_sent(self, pg_db_session, monkeypatch):
        # Regression: two household members with an identical digest (same kind +
        # date → identical title/message) within the suppression window must BOTH
        # receive it. The dedup key now includes target_user_id, so the second is
        # not suppressed as a content-hash "duplicate".
        _commit_as_flush(pg_db_session, monkeypatch)
        a = await _make_user(pg_db_session, "dg_ident_a")
        b = await _make_user(pg_db_session, "dg_ident_b")
        await _mk_obligation(pg_db_session, a, ob_date=TODAY + dt.timedelta(days=4), kind="miete")
        await _mk_obligation(pg_db_session, b, ob_date=TODAY + dt.timedelta(days=4), kind="miete")
        svc = ObligationDigest(pg_db_session)
        ra = await svc.run_for_user(a.id, today=TODAY)
        rb = await svc.run_for_user(b.id, today=TODAY)
        assert ra.sent == 1 and rb.sent == 1
        assert len(await _digest_notifs(pg_db_session, a.id)) == 1
        assert len(await _digest_notifs(pg_db_session, b.id)) == 1

    async def test_two_users_look_alike_digests_both_sent_under_semantic_dedup(
        self, pg_db_session, monkeypatch, semantic_dedup_on,
    ):
        # #1754: the week marker is the dedup. A digest refused as "similar to"
        # another member's digest was still marked as sent for the week.
        _commit_as_flush(pg_db_session, monkeypatch)
        a = await _make_user(pg_db_session, "dg_sem_a")
        b = await _make_user(pg_db_session, "dg_sem_b")
        await _mk_obligation(pg_db_session, a, ob_date=TODAY + dt.timedelta(days=4), kind="miete")
        await _mk_obligation(pg_db_session, b, ob_date=TODAY + dt.timedelta(days=9), kind="strom")
        svc = ObligationDigest(pg_db_session)
        assert (await svc.run_for_user(a.id, today=TODAY)).sent == 1
        rb = await svc.run_for_user(b.id, today=TODAY)
        assert rb.sent == 1 and rb.notes == []
        assert len(await _digest_notifs(pg_db_session, b.id)) == 1
        assert await _log_count(pg_db_session, b.id) == 1

    async def test_digest_is_not_swallowed_by_the_users_own_look_alike_reminder(
        self, pg_db_session, monkeypatch, semantic_dedup_on,
    ):
        # Notifier and digest both run at boot, so one user gets a reminder
        # and the digest inside the same dedup window. Same recipient: only
        # dedup=False keeps the digest from counting as a duplicate of it.
        from services.obligation_deadline_notifier import ObligationDeadlineNotifier

        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "dg_after_rem")
        await _mk_obligation(pg_db_session, owner, ob_date=TODAY + dt.timedelta(days=4))
        assert (await ObligationDeadlineNotifier(pg_db_session).run_for_user(
            owner.id, today=TODAY)).notified == 1
        rep = await ObligationDigest(pg_db_session).run_for_user(owner.id, today=TODAY)
        assert rep.sent == 1 and rep.notes == []
        assert len(await _digest_notifs(pg_db_session, owner.id)) == 1

    async def test_feedback_suppressed_digest_is_marked_and_not_retried(
        self, pg_db_session, monkeypatch,
    ):
        """The user's own rule against the digest: nothing is sent, the week is
        marked so the next run does not try again. The peer is the control."""
        _commit_as_flush(pg_db_session, monkeypatch)
        monkeypatch.setattr(settings, "proactive_feedback_learning_enabled", True)

        async def _no_embedder(self, text_input):
            raise RuntimeError("no embedder in this test")

        monkeypatch.setattr(NotificationService, "_get_embedding", _no_embedder)
        owner = await _make_user(pg_db_session, "dg_fb")
        peer = await _make_user(pg_db_session, "dg_fb_peer")
        await _mk_obligation(pg_db_session, owner, ob_date=TODAY + dt.timedelta(days=4))
        await _mk_obligation(pg_db_session, peer, ob_date=TODAY + dt.timedelta(days=4))
        pg_db_session.add(NotificationSuppression(
            event_pattern=EVENT_TYPE, user_id=owner.id, is_active=True))
        await pg_db_session.flush()

        svc = ObligationDigest(pg_db_session)
        rep = await svc.run_for_user(owner.id, today=TODAY)
        assert rep.sent == 0 and any("feedback rule" in n for n in rep.notes)
        assert await _digest_notifs(pg_db_session, owner.id) == []
        assert await _log_count(pg_db_session, owner.id) == 1
        assert (await svc.run_for_user(owner.id, today=TODAY)).skipped_already_sent

        assert (await svc.run_for_user(peer.id, today=TODAY)).sent == 1

    async def test_list_owner_user_ids(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        a = await _make_user(pg_db_session, "dg_lst_a")
        b = await _make_user(pg_db_session, "dg_lst_b")
        await _mk_obligation(pg_db_session, a, ob_date=TODAY - dt.timedelta(days=100))  # very overdue still counts
        ids = await ObligationDigest(pg_db_session).list_owner_user_ids(today=TODAY)
        assert a.id in ids and b.id not in ids

    async def test_advisory_lock_overlap_is_noop(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "dg_lock")
        await _mk_obligation(pg_db_session, owner, ob_date=TODAY + dt.timedelta(days=3))
        from services.obligation_digest import _DIGEST_LOCK_NS
        # The session's bind IS the async engine; `.engine` would hand back the
        # SYNC one underneath it, and `async with` on that raises MissingGreenlet.
        engine = pg_db_session.bind
        async with engine.connect() as held:
            assert (await held.execute(text("SELECT pg_try_advisory_lock(:ns, :uid)"),
                                       {"ns": _DIGEST_LOCK_NS, "uid": owner.id})).scalar()
            rep = await ObligationDigest(pg_db_session).run_for_user(owner.id, today=TODAY)
            await held.execute(text("SELECT pg_advisory_unlock(:ns, :uid)"),
                               {"ns": _DIGEST_LOCK_NS, "uid": owner.id})
        assert rep.sent == 0
        assert any("holds this user's lock" in n for n in rep.notes)


# ---------------------------------------------------------------------------
# One digest entry per document (#1742)
# ---------------------------------------------------------------------------
async def _mk_document_obligations(db, owner, dates, *, kind="rate") -> int:
    """ONE document owned by ``owner`` carrying one obligation per date."""
    global _seq
    _seq += 1
    doc_atom = f"00000000-0000-0000-0000-{_seq:012d}"
    db.add(Atom(atom_id=doc_atom, atom_type="kb_document", source_table="documents",
                source_id=f"doc-{_seq}", owner_user_id=owner.id, policy={"tier": 0}))
    await db.flush()
    doc = Document(filename="d.pdf", file_path="/x/d.pdf", status="completed",
                   circle_tier=0, atom_id=doc_atom)
    db.add(doc)
    await db.flush()
    for i, d in enumerate(dates):
        _seq += 1
        fact_atom = f"00000000-0000-0000-0000-{_seq:012d}"
        db.add(Atom(atom_id=fact_atom, atom_type="document_fact", source_table="document_facts",
                    source_id=f"fact-{_seq}", owner_user_id=owner.id, policy={"tier": 0}))
        await db.flush()
        db.add(DocumentFact(document_id=doc.id, category="obligation", kind=f"{kind}_{i}",
                            value=kind, obligation_date=d, source="llm",
                            atom_id=fact_atom, circle_tier=0))
        await db.flush()
    return doc.id


class TestOneEntryPerDocument:
    async def test_a_document_is_one_line_with_its_deadlines_by_date(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "dg_bundle")
        # Inserted out of date order: the line lists them by date.
        await _mk_document_obligations(pg_db_session, owner, [
            TODAY + dt.timedelta(days=9), TODAY + dt.timedelta(days=2), TODAY + dt.timedelta(days=5)])
        await _mk_obligation(pg_db_session, owner, ob_date=TODAY + dt.timedelta(days=3), kind="miete")
        rep = await ObligationDigest(pg_db_session).run_for_user(owner.id, today=TODAY)
        assert rep.sent == 1 and rep.obligations == 4
        msg = (await _digest_notifs(pg_db_session, owner.id))[0]
        assert "4 offene Fristen" in msg                         # counts stay per obligation
        bullets = [line for line in msg.split("\n") if line.startswith("• ")]
        assert len(bullets) == 2
        assert bullets[0].startswith("• 3 Fristen aus einem Dokument: „rate_1“ am ")
        assert bullets[0].index("rate_1") < bullets[0].index("rate_2") < bullets[0].index("rate_0")
        assert bullets[1].startswith("• „miete“ am ")

    async def test_three_hundred_obligations_of_one_document_are_one_entry(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "dg_flood")
        await _mk_document_obligations(
            pg_db_session, owner, [TODAY + dt.timedelta(days=1 + i % 20) for i in range(300)])
        for k in range(3):
            await _mk_obligation(pg_db_session, owner, ob_date=TODAY + dt.timedelta(days=21 + k), kind=f"k{k}")
        await ObligationDigest(pg_db_session).run_for_user(owner.id, today=TODAY)
        msg = (await _digest_notifs(pg_db_session, owner.id))[0]
        bullets = [line for line in msg.split("\n") if line.startswith("• ")]
        assert len(bullets) == 4                                 # not buried: k0..k2 still named
        assert bullets[0].startswith("• 300 Fristen aus einem Dokument: „rate_0“ am ")
        assert bullets[0].endswith(" und 297 weitere in „d.pdf“")         # next three + the count
        assert bullets[0].count("„rate_") == 3
        assert [b[:8] for b in bullets[1:]] == ["• „k0“ a", "• „k1“ a", "• „k2“ a"]

    async def test_separate_documents_stay_separate_entries(self, pg_db_session, monkeypatch):
        """Negative control: two documents → two entries."""
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "dg_two_docs")
        await _mk_obligation(pg_db_session, owner, ob_date=TODAY + dt.timedelta(days=2), kind="a")
        await _mk_obligation(pg_db_session, owner, ob_date=TODAY + dt.timedelta(days=2), kind="b")
        await ObligationDigest(pg_db_session).run_for_user(owner.id, today=TODAY)
        msg = (await _digest_notifs(pg_db_session, owner.id))[0]
        assert [line for line in msg.split("\n") if line.startswith("• ")] == [
            "• „a“ am 08.06.2026", "• „b“ am 08.06.2026"]
