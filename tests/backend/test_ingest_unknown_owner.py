"""An unknown configured ingest owner fails closed (#1832).

Before: ``resolve_user_id`` only warned and returned None, which every ingest
path reads as "ownerless" — and the atom owner of an ownerless document falls
back to the smallest ``users.id`` (the admin). A typo in a mailbox or credential
owner therefore filed private mail under the admin. Now the delivery is refused
with ``failed`` / ``unknown_owner`` and nothing is created: no KB, no Document,
no atom.

Covers folder ingest (credential owner and the global target user), the scanner
token (a folder-ingest credential like any other), email ingest, and the
neighbours that share the resolver (health probe, scanner button recipient,
credential admin route, fax). Real Postgres throughout.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from models.database import Atom, Document, KnowledgeBase
from services import ingest_credentials as ic
from services.ingest_common import UNKNOWN_OWNER, UnknownOwnerError, resolve_user_id

pytestmark = [pytest.mark.backend, pytest.mark.database]

# Invented names only — never a real configured owner or mailbox.
GHOST = "no-such-owner"


async def _count(db, model):
    return (await db.execute(select(func.count()).select_from(model))).scalar_one()


# --- the resolver ------------------------------------------------------------

async def test_resolver_refuses_an_unknown_name(db_session, make_user):
    await make_user(7)
    with pytest.raises(UnknownOwnerError) as err:
        await resolve_user_id(db_session, GHOST)
    assert err.value.target == GHOST


async def test_resolver_refuses_an_unknown_numeric_id(db_session, make_user):
    await make_user(7)
    with pytest.raises(UnknownOwnerError):
        await resolve_user_id(db_session, "999999")


async def test_resolver_keeps_known_and_deliberately_empty(db_session, make_user):
    await make_user(7)
    assert await resolve_user_id(db_session, "nutzer7") == 7
    assert await resolve_user_id(db_session, "7") == 7
    # Empty is the deliberate "ownerless" configuration, not a typo.
    assert await resolve_user_id(db_session, "") is None
    assert await resolve_user_id(db_session, "   ") is None


# --- folder push route (also the scanner's token path) -------------------------

@pytest.fixture
async def push_client(db_session, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from slowapi.errors import RateLimitExceeded

    from api.routes import folder_ingest as route
    from services.api_rate_limiter import limiter, rate_limit_exceeded_handler
    from services.database import get_db

    monkeypatch.setattr(ic.settings, "ingest_credentials_enabled", True, raising=False)
    monkeypatch.setattr(route.settings, "folder_ingest_enabled", True, raising=False)
    monkeypatch.setattr(route, "_worker_is_alive", AsyncMock(return_value=True))

    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)
    app.include_router(route.router, prefix="/api/folder-ingest")

    async def _db():
        yield db_session

    app.dependency_overrides[get_db] = _db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def _push(client, token):
    return await client.post(
        "/api/folder-ingest/document",
        headers={"Authorization": f"Bearer {token}"},
        files={"file": ("scan.pdf", b"%PDF-1.4 unknown owner", "application/pdf")},
        data={"metadata": json.dumps({"filename": "scan.pdf"})},
    )


async def _assert_nothing_ingested(db):
    assert await _count(db, KnowledgeBase) == 0, "a KB was created for an unknown owner"
    assert await _count(db, Document) == 0, "a document was filed for an unknown owner"
    assert await _count(db, Atom) == 0, "an atom fell back to the smallest users.id"


async def test_scanner_credential_with_unknown_owner_is_refused(
    db_session, make_user, push_client, monkeypatch,
):
    from api.routes import folder_ingest as route

    await make_user(1)  # the admin a fallback would have picked
    spy = AsyncMock()
    monkeypatch.setattr(route, "ingest_document", spy)
    # The credential admin route validates owners; a user renamed or deleted
    # later leaves exactly this row behind.
    token = await ic.mint_credential(
        db_session, client_id="scanner", label="Scanner", route=ic.ROUTE_FOLDER, owner=GHOST,
    )

    resp = await _push(push_client, token)

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "failed"
    assert resp.json()["detail"] == UNKNOWN_OWNER
    spy.assert_not_awaited()
    await _assert_nothing_ingested(db_session)


async def test_global_target_user_unknown_is_refused_end_to_end(
    db_session, make_user, push_client, monkeypatch,
):
    """Not mocked past the route: the real bridge would have created KB, atom and row."""
    from api.routes import folder_ingest as route

    await make_user(1)
    monkeypatch.setattr(route.settings, "folder_ingest_target_user", GHOST, raising=False)
    token = await ic.mint_credential(
        db_session, client_id="files", label="Files", route=ic.ROUTE_FOLDER,
    )

    resp = await _push(push_client, token)

    assert resp.json() == {
        "status": "failed", "document_id": None, "detail": UNKNOWN_OWNER,
        "contract_version": route.FOLDER_INGEST_CONTRACT_VERSION,
    }
    await _assert_nothing_ingested(db_session)


async def test_health_reports_an_unknown_owner_as_unresolved(
    db_session, make_user, push_client, monkeypatch,
):
    from api.routes import folder_ingest as route

    await make_user(1)
    monkeypatch.setattr(route.settings, "folder_ingest_target_user", GHOST, raising=False)
    token = await ic.mint_credential(
        db_session, client_id="files", label="Files", route=ic.ROUTE_FOLDER,
    )
    resp = await push_client.get(
        "/api/folder-ingest/health", headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["kb_resolved"] is False


# --- email ingest --------------------------------------------------------------

async def test_mailbox_with_unknown_owner_is_refused(db_session, make_user, monkeypatch):
    import services.email_ingest as svc

    await make_user(1)
    monkeypatch.setattr(svc.settings, "email_ingest_mailboxes_json", json.dumps([
        {"id": "box-a", "owner": GHOST, "tier": 1, "kb": "Eingang"},
    ]))
    spy = AsyncMock()
    monkeypatch.setattr(svc, "ingest_document", spy)

    result = await svc.ingest_email_document(
        b"%PDF-1.4 mail", db=db_session, mailbox_id="box-a",
        message_id="<m-1@example.invalid>", filename="rechnung.pdf",
    )

    assert result.status is svc.IngestStatus.FAILED
    assert result.detail == UNKNOWN_OWNER
    spy.assert_not_awaited()
    await _assert_nothing_ingested(db_session)


# --- neighbours of the resolver --------------------------------------------------

async def test_scanner_button_recipient_of_an_unknown_owner_is_refused(
    db_session, make_user, monkeypatch,
):
    """The scanner's job-event path resolves the same owner: refused (final), not a 500."""
    from services import scanner_jobs as sj

    await make_user(7)
    monkeypatch.setenv("SCANNER_UNATTENDED_RECIPIENT_SCANNER_X", "7:some-session")
    client = SimpleNamespace(client_id="scanner-x", owner=GHOST)
    assert await sj._unattended_requester(db_session, client, "ab" * 16) == "refused"


async def test_fax_owner_that_is_no_user_reads_as_no_owner(db_session, make_user, monkeypatch):
    from services import telephony_fax as tf

    await make_user(7)
    monkeypatch.setattr(tf.settings, "telephony_fax_owner", GHOST)
    assert await tf._owner_id(db_session) is None


async def test_credential_route_still_rejects_an_unknown_owner(db_session, make_user):
    from fastapi import HTTPException

    from api.routes.ingest_credentials import _validated_owner

    await make_user(7)
    assert await _validated_owner(db_session, "nutzer7") == "nutzer7"
    with pytest.raises(HTTPException) as err:
        await _validated_owner(db_session, GHOST)
    assert err.value.status_code == 400


def test_unknown_owner_error_is_a_lookup_error():
    # Callers that guarded with `except LookupError` keep working.
    assert issubclass(UnknownOwnerError, LookupError)
