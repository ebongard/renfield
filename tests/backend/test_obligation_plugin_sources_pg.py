"""Obligations contributed by plugins (#1748) — the ``collect_obligations`` seam.

Real PG (``pg_db_session``) for the three consumers that store or read rows:
the deadline notifier (own ledger ``obligation_plugin_reminders``), the weekly
digest and the agenda routes (list + ``.ics``). A fake handler stands in for
the plugin. Every scenario carries its negative control: the same run without
the hook, with the well-formed twin of a malformed item, for the other user,
or with the guard the test is about switched off.
``process_webhook`` commits internally, so commit→flush is patched.
"""
from __future__ import annotations

import asyncio
import datetime as dt

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

import services.obligation_plugin_sources as sources_module
from models.database import Atom, Document, DocumentFact, Role, User
from services.notification_service import NotificationService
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
    register_obligation_source,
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
    """Leave the hook registry and the source declarations as found."""
    before = list(hooks_module._hooks.get(HOOK_EVENT, []))
    declared = dict(sources_module._declared)
    hooks_module._hooks[HOOK_EVENT] = []
    sources_module._declared.clear()
    yield
    hooks_module._hooks[HOOK_EVENT] = before
    sources_module._declared.clear()
    sources_module._declared.update(declared)


def _unload(handler) -> None:
    """The plugin behind ``handler`` is not loaded (any more)."""
    hooks_module._hooks[HOOK_EVENT].remove(handler)


class FakeSource:
    """A plugin: per-user lists of items, counts how often it was asked."""

    def __init__(self, per_user: dict[int, list] | None = None, source: str = "billing"):
        self.per_user = per_user or {}
        self.asked: list[int] = []
        register_obligation_source(source, self)

    async def __call__(self, *, user_id: int, today: dt.date):
        self.asked.append(user_id)
        return list(self.per_user.get(user_id, []))


def _item(key: str, due: dt.date, title: str = "Billing deadline", **extra) -> dict:
    return {"key": key, "due": due, "title": title,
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


def _commit_as_flush(db, monkeypatch, events: list | None = None):
    """``process_webhook`` commits; under the rollback-isolated session that
    becomes a flush. With ``events`` every commit is recorded in it."""
    async def _commit():
        if events is not None:
            events.append("commit")
        await db.flush()

    monkeypatch.setattr(db, "commit", _commit)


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
# registration and the collector — no database
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestRegistration:
    async def test_bad_source_and_sync_handler_fail_the_registration(self):
        async def ok(*, user_id, today):
            return []

        def sync(*, user_id, today):
            return []

        for bad in ("Billing", "a:b", "", "9lives", "x" * 33, None):
            with pytest.raises(ValueError):
                register_obligation_source(bad, ok)
        with pytest.raises(TypeError):
            register_obligation_source("billing", sync)
        assert plugin_obligations_registered() is False
        # Control: the well-formed declaration registers.
        register_obligation_source("billing", ok)
        assert plugin_obligations_registered() is True

    async def test_one_handler_per_source(self):
        first = FakeSource()
        with pytest.raises(ValueError):
            FakeSource()  # "billing" again
        # Control: once the first is unloaded the source is free again.
        _unload(first)
        FakeSource()

    async def test_plain_register_hook_is_refused_for_this_event(self):
        """A handler registered without a source would never be asked, yet
        make every consumer behave as if a plugin were there — and a plugin
        whose only mistake is this one would pass ``PLUGIN_REQUIRED``."""
        async def raw(*, user_id, today):
            return []

        with pytest.raises(ValueError, match="register_obligation_source"):
            register_hook(HOOK_EVENT, raw)
        assert plugin_obligations_registered() is False
        assert hooks_module._hooks[HOOK_EVENT] == []
        # Controls: the named function takes the same handler, and
        # register_hook still takes every other event.
        register_obligation_source("billing", raw)
        assert plugin_obligations_registered() is True
        register_hook("startup", raw)
        hooks_module._hooks["startup"].remove(raw)
        with pytest.raises(ValueError, match="no dedicated registration"):
            hooks_module._register_dedicated_hook("startup", raw)

    async def test_registering_the_same_handler_again_changes_nothing(self):
        class Plugin:
            def __init__(self):
                self.asked = 0

            async def collect(self, *, user_id, today):
                self.asked += 1
                return [_item("a", today)]

            async def other(self, *, user_id, today):
                return []

        async def plain(*, user_id, today):
            return [_item("p", today)]

        plugin = Plugin()
        # A bound method is a new object on each access — equal, not identical.
        assert plugin.collect is not plugin.collect
        for _ in range(2):
            register_obligation_source("billing", plugin.collect)
            register_obligation_source("plain", plain)
        assert len(hooks_module._hooks[HOOK_EVENT]) == 2
        got = await PluginObligationCollector().collect(1, TODAY)
        assert plugin.asked == 1
        assert sorted(o.key for o in got.items) == ["a", "p"]
        assert got.answered_sources == {"billing", "plain"}
        # Controls: another handler for the source, and the same handler for
        # another source, are still refused.
        with pytest.raises(ValueError, match="already has a handler"):
            register_obligation_source("billing", plugin.other)
        with pytest.raises(ValueError, match="already speaks for"):
            register_obligation_source("second", plugin.collect)
        assert len(hooks_module._hooks[HOOK_EVENT]) == 2

    async def test_clear_hooks_forgets_the_declared_sources(self):
        FakeSource()
        assert sources_module._declared != {}
        others = {e: list(fns) for e, fns in hooks_module._hooks.items() if e != HOOK_EVENT}
        priorities = dict(hooks_module._hook_priorities)
        try:
            hooks_module.clear_hooks()
            assert sources_module._declared == {}
            assert plugin_obligations_registered() is False
            FakeSource()  # the source is free again
        finally:  # clear_hooks took every other event's handlers with it
            hooks_module._hooks.update(others)
            hooks_module._hook_priorities.update(priorities)


@pytest.mark.unit
class TestCollector:
    async def test_no_hook_is_empty(self):
        assert plugin_obligations_registered() is False
        got = await PluginObligationCollector().collect(1, TODAY)
        assert got.items == [] and got.answered_sources == frozenset()

    async def test_items_come_back_sorted_for_the_asked_user(self):
        src = FakeSource({7: [_item("b", TODAY + dt.timedelta(days=9)),
                              _item("a", "2026-06-08")]})
        got = await PluginObligationCollector().collect(7, TODAY)
        assert [(o.source, o.key, o.due) for o in got.items] == [
            ("billing", "a", dt.date(2026, 6, 8)),
            ("billing", "b", TODAY + dt.timedelta(days=9))]
        assert got.answered_sources == {"billing"}
        assert src.asked == [7]
        # Control: another user gets nothing from the same source — and that
        # empty answer is a complete one.
        other = await PluginObligationCollector().collect(8, TODAY)
        assert other.items == [] and other.answered_sources == {"billing"}

    async def test_raising_handler_is_skipped_and_the_other_still_answers(self):
        register_obligation_source("broken", _raising)
        FakeSource({1: [_item("a", TODAY)]})
        got = await PluginObligationCollector().collect(1, TODAY)
        assert [o.key for o in got.items] == ["a"]
        assert got.answered_sources == {"billing"}  # "broken" did not answer

    async def test_slow_handler_is_cut_off_and_benched(self):
        calls = []

        async def slow(*, user_id, today):
            calls.append(user_id)
            await asyncio.sleep(5)
            return [_item("never", today)]

        register_obligation_source("slow", slow)
        FakeSource({1: [_item("a", TODAY)], 2: [_item("b", TODAY)]})
        collector = PluginObligationCollector(timeout=0.05)
        loop = asyncio.get_running_loop()
        started = loop.time()
        first = await collector.collect(1, TODAY)
        second = await collector.collect(2, TODAY)
        assert loop.time() - started < 2
        assert [o.key for o in first.items] == ["a"]
        assert [o.key for o in second.items] == ["b"]
        assert calls == [1]  # not asked again within this run
        assert first.answered_sources == second.answered_sources == {"billing"}
        # Control: a new run asks it again.
        await PluginObligationCollector(timeout=0.05).collect(3, TODAY)
        assert calls == [1, 3]

    async def test_sync_handler_is_never_called(self):
        calls = []

        def sync(*, user_id, today):
            calls.append(user_id)  # would run to its end inside the event loop
            return [_item("sync", today)]

        # Past the registration check, as a plugin poking the registry would.
        sources_module._declared["sync"] = sync
        hooks_module._hooks[HOOK_EVENT].append(sync)
        good = FakeSource({1: [_item("a", TODAY)]})
        got = await PluginObligationCollector().collect(1, TODAY)
        assert calls == []
        assert [o.key for o in got.items] == ["a"]
        assert got.answered_sources == {"billing"}
        assert good.asked == [1]  # control: the async neighbour WAS called

    async def test_handler_without_a_declared_source_is_not_asked(self):
        undeclared = []

        async def raw(*, user_id, today):
            undeclared.append(user_id)
            return [{"source": "billing", **_item("stolen", today)}]

        # register_hook refuses the event; this is a plugin writing the
        # registry itself. The collector still does not ask it.
        hooks_module._hooks[HOOK_EVENT].append(raw)
        FakeSource({1: [_item("a", TODAY)]})
        got = await PluginObligationCollector().collect(1, TODAY)
        assert undeclared == [] and [o.key for o in got.items] == ["a"]

    async def test_handler_raising_cancelled_error_does_not_end_the_run(self):
        async def cancels_itself(*, user_id, today):
            raise asyncio.CancelledError()

        register_obligation_source("selfcancel", cancels_itself)
        FakeSource({1: [_item("a", TODAY)]})
        got = await PluginObligationCollector().collect(1, TODAY)
        assert [o.key for o in got.items] == ["a"]
        assert got.answered_sources == {"billing"}

    async def test_control_cancelling_the_run_itself_still_cancels(self):
        entered = asyncio.Event()

        async def waits(*, user_id, today):
            entered.set()
            await asyncio.sleep(30)

        register_obligation_source("waits", waits)
        task = asyncio.ensure_future(PluginObligationCollector().collect(1, TODAY))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    @pytest.mark.parametrize("bad", [
        "a string",
        {"due": TODAY, "title": "t"},                                   # no key
        {"source": "other", "key": "k", "due": TODAY, "title": "t"},     # foreign source
        {"key": "k k", "due": TODAY, "title": "t"},                      # key alphabet
        {"key": "k" * 129, "due": TODAY, "title": "t"},
        {"key": "k", "due": "next week", "title": "t"},
        {"key": "k", "due": None, "title": "t"},
        {"key": "k", "due": TODAY, "title": "   "},
        {"key": "k", "due": TODAY, "title": 42},
        {"key": "k", "due": TODAY, "title": "t", "detail": ["x"]},
    ])
    async def test_malformed_item_is_dropped_its_neighbour_kept(self, bad):
        FakeSource({1: [bad, _item("good", TODAY)]})
        got = await PluginObligationCollector().collect(1, TODAY)
        assert [o.key for o in got.items] == ["good"]
        assert got.answered_sources == frozenset()  # an answer with a hole forgets nothing

    @pytest.mark.parametrize("twin", [
        {"key": "k", "due": TODAY, "title": "t"},
        {"source": "billing", "key": "k", "due": TODAY, "title": "t"},  # its own source, stated
    ])
    async def test_control_the_well_formed_twin_is_kept(self, twin):
        FakeSource({1: [twin]})
        got = await PluginObligationCollector().collect(1, TODAY)
        assert [(o.source, o.key, o.detail) for o in got.items] == [("billing", "k", "")]
        assert got.answered_sources == {"billing"}

    async def test_not_a_list_is_ignored(self):
        async def wrong(*, user_id, today):
            return {"key": "k"}

        register_obligation_source("wrong", wrong)
        got = await PluginObligationCollector().collect(1, TODAY)
        assert got.items == [] and got.answered_sources == frozenset()

    async def test_text_is_one_plain_line_and_capped(self):
        FakeSource({1: [_item(
            "k", TODAY,
            title="Deadline\r\nEND:VEVENT\x00 <b>now</b>",
            detail="x" * (MAX_DETAIL_CHARS + 50),
        )]})
        (ob,) = (await PluginObligationCollector().collect(1, TODAY)).items
        assert ob.title == "Deadline END:VEVENT <b>now</b>"  # text, not markup; no line break
        assert len(ob.detail) == MAX_DETAIL_CHARS and ob.detail.endswith("…")

    async def test_duplicate_identity_keeps_the_first(self):
        FakeSource({1: [_item("k", TODAY, title="first"), _item("k", TODAY, title="second")]})
        got = await PluginObligationCollector().collect(1, TODAY)
        assert [o.title for o in got.items] == ["first"]

    async def test_item_count_is_bounded(self):
        FakeSource({1: [_item(f"k{i}", TODAY) for i in range(MAX_ITEMS_PER_HANDLER + 5)]})
        got = await PluginObligationCollector().collect(1, TODAY)
        assert len(got.items) == MAX_ITEMS_PER_HANDLER
        assert got.answered_sources == frozenset()


# ---------------------------------------------------------------------------
# deadline notifier
# ---------------------------------------------------------------------------
@pytest.mark.postgres
class TestNotifier:
    async def test_fires_once_and_not_again_on_the_second_run(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "po_once")
        facts_before = await _fact_count(pg_db_session)
        FakeSource({owner.id: [
            _item("period:1", TODAY + dt.timedelta(days=2), title="Billing deadline 2025")]})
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
        FakeSource()
        with pytest.raises(AssertionError):
            await scan_plugin_obligations()

    async def test_other_user_is_neither_notified_nor_asked_about(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "po_owner")
        peer = await _make_user(pg_db_session, "po_peer")
        src = FakeSource({owner.id: [_item("period:2", TODAY + dt.timedelta(days=1),
                                           title="Billing deadline owner only")]})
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
        svc = ObligationDeadlineNotifier(pg_db_session)
        assert (await svc.run_plugin_for_user(owner.id, today=TODAY)).notified == 1

        # The plugin breaks: the same source now raises.
        _unload(good)
        register_obligation_source("billing", _raising)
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
        _unload(_raising)
        register_obligation_source("billing", good)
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
        svc = ObligationDeadlineNotifier(pg_db_session)
        assert (await svc.run_plugin_for_user(owner.id, today=TODAY)).notified == 2
        assert (await svc.run_plugin_for_user(other.id, today=TODAY)).notified == 1

        src.per_user[owner.id] = src.per_user[owner.id][1:]  # period:4 is done
        rep = await svc.run_plugin_for_user(owner.id, today=TODAY)
        assert rep.notified == 0
        assert await _ledger(pg_db_session, owner.id) == {("billing", "period:5", "7d")}
        # Control: the same key of ANOTHER user is untouched.
        assert await _ledger(pg_db_session, other.id) == {("billing", "period:4", "7d")}
        # The last one goes too: an empty answer is a complete answer.
        src.per_user[owner.id] = []
        await svc.run_plugin_for_user(owner.id, today=TODAY)
        assert await _ledger(pg_db_session, owner.id) == set()

    async def test_only_a_source_that_answered_is_forgotten(self, pg_db_session, monkeypatch):
        """Review finding: one plugin answering must not cost another plugin,
        which failed to load, its ledger rows."""
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "po_sources")
        due = TODAY + dt.timedelta(days=5)
        billing = FakeSource({owner.id: [_item("period:1", due, title="Billing deadline one")]})
        lease = FakeSource({owner.id: [_item("unit:1", due, title="Lease deadline one")]},
                           source="lease")
        svc = ObligationDeadlineNotifier(pg_db_session)
        assert (await svc.run_plugin_for_user(owner.id, today=TODAY)).notified == 2

        # "lease" is not loaded in this run; "billing" answers that its item is done.
        _unload(lease)
        billing.per_user[owner.id] = []
        await svc.run_plugin_for_user(owner.id, today=TODAY)
        assert await _ledger(pg_db_session, owner.id) == {("lease", "unit:1", "7d")}
        # It comes back with the same item: the bucket does not fire again.
        hooks_module._hooks[HOOK_EVENT].append(lease)
        back = await svc.run_plugin_for_user(owner.id, today=TODAY)
        assert back.notified == 0 and back.skipped_ledger == 1
        # Control: once "lease" itself answers that the item is done, its row goes.
        lease.per_user[owner.id] = []
        await svc.run_plugin_for_user(owner.id, today=TODAY)
        assert await _ledger(pg_db_session, owner.id) == set()

    async def test_malformed_item_is_never_delivered(self, pg_db_session, monkeypatch):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "po_malformed")
        due = TODAY + dt.timedelta(days=1)
        FakeSource({owner.id: [
            {"key": "bad", "due": due, "title": {"raw": "RAWPAYLOAD"}},
            _item("ok", due, title="Billing deadline well formed"),
        ]})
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
        FakeSource({owner.id: [
            _item("far", TODAY + dt.timedelta(days=40), title="Billing deadline far out"),
            _item("old", TODAY - dt.timedelta(days=400), title="Billing deadline long past"),
        ]})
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
# the content dedup of the notification service (review finding)
# ---------------------------------------------------------------------------
# The ``semantic_dedup_on`` fixture (conftest) switches the real check on.
@pytest.mark.postgres
class TestNotifierUnderSemanticDedup:
    async def test_control_the_dedup_does_swallow_a_look_alike(
        self, pg_db_session, monkeypatch, semantic_dedup_on,
    ):
        """The harness is real: with the dedup left on, the second of two
        look-alike notifications for one user is refused. (Across recipients
        the check no longer compares at all, #1754 —
        ``test_notification_semantic_dedup_pg.py``.)"""
        _commit_as_flush(pg_db_session, monkeypatch)
        a = await _make_user(pg_db_session, "sd_ctl_a")
        svc = NotificationService(pg_db_session)
        kwargs = dict(event_type="obligation.deadline", source="obligation_notifier",
                      privacy="personal", urgency="info", target_user_id=a.id)
        await svc.process_webhook(title="Frist: one", message="m1", **kwargs)
        with pytest.raises(ValueError, match="Semantic duplicate"):
            await svc.process_webhook(title="Frist: two", message="m2", **kwargs)
        # And dedup=False is what lets it through.
        await svc.process_webhook(title="Frist: two", message="m2", dedup=False, **kwargs)
        assert len(await _notifs(pg_db_session, a.id)) == 2

    async def test_two_look_alike_items_of_one_user_both_arrive(
        self, pg_db_session, monkeypatch, semantic_dedup_on,
    ):
        _commit_as_flush(pg_db_session, monkeypatch)
        owner = await _make_user(pg_db_session, "sd_two")
        due = TODAY + dt.timedelta(days=5)
        FakeSource({owner.id: [
            _item("period:2024", due, title="Billing deadline 2024"),
            _item("period:2025", due, title="Billing deadline 2025"),
        ]})
        rep = await ObligationDeadlineNotifier(pg_db_session).run_plugin_for_user(
            owner.id, today=TODAY)
        assert rep.notified == 2 and rep.notes == []
        assert [t for t, _ in await _notifs(pg_db_session, owner.id)] == [
            "Frist: Billing deadline 2024", "Frist: Billing deadline 2025"]
        assert await _ledger(pg_db_session, owner.id) == {
            ("billing", "period:2024", "7d"), ("billing", "period:2025", "7d")}

    async def test_one_item_of_two_owners_reaches_both(
        self, pg_db_session, monkeypatch, semantic_dedup_on,
    ):
        _commit_as_flush(pg_db_session, monkeypatch)
        a = await _make_user(pg_db_session, "sd_owner_a")
        b = await _make_user(pg_db_session, "sd_owner_b")
        shared = _item("period:2025", TODAY + dt.timedelta(days=5), title="Billing deadline shared")
        FakeSource({a.id: [shared], b.id: [shared]})
        svc = ObligationDeadlineNotifier(pg_db_session)
        assert (await svc.run_plugin_for_user(a.id, today=TODAY)).notified == 1
        rep_b = await svc.run_plugin_for_user(b.id, today=TODAY)
        assert rep_b.notified == 1 and rep_b.notes == []
        assert len(await _notifs(pg_db_session, a.id)) == 1
        assert len(await _notifs(pg_db_session, b.id)) == 1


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
        FakeSource({owner.id: [
            _item("period:1", TODAY - dt.timedelta(days=200), title="Billing deadline digest")]})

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
        register_obligation_source("billing", _raising)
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
        FakeSource({owner.id: [
            {"key": "bad", "due": "soon", "title": "RAWPAYLOAD"},
            _item("far", TODAY + dt.timedelta(days=horizon + 30), title="Billing deadline beyond"),
            _item("ok", TODAY + dt.timedelta(days=2), title="Billing deadline listed"),
        ]})
        rep = await ObligationDigest(pg_db_session).run_for_user(owner.id, today=TODAY)
        assert rep.sent == 1 and rep.obligations == 1
        ((_, message),) = await _notifs(pg_db_session, owner.id, "obligation_digest")
        assert "Billing deadline listed" in message
        assert "RAWPAYLOAD" not in message and "beyond" not in message

    async def test_no_transaction_is_held_across_the_handler_call(self, pg_db_session, monkeypatch):
        """The session's reads are committed before a plugin is asked."""
        events: list[str] = []
        _commit_as_flush(pg_db_session, monkeypatch, events)
        owner = await _make_user(pg_db_session, "pd_txn")

        async def _ask(*, user_id, today):
            events.append("ask")
            return []

        register_obligation_source("billing", _ask)
        await ObligationDigest(pg_db_session).run_for_user(owner.id, today=TODAY)
        assert events == ["commit", "ask"]

    async def test_control_no_hook_adds_no_commit(self, pg_db_session, monkeypatch):
        events: list[str] = []
        _commit_as_flush(pg_db_session, monkeypatch, events)
        owner = await _make_user(pg_db_session, "pd_txn_ctl")
        await ObligationDigest(pg_db_session).run_for_user(owner.id, today=TODAY)
        assert events == []  # nothing open, nothing sent, nothing committed


# ---------------------------------------------------------------------------
# agenda routes
# ---------------------------------------------------------------------------
@pytest.mark.postgres
class TestAgenda:
    async def test_list_is_the_callers_own(self, pg_db_session, monkeypatch):
        monkeypatch.setattr(settings, "auth_enabled", True)
        _commit_as_flush(pg_db_session, monkeypatch)
        from api.routes.atoms import get_obligations, get_plugin_obligations

        owner = await _make_user(pg_db_session, "pa_owner")
        peer = await _make_user(pg_db_session, "pa_peer")
        today = dt.date.today()
        FakeSource({owner.id: [
            _item("late", today + dt.timedelta(days=60), title="Billing deadline later"),
            _item("soon", today + dt.timedelta(days=3), title="Billing deadline <i>soon</i>"),
            {"key": "bad", "due": today, "title": None},
        ]})

        mine = await get_plugin_obligations(due_before=None, db=pg_db_session, current_user=owner)
        assert [(o.source, o.key, o.due) for o in mine] == [
            ("billing", "soon", (today + dt.timedelta(days=3)).isoformat()),
            ("billing", "late", (today + dt.timedelta(days=60)).isoformat()),
        ]
        assert mine[0].title == "Billing deadline <i>soon</i>"  # plain text, escaped by the client
        assert mine[0].detail == "Statement must be sent."
        capped = await get_plugin_obligations(
            due_before=today + dt.timedelta(days=30), db=pg_db_session, current_user=owner)
        assert [o.key for o in capped] == ["soon"]
        # Another user's agenda never shows them.
        assert await get_plugin_obligations(
            due_before=None, db=pg_db_session, current_user=peer) == []
        # The document agenda is a different list and does not grow.
        assert await get_obligations(due_before=None, limit=50, offset=0,
                                     db=pg_db_session, current_user=owner) == []

    async def test_no_hook_and_raising_hook_give_an_empty_list(self, pg_db_session, monkeypatch):
        monkeypatch.setattr(settings, "auth_enabled", True)
        events: list[str] = []
        _commit_as_flush(pg_db_session, monkeypatch, events)
        from api.routes.atoms import get_plugin_obligations

        owner = await _make_user(pg_db_session, "pa_nohook")
        assert await get_plugin_obligations(
            due_before=None, db=pg_db_session, current_user=owner) == []
        assert events == []  # no hook: the route does nothing it did not do before
        register_obligation_source("billing", _raising)
        assert await get_plugin_obligations(
            due_before=None, db=pg_db_session, current_user=owner) == []
        # Control: a working hook for the same user does show up.
        _unload(_raising)
        FakeSource({owner.id: [_item("k", dt.date.today())]})
        assert len(await get_plugin_obligations(
            due_before=None, db=pg_db_session, current_user=owner)) == 1

    async def test_routes_end_their_transaction_before_asking(self, pg_db_session, monkeypatch):
        monkeypatch.setattr(settings, "auth_enabled", True)
        events: list[str] = []
        _commit_as_flush(pg_db_session, monkeypatch, events)
        from api.routes.atoms import export_obligations_ics, get_plugin_obligations

        owner = await _make_user(pg_db_session, "pa_txn")

        async def _ask(*, user_id, today):
            events.append("ask")
            return []

        register_obligation_source("billing", _ask)
        await get_plugin_obligations(due_before=None, db=pg_db_session, current_user=owner)
        assert events == ["commit", "ask"]
        events.clear()
        await export_obligations_ics(due_before=None, db=pg_db_session, current_user=owner)
        assert events == ["commit", "ask"]

    async def test_ics_carries_the_callers_plugin_items_only(self, pg_db_session, monkeypatch):
        monkeypatch.setattr(settings, "auth_enabled", True)
        _commit_as_flush(pg_db_session, monkeypatch)
        from api.routes.atoms import export_obligations_ics

        owner = await _make_user(pg_db_session, "pa_ics")
        peer = await _make_user(pg_db_session, "pa_ics_peer")
        due = dt.date.today() + dt.timedelta(days=5)

        async def _ics(user) -> str:
            res = await export_obligations_ics(due_before=None, db=pg_db_session, current_user=user)
            return res.body.decode()

        # Control: without a hook the file has no plugin event.
        assert "BEGIN:VEVENT" not in await _ics(owner)

        FakeSource({owner.id: [
            _item("period:9", due, title="Billing deadline; export\nEND:VCALENDAR")]})
        body = await _ics(owner)
        assert "UID:obligation:billing:period:9@renfield" in body
        assert f"DTSTART;VALUE=DATE:{due.strftime('%Y%m%d')}" in body
        assert "SUMMARY:Frist: Billing deadline\\; export END:VCALENDAR" in body
        assert "DESCRIPTION:Statement must be sent." in body
        # The line break in the title did not become a content line of its own.
        assert body.split("\r\n").count("END:VCALENDAR") == 1
        assert "obligation:billing" not in await _ics(peer)

    async def test_ics_uids_of_two_sources_cannot_collide(self, pg_db_session, monkeypatch):
        """`-` is in both alphabets: source `a-b` + key `c` and source `a` +
        key `b-c` must not share a UID."""
        monkeypatch.setattr(settings, "auth_enabled", True)
        _commit_as_flush(pg_db_session, monkeypatch)
        from api.routes.atoms import export_obligations_ics

        owner = await _make_user(pg_db_session, "pa_uid")
        due = dt.date.today() + dt.timedelta(days=5)
        FakeSource({owner.id: [_item("c", due)]}, source="a-b")
        FakeSource({owner.id: [_item("b-c", due)]}, source="a")
        res = await export_obligations_ics(due_before=None, db=pg_db_session, current_user=owner)
        uids = [ln for ln in res.body.decode().split("\r\n") if ln.startswith("UID:")]
        assert sorted(uids) == ["UID:obligation:a-b:c@renfield", "UID:obligation:a:b-c@renfield"]
        # Control: joined with `-`, as before, the two would be ONE uid.
        assert "-".join(("a-b", "c")) == "-".join(("a", "b-c"))
