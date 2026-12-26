"""Reminder by phone call (#1683, Telefonie Phase 4, part 2).

What must hold:
- dark instance: create_reminder's tool text is byte-identical, a stray by_call stores nothing new;
- by_call is accepted only for a caller who may be called (same gate as internal.phone_call);
- at FIRING time the gate is checked again; any doubt delivers the ordinary notification;
- a placed call is never retried (the claim stays), an unanswered one becomes a notification.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from models.database import REMINDER_CHANNEL_CALL, REMINDER_FIRED, REMINDER_PENDING, Reminder

MOBILE = "+491701234567"


# --------------------------------------------------------------------------- tool definition


@pytest.mark.unit
def test_the_call_option_covers_a_request_that_continues_a_call():
    """"And again in an hour" after a call is a reminder BY CALL.

    Qwen4 dropped `by_call` on that turn (0 of 5) once the reminder text
    contract changed, and still answered that it would ring.
    """
    from services.reminder_tool import CALL_OPTION_PARAM

    assert "repeats or continues a phone call" in CALL_OPTION_PARAM


def test_the_call_contract_says_what_to_do_about_somebody_else():
    """"Call him back" cannot ring anyone: the contract says to name the number.

    With only "never another person or number" the agent refused and told the
    user to look the number up, although it stood in the call list above.
    """
    from services.phone_call_tool import PHONE_CALL_TOOL

    contract = PHONE_CALL_TOOL["internal.phone_call"]["description"]
    assert "never another person or number" in contract
    assert "do not call: answer with that person's number" in contract


def test_the_call_option_is_advertised_only_while_calls_are_on(monkeypatch):
    from services import agent_tools
    from services import telephony_outbound as to
    from services.reminder_tool import REMINDER_TOOL

    def definition():
        reg = agent_tools.AgentToolRegistry.__new__(agent_tools.AgentToolRegistry)
        reg._tools = {}
        reg._register_internal_tools()
        return reg._tools["internal.create_reminder"]

    monkeypatch.setattr(to.settings, "telephony_enabled", True)
    monkeypatch.setattr(to.settings, "telephony_outbound_enabled", False)
    off = definition()
    assert "by_call" not in off.parameters
    assert off.description == REMINDER_TOOL["internal.create_reminder"]["description"]
    monkeypatch.setattr(to.settings, "telephony_outbound_enabled", True)
    assert "by_call" in definition().parameters


# --------------------------------------------------------------------------- create


@pytest.fixture
def create(monkeypatch):
    import services.reminder_tool as rt
    from services import telephony_outbound as to

    stored: list[dict] = []
    gate = {"number": MOBILE, "refusal": None}

    class Row:
        id = 1
        room_name = None
        trigger_at = datetime(2026, 11, 29, 6, 0)

    class Svc:
        def __init__(self, db):
            pass

        async def create_reminder(self, **kw):
            stored.append(kw)
            return Row()

    @asynccontextmanager
    async def session():
        yield None

    async def own_number(uid, perms):
        return (None, gate["refusal"]) if gate["refusal"] else (gate["number"], None)

    import services.phone_call_tool as pt
    import services.reminder_service as rs

    monkeypatch.setattr(rt.settings, "proactive_reminders_enabled", True)
    monkeypatch.setattr(to.settings, "telephony_enabled", True)
    monkeypatch.setattr(to.settings, "telephony_outbound_enabled", True)
    monkeypatch.setattr(rs, "ReminderService", Svc)
    monkeypatch.setattr("services.database.AsyncSessionLocal", session)
    monkeypatch.setattr(pt, "own_number", own_number)
    return rt, stored, gate


@pytest.mark.unit
async def test_by_call_stores_the_call_channel(create):
    rt, stored, _ = create
    res = await rt.create_reminder(
        {"message": "Ofen", "trigger_at": "um 7:00", "by_call": True}, user_id=7, user_permissions=["telephony.call"]
    )
    assert res["success"] and "by phone call" in res["message"]
    assert stored[0]["delivery_channel"] == REMINDER_CHANNEL_CALL


@pytest.mark.unit
async def test_by_call_refused_for_someone_who_may_not_be_called(create):
    rt, stored, gate = create
    gate["refusal"] = "Für dich ist keine bestätigte Telefonnummer hinterlegt."
    res = await rt.create_reminder({"message": "Ofen", "trigger_at": "um 7:00", "by_call": "true"}, user_id=7)
    assert not res["success"] and "Telefonnummer" in res["message"] and stored == []


@pytest.mark.unit
async def test_dark_instance_ignores_a_stray_by_call(create, monkeypatch):
    from services import telephony_outbound as to

    rt, stored, _ = create
    monkeypatch.setattr(to.settings, "telephony_outbound_enabled", False)
    res = await rt.create_reminder({"message": "Ofen", "trigger_at": "um 7:00", "by_call": True}, user_id=7)
    assert res["success"] and "delivery_channel" not in stored[0]
    plain = await rt.create_reminder({"message": "Ofen", "trigger_at": "um 7:00"}, user_id=7)
    assert "by phone call" not in plain["message"] and "delivery_channel" not in stored[1]


# --------------------------------------------------------------------------- firing


@pytest.fixture
def firing(db_session, monkeypatch):
    import services.phone_call_tool as pt
    import services.reminder_service as rs
    from services import telephony_outbound as to

    calls: list[dict] = []
    gate = {"refusal": None, "raise": None}

    @asynccontextmanager
    async def session():
        yield db_session

    async def own_number(uid, perms):
        return (None, gate["refusal"]) if gate["refusal"] else (MOBILE, None)

    async def place_call(**kw):
        if gate["raise"]:
            raise gate["raise"]
        calls.append(kw)

    monkeypatch.setattr(rs.settings, "proactive_reminders_enabled", True)
    monkeypatch.setattr(to.settings, "telephony_enabled", True)
    monkeypatch.setattr(to.settings, "telephony_outbound_enabled", True)
    monkeypatch.setattr(pt, "own_number", own_number)
    monkeypatch.setattr(to, "place_call", place_call)

    async def run():
        fire = AsyncMock(return_value={"notification_id": None})
        with (
            patch("services.database.AsyncSessionLocal", session),
            patch("services.notification_service.NotificationService.process_webhook", fire),
        ):
            await rs.check_due_reminders()
        return fire

    return run, calls, gate


async def _due(db, channel=REMINDER_CHANNEL_CALL) -> int:
    from tests.backend.dbrows import ensure_user

    user = await ensure_user(db, 4711, permissions=["telephony.call"])
    await db.commit()
    row = Reminder(
        message="Ofen   aus",
        trigger_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1),
        status=REMINDER_PENDING,
        user_id=user.id,
        delivery_channel=channel,
    )
    db.add(row)
    await db.commit()
    return row.id


async def _status(db, rid):
    db.expire_all()
    return (await db.execute(select(Reminder).where(Reminder.id == rid))).scalar_one().status


@pytest.mark.database
async def test_a_call_reminder_rings_instead_of_notifying(db_session, firing):
    run, calls, _ = firing
    rid = await _due(db_session)
    fire = await run()
    fire.assert_not_awaited()
    assert len(calls) == 1
    assert calls[0]["purpose"] == "reminder" and calls[0]["text"] == "Erinnerung: Ofen aus"
    assert calls[0]["number"] == MOBILE
    assert await _status(db_session, rid) == REMINDER_FIRED
    await run()  # fired once, never again
    assert len(calls) == 1


@pytest.mark.database
@pytest.mark.parametrize("case", ["refused", "raises"])
async def test_any_doubt_at_firing_time_delivers_the_notification(db_session, firing, case):
    run, calls, gate = firing
    if case == "refused":
        gate["refusal"] = "Du hast keine Berechtigung, von mir angerufen zu werden."
    else:
        from services.telephony_outbound import CallError

        gate["raise"] = CallError("Das Telefonie-Gateway ist gerade nicht erreichbar.", "gateway")
    rid = await _due(db_session)
    fire = await run()
    fire.assert_awaited_once()
    assert calls == [] and await _status(db_session, rid) == REMINDER_FIRED


@pytest.mark.database
async def test_an_ordinary_reminder_never_rings(db_session, firing):
    run, calls, _ = firing
    await _due(db_session, channel=None)
    fire = await run()
    fire.assert_awaited_once()
    assert calls == []


# --------------------------------------------------------------------------- result


@pytest.mark.unit
async def test_an_unanswered_reminder_call_becomes_a_reminder_notice(monkeypatch):
    import json

    from services import telephony_outbound as to

    data = {
        "telephony:outcall:" + "a" * 32: json.dumps(
            {"user_id": 7, "purpose": "reminder", "text": "Erinnerung: Ofen aus"}
        )
    }

    class R:
        async def get(self, k):
            return data.get(k)

        async def delete(self, k):
            data.pop(k, None)

    notes = []

    async def notify(uid, title, message):
        notes.append((uid, title, message))

    import services.redis_client as rc

    monkeypatch.setattr(rc, "get_redis", lambda: R())
    monkeypatch.setattr(to, "_notify", notify)
    await to.handle_call_result({"type": "call_result", "id": "a" * 32, "status": "no_answer"})
    assert notes == [(7, "Erinnerung (Anruf nicht angenommen)", "Ofen aus")]
