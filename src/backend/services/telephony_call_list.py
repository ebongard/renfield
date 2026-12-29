"""Call list: who called which line, when and for how long -- metadata only.

``internal.list_calls`` ("wer hat gestern angerufen?") asks the telephony gateway
on demand (``GET /v1/calls``, the instance token, the pinned CA), which reads
Asterisk's call detail records. Renfield stores nothing: no table, no retention
of its own.

The boundary: a caller's WORDS never reach the agent (untrusted third-party text;
anyone who dials could speak instructions to an agent with household rights --
docs/design/telephony-inbound-agent.md, invariant 3). So the result holds numbers
and times only. The gateway sits in the DMZ and is not trusted either: every field
of its answer is re-validated here (a number must look like a number, a status be
one of the known ones) and nothing else is passed on. No name beside a number
either -- a contact name is untrusted text and stays out of a model prompt
(``caller_lookup``).

Who may read = who gets the call notifications: an active human account, auth on.
Registered only while TELEPHONY_CALL_LIST_ENABLED; the handler re-asserts it (H4).
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timedelta

from loguru import logger
from sqlalchemy import select

from utils.config import settings

DEFAULT_DAYS = 7
MAX_DAYS = 62  # the gateway keeps at most two months
DEFAULT_LIMIT = 20
MAX_LIMIT = 50
# Voicemail is marked only on this side, so that filter reads this many calls
# of the window and keeps the marked ones.
VOICEMAIL_SCAN_LIMIT = 200
MAX_RESPONSE_BYTES = 256 * 1024
_MAX_SECONDS = 24 * 3600
_CALL_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_STATUS = {"answered": "angenommen", "machine": "Anrufbeantworter oder Renfield", "missed": "verpasst"}

CALL_LIST_TOOL: dict = {
    "internal.list_calls": {
        "description": (
            "List the phone calls that came in on this household's lines: caller number, called line, "
            "time, duration and whether somebody picked up, plus whether a voicemail was left. Use this "
            "for 'wer hat angerufen?', 'gab es heute Anrufe?', 'hat jemand auf den Anrufbeantworter gesprochen?', "
            "'wann hat die 0171 ... angerufen?'. It returns numbers and times ONLY -- what a caller SAID "
            "(their name, their request, a voicemail's text) is not available to you: point the user to "
            "the calls page and their notifications for that. It cannot call anyone back."
        ),
        "parameters": {
            "date_from": "First day, ISO date YYYY-MM-DD in local time (optional; default: 7 days back)",
            "date_to": "Last day, ISO date YYYY-MM-DD in local time (optional; default: today)",
            "voicemail_only": "true to list only calls that left a voicemail (optional)",
            "limit": f"Most calls to return, newest first (optional, default {DEFAULT_LIMIT}, max {MAX_LIMIT})",
        },
    }
}


def enabled() -> bool:
    return bool(settings.telephony_call_list_enabled and settings.telephony_enabled
                and settings.telephony_gateway_url)


def _refuse(message: str) -> dict:
    return {"success": False, "message": message, "action_taken": False}


def _day(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except (TypeError, ValueError):
        return None


def window(params: dict, zone, today: date) -> tuple[int, int]:
    """[first day 00:00, last day 24:00) local time as epoch seconds."""
    try:
        return _window(_day(params.get("date_to")) or today, _day(params.get("date_from")), zone)
    except (OverflowError, ValueError):
        # A date at the edge of the calendar (year 1, year 9999) cannot be
        # moved by a day: the default window instead of an exception.
        return _window(today, None, zone)


def _window(last: date, first: date | None, zone) -> tuple[int, int]:
    first = first or last - timedelta(days=DEFAULT_DAYS - 1)
    if first > last:
        first, last = last, first
    first = max(first, last - timedelta(days=MAX_DAYS))
    start = datetime.combine(first, time.min, tzinfo=zone)
    end = datetime.combine(last + timedelta(days=1), time.min, tzinfo=zone)
    return int(start.timestamp()), int(end.timestamp()) - 1


def _limit(value: object) -> int:
    try:
        return min(max(int(value), 1), MAX_LIMIT)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_LIMIT


def _truthy(value: object) -> bool:
    return value is True or str(value).strip().lower() in ("true", "1", "yes", "ja")


def _seconds(value: object) -> int:
    return min(max(value, 0), _MAX_SECONDS) if type(value) is int else 0


def clean(raw: object, zone) -> list[dict]:
    """The gateway's answer -> validated entries. Anything that is not a plain
    number, a bounded integer or a known status is dropped, never passed on."""
    from services.telephony_client import _plain_number, format_number

    if not isinstance(raw, dict) or not isinstance(raw.get("calls"), list):
        raise ValueError("unexpected answer")
    calls = []
    for item in raw["calls"]:
        if not isinstance(item, dict) or type(item.get("started")) is not int:
            continue
        call_id = item.get("call_id")
        caller, line = _plain_number(item.get("caller")), _plain_number(item.get("line"))
        try:
            started = datetime.fromtimestamp(item["started"], tz=zone)
        except (OverflowError, OSError, ValueError):
            continue
        calls.append({
            "_call_id": call_id if isinstance(call_id, str) and _CALL_ID_RE.match(call_id) else None,
            "time": started.strftime("%Y-%m-%d %H:%M"),
            "caller": format_number(caller) if caller else "Rufnummer unterdrückt",
            "line": format_number(line) if line else None,
            "duration_seconds": _seconds(item.get("duration_s")),
            "talk_seconds": _seconds(item.get("talk_s")),
            "outcome": _STATUS.get(item.get("status") if isinstance(item.get("status"), str) else "", "unbekannt"),
        })
    return calls


async def _may_read(user_id: int | None, user_permissions: list | None) -> str | None:
    """None = may read, else the German refusal."""
    if not enabled():
        return "Die Anrufliste ist auf dieser Instanz nicht eingeschaltet."
    if not settings.auth_enabled or user_id is None or user_permissions is None:
        return "Die Anrufliste zeige ich nur angemeldeten, erkannten Nutzern."
    from models.database import User
    from services.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        user = await db.get(User, user_id)
    if user is None or not user.is_active or getattr(user, "is_device_account", False):
        return "Du hast keine Berechtigung für die Anrufliste."
    return None


async def _local_marks(call_ids: list[str]) -> tuple[set[str], set[str]]:
    """(calls that left a voicemail, calls Renfield answered itself) -- flags only."""
    from models.database import TelephonyCall, TelephonyVoicemail
    from services.database import AsyncSessionLocal

    if not call_ids:
        return set(), set()
    async with AsyncSessionLocal() as db:
        voicemail = set((await db.execute(
            select(TelephonyVoicemail.call_id).where(TelephonyVoicemail.call_id.in_(call_ids)))).scalars())
        taken = set((await db.execute(
            select(TelephonyCall.call_id).where(TelephonyCall.call_id.in_(call_ids)))).scalars())
    return voicemail, taken


async def list_calls(params: dict, user_id: int | None = None, user_permissions: list | None = None) -> dict:
    refusal = await _may_read(user_id, user_permissions)
    if refusal:
        if not enabled():
            return _refuse(refusal)
        from services.tool_gate import refused
        return refused(_refuse(refusal))

    from services.daypart_service import _resolve_tz
    from services.voicemail_transcript import fetch_gateway_file

    zone = _resolve_tz()
    start, end = window(params, zone, datetime.now(zone).date())
    only_voicemail = _truthy(params.get("voicemail_only"))
    limit = _limit(params.get("limit"))
    # Voicemail is known only here, so that filter needs the whole window.
    asked = VOICEMAIL_SCAN_LIMIT if only_voicemail else limit
    try:
        body = await fetch_gateway_file(
            "/v1/calls", "", MAX_RESPONSE_BYTES, what="call list", query=f"from={start}&to={end}&limit={asked}")
        calls = clean(json.loads(body), zone)
    except Exception as e:
        logger.warning(f"Call list not available ({type(e).__name__})")
        return _refuse("Die Anrufliste ist gerade nicht erreichbar. Ich weiß deshalb nicht, wer angerufen hat.")

    voicemail, taken = await _local_marks([c["_call_id"] for c in calls if c["_call_id"]])
    for call in calls:
        call_id = call.pop("_call_id")
        call["voicemail_left"] = call_id in voicemail
        if call_id in taken:
            call["outcome"] = "von Renfield angenommen"
    if only_voicemail:
        calls = [c for c in calls if c["voicemail_left"]]
    calls = calls[:limit]

    if not calls:
        return {"success": True, "message": "Keine Anrufe in diesem Zeitraum.", "data": {"calls": []},
                "empty_result": True}
    return {
        "success": True,
        "message": f"{len(calls)} Anruf(e)",
        "data": {
            "calls": calls,
            "note": "Nur Eckdaten. Was Anrufer gesagt haben, steht auf der Seite Anrufe und in den "
                    "Benachrichtigungen, nicht hier.",
        },
    }
