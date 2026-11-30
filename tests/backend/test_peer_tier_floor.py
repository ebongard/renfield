"""A federation pairing never grants tier 0 ("self").

Tier 0 is owner-only; a pairing at 0 would open everything the owner keeps for
themselves to another instance. Every layer refuses it on its own: the route
schema, the pairing service (both handshake halves and the one row writer),
the peer filter (``PeerScope``) and the database CHECK.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from api.routes.federation_pairing import AcceptOfferRequest, CompleteHandshakeRequest
from models.database import MIN_PEER_GRANTED_TIER, PeerUser, Role, User
from services.circle_sql import PeerScope
from services.federation_identity import (
    init_federation_identity,
    reset_federation_identity_for_tests,
)
from services.pairing_service import (
    PairingError,
    PairingService,
    _clear_nonce_cache_for_tests,
)


@pytest.fixture
def identity(tmp_path):
    reset_federation_identity_for_tests()
    init_federation_identity(tmp_path / "federation_identity_key")
    _clear_nonce_cache_for_tests()
    yield
    reset_federation_identity_for_tests()
    _clear_nonce_cache_for_tests()


@pytest.mark.unit
def test_the_floor_is_trusted():
    assert MIN_PEER_GRANTED_TIER == 1


@pytest.mark.unit
@pytest.mark.parametrize("tier, ok", [(-1, False), (0, False), (1, True), (4, True), (5, False)])
def test_the_route_schemas_refuse_self(tier, ok):
    for build in (
        lambda: AcceptOfferRequest.model_validate(
            {"offer": _offer_dict(), "my_tier_for_you": tier}),
        lambda: CompleteHandshakeRequest.model_validate(
            {"response": _response_dict(), "their_tier_for_me": tier}),
    ):
        if ok:
            build()
        else:
            with pytest.raises(ValidationError):
                build()


def _offer_dict() -> dict:
    return {"version": 1, "nonce": "n" * 16, "initiator_pubkey": "aa" * 32,
            "initiator_user_id": 1, "display_name": "x", "offered_endpoints": [],
            "issued_at": 0, "expires_at": 0, "signature": "00" * 64}


def _response_dict() -> dict:
    # `my_tier_for_you` here is what the FAR side grants us -- its business,
    # not ours; only our own grant (`their_tier_for_me`) is floored.
    return {"version": 1, "nonce": "n" * 16, "responder_pubkey": "bb" * 32,
            "responder_user_id": 1, "responder_display_name": "x",
            "accepted_endpoints": [], "my_tier_for_you": 0, "accepted_at": 0,
            "signature": "00" * 64}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_accepting_an_offer_at_self_is_refused(identity, monkeypatch):
    from services import pairing_service as ps

    alice = MagicMock(id=1, username="alice")
    bob = MagicMock(id=2, username="bob")
    offer = PairingService(db=MagicMock()).create_offer(current_user=alice)
    svc = PairingService(db=MagicMock())
    monkeypatch.setattr(ps, "_get_or_create_circle", AsyncMock(return_value=MagicMock()))
    svc._upsert_peer_user = AsyncMock()
    with pytest.raises(PairingError, match="Tier must be between 1 and 4"):
        await svc.accept_offer(current_user=bob, offer=offer, my_tier_for_you=0)
    svc._upsert_peer_user.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_the_row_writer_refuses_self_itself():
    svc = PairingService(db=MagicMock())
    with pytest.raises(PairingError):
        await svc._upsert_peer_user(
            owner_user_id=1, remote_pubkey="cc" * 32, remote_display_name="x",
            remote_user_id=None, granted_tier=0, transport_config={},
        )


@pytest.mark.unit
@pytest.mark.parametrize("tier", [0, -1, 5])
def test_the_peer_filter_fails_closed_on_an_ungrantable_tier(tier):
    with pytest.raises(ValueError):
        PeerScope(owner_id=1, tier=tier)


@pytest.mark.unit
@pytest.mark.parametrize("tier", [1, 2, 3, 4])
def test_the_peer_filter_takes_every_grantable_tier(tier):
    assert PeerScope(owner_id=1, tier=tier).tier == tier


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_the_database_refuses_a_self_pairing(pg_db_session):
    role = Role(name="floor-role", description="t", permissions=[])
    pg_db_session.add(role)
    await pg_db_session.flush()
    owner = User(username="floor-owner", password_hash="x", is_active=True, role_id=role.id)
    pg_db_session.add(owner)
    await pg_db_session.flush()
    pg_db_session.add(PeerUser(
        circle_owner_id=owner.id, remote_pubkey="dd" * 32, remote_display_name="p",
        remote_user_id=None, granted_tier=0, transport_config={},
    ))
    with pytest.raises(IntegrityError, match="ck_peer_users_granted_tier"):
        await pg_db_session.flush()
