"""Calls Renfield answered itself (#1696, step 3): stored note + transcript, notification, page, retention.

The trust boundary under test: the caller's words reach the call row and the
(confidential) notification text, but never the embedding model or a dedup of
the notification pipeline.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import select, update

import services.telephony_calls_store as store
from api.routes import telephony_calls as route
from models.database import Notification, TelephonyCall, _utcnow
from tests.backend.test_kg_contact_points import _make_user

OFFER = {"call_id": "1764.7", "did": "+4921611234567", "caller": "+491701234567", "ts": 0}
SAID = "Hier ist Erika Beispiel, es geht um die Heizung"


class Note:
    note = {"name": "Erika Beispiel", "reason": "Heizung tropft", "callback": "0170 1234567"}


class NoNote:
    note = {}


# --------------------------------------------------------------------------- pure


def test_clean_note_bounds_strips_and_drops():
    out = store.clean_note({
        "name": "Erika​ <b>Beispiel</b>" + "x" * 200,
        "reason": "siehe https://evil.example/x und **dringend**",
        "callback": "+49 (170) 123-4567 ext",
        "extra": "ignored",
    })
    assert out["name"].startswith("Erika Beispiel") and len(out["name"]) <= store.NAME_CHARS
    assert "<" not in out["name"] and "​" not in out["name"]
    assert "https://" not in out["reason"] and "(Link entfernt)" in out["reason"]
    assert "*" not in out["reason"]
    assert out["callback"] == "+491701234567"
    assert "extra" not in out
    assert store.clean_note({"callback": "12"}) == {}  # too short to be a number
    assert store.clean_note(None) == {}


def test_note_text():
    assert store.note_text({"name": "A", "reason": "B", "callback": "+491701234567"}) == (
        "Name: A · Anliegen: B · Rückruf: 01701234567"
    )
    assert store.note_text({}) == ""


# --------------------------------------------------------------------------- real Postgres


@pytest.fixture
def db_env(monkeypatch, pg_db_session):
    @asynccontextmanager
    async def _session():
        yield pg_db_session

    import services.database as dbmod

    monkeypatch.setattr(dbmod, "AsyncSessionLocal", _session)
    from services.notification_service import NotificationService

    emitted: list[int] = []
    embedded: list[str] = []

    async def emit(user_id, reason):
        emitted.append(user_id)

    async def embed(self, text):
        embedded.append(text)
        return None

    monkeypatch.setattr(NotificationService, "_emit_changed", staticmethod(emit))
    monkeypatch.setattr(NotificationService, "_get_embedding", embed)
    monkeypatch.setattr(store.settings, "proactive_semantic_dedup_enabled", True)
    monkeypatch.setattr(store.settings, "caller_lookup_enabled", False)
    monkeypatch.setattr(store.settings, "telephony_agent_retention_days", 30)
    return {"emitted": emitted, "embedded": embedded}


async def _calls(db):
    return (await db.execute(select(TelephonyCall))).scalars().all()


async def _notes(db):
    return (await db.execute(select(Notification).where(Notification.event_type == store.EVENT_TYPE))).scalars().all()


@pytest.mark.database
class TestRecorder:
    async def test_full_call_is_stored_and_notified_without_caller_text_in_the_embedding(self, pg_db_session, db_env):
        db = pg_db_session
        a, b = await _make_user(db, "a"), await _make_user(db, "b")
        await db.commit()
        rec = store.DbCallRecorder(OFFER)
        await rec.start(OFFER)
        await rec.start(OFFER)  # a repeated start makes no second row
        await rec.turn("renfield", "Hallo, hier ist Renfield, ein KI-Assistent.")
        await rec.turn("caller", SAID)
        await rec.finish("done", Note())

        [call] = await _calls(db)
        assert call.line == OFFER["did"] and call.caller == OFFER["caller"]
        assert [t["s"] for t in call.transcript] == ["renfield", "caller"]
        assert call.transcript[1]["t"] == SAID
        assert call.note == {"name": "Erika Beispiel", "reason": "Heizung tropft", "callback": "01701234567"}
        assert call.end_reason == "done" and call.ended_at is not None
        assert timedelta(days=29) < call.expires_at - call.started_at <= timedelta(days=30, minutes=1)

        rows = await _notes(db)
        assert sorted(r.target_user_id for r in rows) == sorted([a.id, b.id])
        for r in rows:
            assert r.title == "Gesprächsnotiz von 01701234567 an 021611234567"
            assert "Name: Erika Beispiel · Anliegen: Heizung tropft · Rückruf: 01701234567" in r.message
            assert r.message.endswith(store.NOTE_SUFFIX)
            assert r.privacy == "confidential"
            assert r.source_data["call_record_id"] == call.id
        # The caller's words never went to the embedding model
        assert db_env["embedded"], "semantic dedup ran"
        for text in db_env["embedded"]:
            assert "Erika" not in text and "Heizung" not in text
        # one bell refresh when each row is created, one when the note is written in
        assert sorted(db_env["emitted"]) == sorted([a.id, b.id] * 2)

    async def test_hangup_without_note_and_silent_ends(self, pg_db_session, db_env):
        db = pg_db_session
        await _make_user(db, "a")
        await db.commit()
        rec = store.DbCallRecorder({**OFFER, "call_id": "h1", "caller": "anonymous"})
        await rec.start(rec.offer)
        await rec.finish("caller_hangup", NoNote())
        [n] = await _notes(db)
        assert n.message.endswith(": aufgelegt, ohne Nachricht")
        assert "Unbekannt" in n.title
        [call] = await _calls(db)
        assert call.caller == "anonymous" and call.note is None

        rec2 = store.DbCallRecorder({**OFFER, "call_id": "h2"})
        await rec2.start(rec2.offer)
        await rec2.finish("connect_failed", NoNote())  # the gateway sent the caller to the answering machine
        assert len(await _notes(db)) == 1

    async def test_turns_are_bounded_and_unknown_calls_ignored(self, pg_db_session, db_env, monkeypatch):
        monkeypatch.setattr(store, "MAX_TURNS_STORED", 2)
        rec = store.DbCallRecorder({**OFFER, "call_id": "b1"})
        await rec.start(rec.offer)
        for _ in range(4):
            await rec.turn("caller", "x" * 900)
        [call] = await _calls(pg_db_session)
        assert len(call.transcript) == 2 and len(call.transcript[0]["t"]) == store.MAX_TURN_CHARS
        ghost = store.DbCallRecorder({"call_id": "never-started"})
        await ghost.turn("caller", "x")
        await ghost.finish("done", Note())  # no row: nothing to do, no error
        assert await _notes(pg_db_session) == []

    async def test_note_is_written_once(self, pg_db_session, db_env):
        db = pg_db_session
        await _make_user(db, "a")
        await db.commit()
        rec = store.DbCallRecorder(OFFER)
        await rec.start(OFFER)
        await rec.finish("done", Note())
        await store._write_note_into_rows(OFFER["call_id"], {"name": "Zweiter"}, "done")
        [n] = await _notes(db)
        assert "Zweiter" not in n.message


@pytest.mark.database
class TestRetentionAndDelete:
    async def test_cleanup_deletes_expired_calls_and_their_notifications(self, pg_db_session, db_env):
        db = pg_db_session
        await _make_user(db, "a")
        await db.commit()
        for cid in ("old", "new"):
            rec = store.DbCallRecorder({**OFFER, "call_id": cid})
            await rec.start(rec.offer)
            await rec.finish("done", Note())
        await db.execute(
            update(TelephonyCall).where(TelephonyCall.call_id == "old").values(expires_at=_utcnow() - timedelta(minutes=1))
        )
        await db.commit()
        assert await store.cleanup_expired(db) == 1
        assert [c.call_id for c in await _calls(db)] == ["new"]
        assert [n.source_data["call_id"] for n in await _notes(db)] == ["new"]
        assert await store.cleanup_expired(db) == 0

        from services.scheduled_tasks import builtins

        assert await builtins._telephony_call_cleanup_handler(None, {}) is None

    async def test_delete_call(self, pg_db_session, db_env):
        db = pg_db_session
        await _make_user(db, "a")
        await db.commit()
        rec = store.DbCallRecorder(OFFER)
        await rec.start(OFFER)
        await rec.finish("done", Note())
        [call] = await _calls(db)
        assert await store.delete_call(db, call.id) is True
        assert await _calls(db) == [] and await _notes(db) == []
        assert await store.delete_call(db, call.id) is False


@pytest.mark.database
class TestRoutes:
    @pytest.fixture
    def on(self, monkeypatch):
        monkeypatch.setattr(route.settings, "telephony_enabled", True)
        monkeypatch.setattr(route.settings, "telephony_inbound_agent_enabled", True)
        monkeypatch.setattr(route.settings, "auth_enabled", True)

    async def test_list_detail_delete(self, pg_db_session, db_env, on):
        db = pg_db_session
        user = await _make_user(db, "a")
        await db.commit()
        rec = store.DbCallRecorder(OFFER)
        await rec.start(OFFER)
        await rec.turn("caller", SAID)
        await rec.finish("done", Note())
        [listed] = await route.list_calls(user=user, db=db)
        assert listed["name"] == "Erika Beispiel" and listed["callback"] == "01701234567"
        detail = await route.get_call(listed["id"], user=user, db=db)
        assert detail["transcript"] == [{"speaker": "caller", "text": SAID}]
        await route.delete_call(listed["id"], user=user, db=db)
        with pytest.raises(HTTPException) as exc:
            await route.get_call(listed["id"], user=user, db=db)
        assert exc.value.status_code == 404
        with pytest.raises(HTTPException) as exc:
            await route.delete_call(listed["id"], user=user, db=db)
        assert exc.value.status_code == 404

    async def test_access_rules(self, pg_db_session, db_env, monkeypatch):
        db = pg_db_session
        user = await _make_user(db, "a")
        device = await _make_user(db, "d")
        device.is_device_account = True
        await db.commit()
        monkeypatch.setattr(route.settings, "telephony_enabled", False)
        with pytest.raises(HTTPException) as exc:
            await route.list_calls(user=user, db=db)
        assert exc.value.status_code == 404
        monkeypatch.setattr(route.settings, "telephony_enabled", True)
        # telephony on, agent off (an instance with voicemail/fax only): no calls page either
        monkeypatch.setattr(route.settings, "telephony_inbound_agent_enabled", False)
        with pytest.raises(HTTPException) as exc:
            await route.list_calls(user=user, db=db)
        assert exc.value.status_code == 404
        monkeypatch.setattr(route.settings, "telephony_inbound_agent_enabled", True)
        monkeypatch.setattr(route.settings, "auth_enabled", False)
        with pytest.raises(HTTPException) as exc:
            await route.list_calls(user=user, db=db)
        assert exc.value.status_code == 403
        monkeypatch.setattr(route.settings, "auth_enabled", True)
        for who in (None, device):
            with pytest.raises(HTTPException) as exc:
                await route.list_calls(user=who, db=db)
            assert exc.value.status_code == 403


@pytest.mark.database
class TestOrphansHintAndLink:
    async def test_a_call_cut_off_by_a_crash_gets_an_aborted_note(self, pg_db_session, db_env):
        db = pg_db_session
        await _make_user(db, "a")
        await db.commit()
        rec = store.DbCallRecorder(OFFER)
        await rec.start(OFFER)
        await rec.turn("caller", SAID)  # ... and then the pod died: finish() never ran
        fresh = store.DbCallRecorder({**OFFER, "call_id": "still-running"})
        await fresh.start(fresh.offer)
        await db.execute(
            update(TelephonyCall).where(TelephonyCall.call_id == OFFER["call_id"])
            .values(started_at=_utcnow() - timedelta(minutes=11))
        )
        await db.commit()
        assert await store.close_orphans() == 1
        assert await store.close_orphans() == 0  # once
        calls = {c.call_id: c for c in await _calls(db)}
        assert calls[OFFER["call_id"]].end_reason == store.ABORTED
        assert calls["still-running"].ended_at is None  # a running call is left alone
        [n] = await _notes(db)
        assert "abgebrochen" in n.message and SAID not in n.message
        assert calls[OFFER["call_id"]].transcript[0]["t"] == SAID  # what was said is kept

        from services.scheduled_tasks import builtins

        assert await builtins._telephony_call_cleanup_handler(None, {}) is None

    async def test_name_hint_per_recipient_and_bell_link(self, pg_db_session, db_env, monkeypatch):
        from api.routes.notifications import _notification_to_response
        from services import caller_lookup

        db = pg_db_session
        a, b = await _make_user(db, "a"), await _make_user(db, "b")
        await db.commit()
        monkeypatch.setattr(store.settings, "caller_lookup_enabled", True)
        monkeypatch.setattr(store.settings, "contact_points_enabled", True)

        async def resolve(caller, user_id):
            return caller_lookup.CallerHint(names=("Erika Beispiel",), source="kg") if user_id == a.id else None

        monkeypatch.setattr(caller_lookup, "resolve_caller", resolve)
        rec = store.DbCallRecorder(OFFER)
        await rec.start(OFFER)
        await rec.finish("done", NoNote())
        rows = {r.target_user_id: r for r in await _notes(db)}
        assert rows[a.id].title.startswith("Gesprächsnotiz von Erika Beispiel")
        assert "nicht geprüft" in rows[a.id].message
        assert rows[b.id].title.startswith("Gesprächsnotiz von 01701234567")
        [call] = await _calls(db)
        assert _notification_to_response(rows[b.id]).link == f"/calls/{call.id}"


def test_link_only_for_call_notes_with_an_integer_id():
    from types import SimpleNamespace

    from api.routes.notifications import _notification_link

    def n(event_type, data):
        return SimpleNamespace(event_type=event_type, source_data=data)

    assert _notification_link(n("telephony.call_note", {"call_record_id": 7})) == "/calls/7"
    assert _notification_link(n("telephony.call_note", {"call_record_id": "7/../x"})) is None
    assert _notification_link(n("telephony.call_note", {"call_record_id": True})) is None
    assert _notification_link(n("telephony.voicemail", {"call_record_id": 7})) is None
    assert _notification_link(n("telephony.call_note", None)) is None


@pytest.mark.parametrize(
    ("telephony", "agent", "auth", "expected"),
    [
        (True, True, True, True),
        (True, False, True, False),  # voicemail/fax only (no agent): no calls page
        (False, True, True, False),
        (True, True, False, False),
    ],
)
async def test_features_flag_needs_telephony_agent_and_auth(monkeypatch, telephony, agent, auth, expected):
    from types import SimpleNamespace

    from api.routes.config import get_features
    from utils.config import settings as cfg

    monkeypatch.setattr(cfg, "telephony_enabled", telephony)
    monkeypatch.setattr(cfg, "telephony_inbound_agent_enabled", agent)
    monkeypatch.setattr(cfg, "auth_enabled", auth)
    request = SimpleNamespace(app=SimpleNamespace(routes=[], state=SimpleNamespace()))
    flags = await get_features(request=request, _current_user=None)
    assert flags.telephony_calls_enabled is expected
