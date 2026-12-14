"""Obligations contributed by plugins (#1748) — the ``collect_obligations`` seam.

Real PG (``pg_db_session``) for the three consumers that store or read rows:
the deadline notifier (own ledger ``obligation_plugin_reminders``), the weekly
digest and the agenda routes (list + ``.ics``). A fake hook stands in for the
plugin. Every scenario carries its negative control: the same run without the
hook, with the well-formed twin of a malformed item, or for the other user.
``process_webhook`` commits internally, so commit→flush is patched.
"""
from __future__ import annotations

import asyncio
import datetime as dt

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import Atom, Document, DocumentFact, Role, User
from services.obligation_deadline_notifier import (
    ObligationDeadlineNotifier,
    scan_plugin_obligations,
)
from services.obligation_digest import ObligationDigest
from services.obligation_plugin_sources import (
    HOOK_EVENT,
    MAX_DETAIL_CHARS,
    MAX_ITEMS_PER_HANDLER,
    PluginObligationCollector,
    askable_user_ids,
    plugin_obligations_registered,
)
from utils import hooks as hooks_module
from utils.config import settings
from utils.hooks import register_hook

pytestmark = [pytest.mark.asyncio]

TODAY = dt.date(2026, 6, 6)
_seq = 0


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _isolate_hook():
    """Leave the hook registry the way it was found."""
    before = list(hooks_module._hooks.get(HOOK_EVENT, []))
    hooks_module._hooks[HOOK_EVENT] = []
    yield
    hooks_module._hooks[HOOK_EVENT] = before


class FakeSource:
    """A plugin: per-user lists of items, counts how often it was asked."""

    def __init__(self, per_user: dict[int, list] | None = None):
        self.per_user = per_user or {}
        self.asked: list[int] = []

    async def __call__(self, *, user_id: int, today: dt.date):
        self.asked.append(user_id)
        return list(self.per_user.get(user_id, []))


def _item(key: str, due: dt.date, title: str = "Billing deadline", **extra) -> dict:
    return {"source": "billing", "key": key, "due": due, "title": title,
            "detail": "Statement must be sent.", **extra}


async def _raising(*, user_id: int, today: dt.date):
    raise RuntimeError("plugin table is gone")


async def _make_user(db: AsyncSession, name: str) -> User:
    role = Role(name=f"{name}_role")
    db.add(role)
    await db.flush()
    u = User(username=name, email=f"{name}@ex.test", password_hash="x",
             role_id=role.id, is_active=True)
    db.add(u)
    await db.flush()
    return u


async def _mk_doc_obligation(db, owner, *, ob_date, kind="zahlung") -> int:
    global _seq
    _seq += 1
    doc_atom = f"00000000-0000-0000-1748-{_seq:012d}"
    db.add(Atom(atom_id=doc_atom, atom_type="kb_document", source_table="documents",
                source_id=f"pdoc-{_seq}", owner_user_id=owner.id, policy={"tier": 0}))
    await db.flush()
    doc = Document(filename="d.pdf", file_path="/x/d.pdf", status="completed",
                   circle_tier=0, atom_id=doc_atom)
    db.add(doc)
    await db.flush()
    _seq += 1
    fact_atom = f"00000000-0000-0000-1748-{_seq:012d}"
    db.add(Atom(atom_id=fact_atom, atom_type="document_fact", source_table="document_facts",
                source_id=f"pfact-{_seq}", owner_user_id=owner.id, policy={"tier": 0}))
    await db.flush()
    fact = DocumentFact(document_id=doc.id, category="obligation", kind=kind, value=kind,
                        obligation_date=ob_date, legal_gate=False, source="llm",
                        atom_id=fact_atom, circle_tier=0)
    db.add(fact)
    await db.flush()
    return fact.id


def _commit_as_flush(db, monkeypatch):
    monkeypatch.setattr(db, "commit", db.flush)


async def _ledger(db, user_id) -> set[tuple[str, str, str]]:
    r = await db.execute(
        text("SELECT source, item_key, milestone FROM obligation_plugin_reminders "
             "WHERE user_id = :u"), {"u": user_id})
    return {tuple(row) for row in r.fetchall()}


async def _notifs(db, user_id, source="obligation_notifier") -> list[tuple[str, str]]:
    r = await db.execute(
        text("SELECT title, message FROM notifications "
             "WHERE target_user_id = :u AND source = :s ORDER BY id"),
        {"u": user_id, "s": source})
    return [(row[0], row[1]) for row in r.fetchall()]


async def _fact_count(db) -> int:
    return int((await db.execute(text("SELECT count(*) FROM document_facts"))).scalar())


# ---------------------------------------------------------------------------
# the collector — no database
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestCollector:
    async def test_no_hook_is_empty_and_not_authoritative(self):
        assert plugin_obligations_registered() is False
        got = await PluginObligationCollector().collect(1, TODAY)
        assert got.items == [] and got.authoritative is False

    async def test_items_come_back_sorted_for_the_asked_user(self):
        src = FakeSource({7: [_item("b", TODAY + dt.timedelta(days=9)),
                              _item("a", "2026-06-08")]})
        register_hook(HOOK_EVENT, src)
        got = await PluginObligationCollector().collect(7, TODAY)
        assert [(o.key, o.due) for o in got.items] == [
            ("a", dt.date(2026, 6, 8)), ("b", TODAY + dt.timedelta(days=9))]
        assert got.authoritative is True
        assert src.asked == [7]
        # Control: another user gets nothing from the same source.
        assert (await PluginObligationCollector().collect(8, TODAY)).items == []

    async def test_raising_handler_is_skipped_and_the_other_still_answers(self):
        good = FakeSource({1: [_item("a", TODAY)]})
        register_hook(HOOK_EVENT, _raising)
        register_hook(HOOK_EVENT, good)
        got = await PluginObligationCollector().collect(1, TODAY)
        assert [o.key for o in got.items] == ["a"]
        assert got.authoritative is False  # an incomplete answer forgets nothing

    async def test_slow_handler_is_cut_off_and_benched(self):
        calls = []

        async def slow(*, user_id, today):
            calls.append(user_id)
            await asyncio.sleep(5)
            return [_item("never", today)]

        good = FakeSource({1: [_item("a", TODAY)], 2: [_item("b", TODAY)]})
        register_hook(HOOK_EVENT, slow)
        register_hook(HOOK_EVENT, good)
        collector = PluginObligationCollector(timeout=0.05)
        loop = asyncio.get_running_loop()
        started = loop.time()
        first = await collector.collect(1, TODAY)
        second = await collector.collect(2, TODAY)
        assert loop.time() - started < 2
        assert [o.key for o in first.items] == ["a"]
        assert [o.key for o in second.items] == ["b"]
        assert calls == [1]  # not asked again within this run
        assert first.authoritative is False and second.authoritative is False
        # Control: a new run asks it again.
        await PluginObligationCollector(timeout=0.05).collect(3, TODAY)
        assert calls == [1, 3]

    @pytest.mark.parametrize("bad", [
        "a string",
        {"key": "k", "due": TODAY, "title": "t"},                       # no source
        {"source": "Billing!", "key": "k", "due": TODAY, "title": "t"},  # source alphabet
        {"source": "billing", "key": "k k", "due": TODAY, "title": "t"},  # key alphabet
        {"source": "billing", "key": "k" * 129, "due": TODAY, "title": "t"},
        {"source": "billing", "key": "k", "due": "next week", "title": "t"},
        {"source": "billing", "key": "k", "due": None, "title": "t"},
        {"source": "billing", "key": "k", "due": TODAY, "title": "   "},
        {"source": "billing", "key": "k", "due": TODAY, "title": 42},
        {"source": "billing", "key": "k", "due": TODAY, "title": "t", "detail": ["x"]},
    ])
    async def test_malformed_item_is_dropped_its_neighbour_kept(self, bad):
        register_hook(HOOK_EVENT, FakeSource({1: [bad, _item("good", TODAY)]}))
        got = await PluginObligationCollector().collect(1, TODAY)
        assert [o.key for o in got.items] == ["good"]
        assert got.authoritative is False

    async def test_control_the_well_formed_twin_is_kept(self):
        twin = {"source": "billing", "key": "k", "due": TODAY, "title": "t"}
        register_hook(HOOK_EVENT, FakeSource({1: [twin]}))
        got = await PluginObligationCollector().collect(1, TODAY)
        assert [(o.key, o.detail) for o in got.items] == [("k", "")]
        assert got.authoritative is True

    async def test_not_a_list_is_ignored(self):
        async def wrong(*, user_id, today):
            return {"source": "billing"}

        register_hook(HOOK_EVENT, wrong)
        got = await PluginObligationCollector().collect(1, TODAY)
        assert got.items == [] and got.authoritative is False

    async def test_text_is_one_plain_line_and_capped(self):
        register_hook(HOOK_EVENT, FakeSource({1: [_item(
            "k", TODAY,
            title="Deadline\r\nEND:VEVENT\x00 <b>now</b>",
            detail="x" * (MAX_DETAIL_CHARS + 50),
        )]}))
        (ob,) = (await PluginObligationCollector().collect(1, TODAY)).items
        assert ob.title == "Deadline END:VEVENT <b>now</b>"  # text, not markup; no line break
        assert len(ob.detail) == MAX_DETAIL_CHARS and ob.detail.endswith("…")

    async def test_duplicate_identity_keeps_the_first(self):
        register_hook(HOOK_EVENT, FakeSource({1: [
            _item("k", TODAY, title="first"), _item("k", TODAY, title="second")]}))
        got = await PluginObligationCollector().collect(1, TODAY)
        assert [o.title for o in got.items] == ["first"]

    async def test_item_count_is_bounded(self):
        many = [_item(f"k{i}", TODAY) for i in range(MAX_ITEMS_PER_HANDLER + 5)]
        register_hook(HOOK_EVENT, FakeSource({1: many}))
        got = await PluginObligationCollector().collect(1, TODAY)
        assert len(got.items) == MAX_ITEMS_PER_HANDLER and got.authoritative is False


# ---------------------------------------------------------------------------
# deadline notifier
# ---------------------------------------------------------------------------
@pytest.mark.postgres
class TestNotifier:
    async def test_fires_once_and_not_again_on_the_second_run(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "po_once")
        facts_before = await _fact_count(pg_db_session)
        register_hook(HOOK_EVENT, FakeSource({owner.id: [
            _item("period:1", TODAY + dt.timedelta(days=2), title="Billing deadline 2025")]}))
        svc = ObligationDeadlineNotifier(pg_db_session)

        first = await svc.run_plugin_for_user(owner.id, today=TODAY)
        assert first.notified == 1 and first.errors == 0
        assert await _ledger(pg_db_session, owner.id) == {("billing", "period:1", "3d")}
        ((title, message),) = await _notifs(pg_db_session, owner.id)
        assert title == "Frist: Billing deadline 2025"
        assert "in 2 Tagen fällig" in message and message.endswith("Statement must be sent.")

        second = await svc.run_plugin_for_user(owner.id, today=TODAY)
        assert second.notified == 0 and second.skipped_ledger == 1
        assert len(await _notifs(pg_db_session, owner.id)) == 1
        # Next bucket fires once more — the ledger is per milestone.
        third = await svc.run_plugin_for_user(owner.id, today=TODAY + dt.timedelta(days=1))
        assert third.notified == 1
        assert await _ledger(pg_db_session, owner.id) == {
            ("billing", "period:1", "3d"), ("billing", "period:1", "1d")}
        # Nothing was written where document obligations live.
        assert await _fact_count(pg_db_session) == facts_before

    async def test_control_no_hook_does_nothing(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "po_nohook")
        rep = await ObligationDeadlineNotifier(pg_db_session).run_plugin_for_user(
            owner.id, today=TODAY)
        assert rep.notified == 0 and rep.scanned == 0
        assert await _ledger(pg_db_session, owner.id) == set()
        assert await _notifs(pg_db_session, owner.id) == []

    async def test_no_hook_scan_phase_touches_no_database(self, monkeypatch):
        import services.database as database

        def _boom():
            raise AssertionError("the plugin phase opened a session without a hook")

        monkeypatch.setattr(database, "AsyncSessionLocal", _boom)
        await scan_plugin_obligations()  # returns at once
        # Control: with a hook the same call DOES reach for a session.
        register_hook(HOOK_EVENT, FakeSource())
        with pytest.raises(AssertionError):
            await scan_plugin_obligations()

    async def test_other_user_is_neither_notified_nor_asked_about(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "po_owner")
        peer = await _make_user(pg_db_session, "po_peer")
        src = FakeSource({owner.id: [_item("period:2", TODAY + dt.timedelta(days=1),
                                           title="Billing deadline owner only")]})
        register_hook(HOOK_EVENT, src)
        svc = ObligationDeadlineNotifier(pg_db_session)

        peer_rep = await svc.run_plugin_for_user(peer.id, today=TODAY)
        assert peer_rep.notified == 0
        assert await _notifs(pg_db_session, peer.id) == []
        assert await _ledger(pg_db_session, peer.id) == set()
        # Control: the owner of the same source IS notified.
        owner_rep = await svc.run_plugin_for_user(owner.id, today=TODAY)
        assert owner_rep.notified == 1
        assert len(await _notifs(pg_db_session, owner.id)) == 1
        assert await _notifs(pg_db_session, peer.id) == []
        assert src.asked == [peer.id, owner.id]

    async def test_raising_hook_leaves_document_reminders_and_the_ledger_alone(
        self, pg_db_session, monkeypatch,
    ):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "po_raise")
        fid = await _mk_doc_obligation(pg_db_session, owner, ob_date=TODAY + dt.timedelta(days=3))
        good = FakeSource({owner.id: [_item("period:3", TODAY + dt.timedelta(days=3),
                                            title="Billing deadline raise case")]})
        register_hook(HOOK_EVENT, good)
        svc = ObligationDeadlineNotifier(pg_db_session)
        assert (await svc.run_plugin_for_user(owner.id, today=TODAY)).notified == 1

        # The plugin breaks.
        hooks_module._hooks[HOOK_EVENT] = [_raising]
        doc_rep = await svc.run_for_user(owner.id, today=TODAY)
        assert doc_rep.notified == 1 and doc_rep.errors == 0
        acks = (await pg_db_session.execute(
            text("SELECT count(*) FROM obligation_acknowledgements WHERE document_fact_id = :f"),
            {"f": fid})).scalar()
        assert acks == 1
        broken = await svc.run_plugin_for_user(owner.id, today=TODAY)
        assert broken.notified == 0 and broken.errors == 0
        # A failed answer is not "the obligation is gone": the row stays …
        assert await _ledger(pg_db_session, owner.id) == {("billing", "period:3", "3d")}
        # … so the recovered plugin does not fire the same bucket again.
        hooks_module._hooks[HOOK_EVENT] = [good]
        again = await svc.run_plugin_for_user(owner.id, today=TODAY)
        assert again.notified == 0 and again.skipped_ledger == 1

    async def test_item_that_disappears_is_forgotten(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "po_gone")
        other = await _make_user(pg_db_session, "po_gone_other")
        due = TODAY + dt.timedelta(days=5)
        src = FakeSource({
            owner.id: [_item("period:4", due, title="Billing deadline leaving"),
                       _item("period:5", due, title="Billing deadline staying")],
            other.id: [_item("period:4", due, title="Billing deadline of the other")],
        })
        register_hook(HOOK_EVENT, src)
        svc = ObligationDeadlineNotifier(pg_db_session)
        assert (await svc.run_plugin_for_user(owner.id, today=TODAY)).notified == 2
        assert (await svc.run_plugin_for_user(other.id, today=TODAY)).notified == 1

        src.per_user[owner.id] = src.per_user[owner.id][1:]  # period:4 is done
        rep = await svc.run_plugin_for_user(owner.id, today=TODAY)
        assert rep.notified == 0
        assert await _ledger(pg_db_session, owner.id) == {("billing", "period:5", "7d")}
        # Control: the same key of ANOTHER user is untouched.
        assert await _ledger(pg_db_session, other.id) == {("billing", "period:4", "7d")}

    async def test_malformed_item_is_never_delivered(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "po_malformed")
        due = TODAY + dt.timedelta(days=1)
        register_hook(HOOK_EVENT, FakeSource({owner.id: [
            {"source": "billing", "key": "bad", "due": due, "title": {"raw": "RAWPAYLOAD"}},
            _item("ok", due, title="Billing deadline well formed"),
        ]}))
        rep = await ObligationDeadlineNotifier(pg_db_session).run_plugin_for_user(
            owner.id, today=TODAY)
        assert rep.notified == 1 and rep.errors == 0
        notifs = await _notifs(pg_db_session, owner.id)
        assert [t for t, _ in notifs] == ["Frist: Billing deadline well formed"]
        assert not any("RAWPAYLOAD" in t + m for t, m in notifs)
        assert await _ledger(pg_db_session, owner.id) == {("billing", "ok", "1d")}

    async def test_outside_the_window_is_not_notified(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "po_window")
        register_hook(HOOK_EVENT, FakeSource({owner.id: [
            _item("far", TODAY + dt.timedelta(days=40), title="Billing deadline far out"),
            _item("old", TODAY - dt.timedelta(days=400), title="Billing deadline long past"),
        ]}))
        rep = await ObligationDeadlineNotifier(pg_db_session).run_plugin_for_user(
            owner.id, today=TODAY)
        assert rep.notified == 0 and await _notifs(pg_db_session, owner.id) == []

    async def test_askable_users_are_active_people(self, pg_db_session):
        active = await _make_user(pg_db_session, "po_active")
        inactive = await _make_user(pg_db_session, "po_inactive")
        device = await _make_user(pg_db_session, "po_device")
        inactive.is_active = False
        device.is_device_account = True
        await pg_db_session.flush()
        ids = await askable_user_ids(pg_db_session)
        assert active.id in ids and inactive.id not in ids and device.id not in ids


# ---------------------------------------------------------------------------
# weekly digest
# ---------------------------------------------------------------------------
@pytest.mark.postgres
class TestDigest:
    async def test_plugin_item_is_listed_next_to_the_document_obligation(
        self, pg_db_session, monkeypatch,
    ):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "pd_both")
        control = await _make_user(pg_db_session, "pd_control")
        for u in (owner, control):
            await _mk_doc_obligation(pg_db_session, u, ob_date=TODAY + dt.timedelta(days=4))
        register_hook(HOOK_EVENT, FakeSource({owner.id: [
            _item("period:1", TODAY - dt.timedelta(days=200), title="Billing deadline digest")]}))

        rep = await ObligationDigest(pg_db_session).run_for_user(owner.id, today=TODAY)
        assert rep.sent == 1 and rep.obligations == 2
        ((title, message),) = await _notifs(pg_db_session, owner.id, "obligation_digest")
        assert "2 offene Fristen" in title
        assert "„Billing deadline digest“" in message and "„zahlung“" in message
        assert "1 überfällig" in message  # no lower bound for plugin items either

        # Control: the other user has the same document obligation and no plugin item.
        ctl = await ObligationDigest(pg_db_session).run_for_user(control.id, today=TODAY)
        assert ctl.sent == 1 and ctl.obligations == 1
        ((ctl_title, ctl_message),) = await _notifs(pg_db_session, control.id, "obligation_digest")
        assert "1 offene Frist" in ctl_title and "Billing deadline" not in ctl_message

    async def test_no_hook_digest_is_the_document_digest(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "pd_nohook")
        await _mk_doc_obligation(pg_db_session, owner, ob_date=TODAY + dt.timedelta(days=4))
        rep = await ObligationDigest(pg_db_session).run_for_user(owner.id, today=TODAY)
        assert rep.sent == 1 and rep.obligations == 1
        ((title, message),) = await _notifs(pg_db_session, owner.id, "obligation_digest")
        assert title == "Wochenübersicht (KW 23): 1 offene Frist"
        assert message == "Du hast 1 offene Frist (1 diese Woche).\n• „zahlung“ am 10.06.2026"

    async def test_raising_hook_still_sends_the_document_digest(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "pd_raise")
        await _mk_doc_obligation(pg_db_session, owner, ob_date=TODAY + dt.timedelta(days=4))
        register_hook(HOOK_EVENT, _raising)
        rep = await ObligationDigest(pg_db_session).run_for_user(owner.id, today=TODAY)
        assert rep.sent == 1 and rep.obligations == 1
        ((_, message),) = await _notifs(pg_db_session, owner.id, "obligation_digest")
        assert message == "Du hast 1 offene Frist (1 diese Woche).\n• „zahlung“ am 10.06.2026"

    async def test_plugin_only_user_gets_a_digest_until_the_item_disappears(
        self, pg_db_session, monkeypatch,
    ):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "pd_only")
        peer = await _make_user(pg_db_session, "pd_only_peer")
        src = FakeSource({owner.id: [
            _item("period:2", TODAY + dt.timedelta(days=3), title="Billing deadline solo")]})
        register_hook(HOOK_EVENT, src)

        rep = await ObligationDigest(pg_db_session).run_for_user(owner.id, today=TODAY)
        assert rep.sent == 1 and rep.obligations == 1
        # The other user has nothing and is told nothing.
        peer_rep = await ObligationDigest(pg_db_session).run_for_user(peer.id, today=TODAY)
        assert peer_rep.sent == 0
        assert await _notifs(pg_db_session, peer.id, "obligation_digest") == []
        # Same week again: deduped by the per-week marker.
        again = await ObligationDigest(pg_db_session).run_for_user(owner.id, today=TODAY)
        assert again.skipped_already_sent is True

        # The plugin stops returning it: next week there is nothing to send.
        src.per_user[owner.id] = []
        next_week = await ObligationDigest(pg_db_session).run_for_user(
            owner.id, today=TODAY + dt.timedelta(days=7))
        assert next_week.sent == 0 and next_week.obligations == 0
        assert len(await _notifs(pg_db_session, owner.id, "obligation_digest")) == 1

    async def test_malformed_and_beyond_horizon_items_stay_out(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "pd_malformed")
        horizon = settings.obligation_digest_horizon_days
        register_hook(HOOK_EVENT, FakeSource({owner.id: [
            {"source": "billing", "key": "bad", "due": "soon", "title": "RAWPAYLOAD"},
            _item("far", TODAY + dt.timedelta(days=horizon + 30), title="Billing deadline beyond"),
            _item("ok", TODAY + dt.timedelta(days=2), title="Billing deadline listed"),
        ]}))
        rep = await ObligationDigest(pg_db_session).run_for_user(owner.id, today=TODAY)
        assert rep.sent == 1 and rep.obligations == 1
        ((_, message),) = await _notifs(pg_db_session, owner.id, "obligation_digest")
        assert "Billing deadline listed" in message
        assert "RAWPAYLOAD" not in message and "beyond" not in message


# ---------------------------------------------------------------------------
# agenda routes
# ---------------------------------------------------------------------------
@pytest.mark.postgres
class TestAgenda:
    async def test_list_is_the_callers_own(self, pg_db_session, monkeypatch):
        monkeypatch.setattr(settings, "auth_enabled", True)
        from api.routes.atoms import get_obligations, get_plugin_obligations

        owner = await _make_user(pg_db_session, "pa_owner")
        peer = await _make_user(pg_db_session, "pa_peer")
        today = dt.date.today()
        register_hook(HOOK_EVENT, FakeSource({owner.id: [
            _item("late", today + dt.timedelta(days=60), title="Billing deadline later"),
            _item("soon", today + dt.timedelta(days=3), title="Billing deadline <i>soon</i>"),
            {"source": "billing", "key": "bad", "due": today, "title": None},
        ]}))

        mine = await get_plugin_obligations(due_before=None, current_user=owner)
        assert [(o.source, o.key, o.due) for o in mine] == [
            ("billing", "soon", (today + dt.timedelta(days=3)).isoformat()),
            ("billing", "late", (today + dt.timedelta(days=60)).isoformat()),
        ]
        assert mine[0].title == "Billing deadline <i>soon</i>"  # plain text, escaped by the client
        assert mine[0].detail == "Statement must be sent."
        capped = await get_plugin_obligations(
            due_before=today + dt.timedelta(days=30), current_user=owner)
        assert [o.key for o in capped] == ["soon"]
        # Another user's agenda never shows them.
        assert await get_plugin_obligations(due_before=None, current_user=peer) == []
        # The document agenda is a different list and does not grow.
        assert await get_obligations(due_before=None, limit=50, offset=0,
                                     db=pg_db_session, current_user=owner) == []

    async def test_no_hook_and_raising_hook_give_an_empty_list(self, pg_db_session, monkeypatch):
        monkeypatch.setattr(settings, "auth_enabled", True)
        from api.routes.atoms import get_plugin_obligations

        owner = await _make_user(pg_db_session, "pa_nohook")
        assert await get_plugin_obligations(due_before=None, current_user=owner) == []
        register_hook(HOOK_EVENT, _raising)
        assert await get_plugin_obligations(due_before=None, current_user=owner) == []
        # Control: a working hook for the same user does show up.
        hooks_module._hooks[HOOK_EVENT] = [
            FakeSource({owner.id: [_item("k", dt.date.today())]})]
        assert len(await get_plugin_obligations(due_before=None, current_user=owner)) == 1

    async def test_ics_carries_the_callers_plugin_items_only(self, pg_db_session, monkeypatch):
        monkeypatch.setattr(settings, "auth_enabled", True)
        from api.routes.atoms import export_obligations_ics

        owner = await _make_user(pg_db_session, "pa_ics")
        peer = await _make_user(pg_db_session, "pa_ics_peer")
        due = dt.date.today() + dt.timedelta(days=5)

        async def _ics(user) -> str:
            res = await export_obligations_ics(due_before=None, db=pg_db_session, current_user=user)
            return res.body.decode()

        # Control: without a hook the file has no plugin event.
        assert "BEGIN:VEVENT" not in await _ics(owner)

        register_hook(HOOK_EVENT, FakeSource({owner.id: [
            _item("period:9", due, title="Billing deadline; export\nEND:VCALENDAR")]}))
        body = await _ics(owner)
        assert "UID:obligation-billing-period:9@renfield" in body
        assert f"DTSTART;VALUE=DATE:{due.strftime('%Y%m%d')}" in body
        assert "SUMMARY:Frist: Billing deadline\\; export END:VCALENDAR" in body
        assert "DESCRIPTION:Statement must be sent." in body
        # The line break in the title did not become a content line of its own.
        assert body.split("\r\n").count("END:VCALENDAR") == 1
        assert "obligation-billing" not in await _ics(peer)
