"""
Federation pairing API — the three HTTP endpoints that drive the
QR-code handshake.

Design ref: second-brain-circles v2 § Pairing Handshake State Machine.

Flow:
    POST /api/federation/pair/offer      → initiator: mint signed offer
    POST /api/federation/pair/accept     → responder: verify + persist + respond
    POST /api/federation/pair/complete   → initiator: verify response + persist peer

All three require an authenticated user. The routes are thin wrappers
around `PairingService` — business logic, signatures, and nonce
handling live there.

Error handling: every backend-raised `PairingError` maps to HTTP 400
with a uniform "handshake failed" detail. We deliberately do NOT
surface which check failed (signature / expiry / nonce / tier) —
that's an oracle the adversary-peer threat model calls out.
"""
from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import (
    MIN_PEER_GRANTED_TIER,
    TIER_PUBLIC,
    FederationUserLink,
    PeerUser,
    User,
)
from services.auth_service import get_user_or_default
from services.database import get_db
from services.federation_identity import get_federation_identity
from services.federation_instance_name import peer_instance_label, stored_instance_name
from services.pairing_service import (
    AlreadyPairedElsewhere,
    PairingError,
    PairingOffer,
    PairingResponse,
    PairingService,
)
from utils.config import settings
from utils.log_safety import error_text_without_content, logged_content

router = APIRouter()


async def _refuse_unresolvable(endpoints: list[dict]) -> None:
    """An override whose host does not resolve is refused.

    🛑 Why, found on 2026-10-29: `transport_config` held
    `https://renfield.loca` -- the name was missing its final `l`, AND it was
    the FAR SIDE's name instead of our own. Both came from this field. The
    pairing reported success, and the failure only showed on the first real
    use, days later, as "Name or service not known" deep inside the
    federation client.

    The sanitisation above already discards empty values, on the grounds that
    otherwise "a garbage endpoint" would persist. A typo is garbage too.

    🛑 ONLY the input from the UI is checked, not the configured default
    (`federation_advertised_url`). That one is the operator's business, goes
    through review, and may deliberately carry a name this instance does not
    resolve itself (split horizon). The input is what gets mistyped.

    NAME RESOLUTION only, no HTTP request: the latter would be stricter but
    would reject a setup in which the instance cannot reach itself under its
    public name. Resolution alone would have caught the case
    (measured: `renfield.local` -> 192.168.1.230, `renfield.loca` -> error).
    🛑 `getaddrinfo` BLOCKS, and both callers are `async`. A failing resolution
    runs into the resolver timeout (seconds) and stalls the entire event loop
    for that long -- hence a thread. `_with_tofu_fingerprint` is async for the
    same reason.
    """
    import asyncio
    import socket
    from urllib.parse import urlparse

    for entry in endpoints:
        raw = str(entry.get("url", "")).strip()
        host = urlparse(raw).hostname
        if not host:
            raise HTTPException(
                status_code=400,
                detail=f"Die angegebene URL hat keinen Hostnamen: {raw!r}")
        try:
            await asyncio.to_thread(socket.getaddrinfo, host, None)
        except OSError:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Der Name {host!r} ist von dieser Instanz aus nicht "
                    "auflösbar. Gemeint ist die Adresse, unter der die "
                    "GEGENSEITE DIESE Instanz erreicht — nicht die Adresse der "
                    "Gegenseite. Feld leer lassen, um den konfigurierten "
                    "Standard dieser Instanz zu verwenden."),
            ) from None


async def _resolve_advertised_endpoints(provided: list[dict]) -> list[dict]:
    """The endpoints THIS instance advertises during pairing. A per-pairing UI
    override wins; else fall back to the `federation_advertised_url` setting;
    else advertise nothing (legacy — the peer gets no usable endpoint).

    `provided` is scrubbed of entries with a blank/missing `url` before it counts
    as an override — the UI already guards this, but a raw API caller posting
    `[{"url": ""}]` / `[{}]` would otherwise persist a garbage endpoint that
    resolves to "" and silently breaks the peer's transport. An all-blank
    override re-falls-through to the setting."""
    cleaned = [e for e in provided if isinstance(e, dict) and str(e.get("url", "")).strip()]
    if cleaned:
        _refuse_unacceptable_form(cleaned, source="Die angegebene URL")
        await _refuse_unresolvable(cleaned)
        return cleaned
    if settings.federation_advertised_url:
        default = [{"url": settings.federation_advertised_url}]
        _refuse_unacceptable_form(default, source="FEDERATION_ADVERTISED_URL")
        return default
    return []


def _refuse_unacceptable_form(endpoints: list[dict], *, source: str) -> None:
    """An address the far side is going to refuse is not advertised at all.

    The far side checks what it is handed (`federation_endpoint_guard`) and
    answers a refusal with its uniform "Pairing handshake failed" -- which
    would send the person looking for a fault in the handshake. The same FORM
    rules are applied here, where the reason can still be said. Form only:
    whether the address is a sensible TARGET is the far side's question.
    """
    from services.federation_endpoint_guard import EndpointRefused, validate_endpoint_url

    for entry in endpoints:
        try:
            validate_endpoint_url(entry.get("url"))
        except EndpointRefused as e:
            logger.warning(f"Pairing: advertised endpoint refused ({source}): {error_text_without_content(e)}")
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{source} ist als Adresse dieser Instanz nicht zulässig. "
                    "Erwartet wird https://<Name>[:Port] ohne Zugangsdaten, "
                    "Abfrage oder Fragment; http nur mit "
                    "FEDERATION_ALLOW_HTTP_ENDPOINTS auf beiden Seiten."),
            ) from None


# =============================================================================
# Request / response schemas (routes only — wire-format lives in PairingService)
# =============================================================================


class CreateOfferRequest(BaseModel):
    display_name: str | None = None
    offered_endpoints: list[dict] = Field(default_factory=list)


class AcceptOfferRequest(BaseModel):
    offer: PairingOffer
    my_tier_for_you: int = Field(..., ge=MIN_PEER_GRANTED_TIER, le=TIER_PUBLIC)
    accepted_endpoints: list[dict] = Field(default_factory=list)


class CompleteHandshakeRequest(BaseModel):
    response: PairingResponse
    their_tier_for_me: int = Field(..., ge=MIN_PEER_GRANTED_TIER, le=TIER_PUBLIC)


class IdentityResponse(BaseModel):
    pubkey_hex: str


class PeerUserResponse(BaseModel):
    id: int
    remote_pubkey: str
    remote_display_name: str
    remote_user_id: int | None
    paired_at: str


class PeerReachability(BaseModel):
    """The last probe of a pairing, as `services.federation_reachability` folds it."""
    #: "reachable" | "unreachable" | "unknown"
    state: str
    #: Machine code the UI localises: a ping outcome (`unreachable`,
    #: `pin_mismatch`, `refused`, `unsupported`, `invalid_response`,
    #: `no_endpoint`), `not_checked`, or `null` when reachable.
    reason: str | None
    #: Naive-UTC ISO time of that probe; `null` = never probed or expired.
    checked_at: str | None


class PeerDetailResponse(BaseModel):
    """Richer shape for the /settings/circles/peers page — includes tier
    granted + last-seen timestamp so the UI can render relative-time
    labels and the tier-badge."""
    id: int
    remote_pubkey: str
    remote_display_name: str
    remote_user_id: int | None
    paired_at: str
    last_seen_at: str | None
    circle_tier: int  # the tier THIS user granted the remote peer (their view into us)

    # Additive, set ONLY while `federation_peers_visible_to_all` is on. The
    # list route serialises with `response_model_exclude_unset`, so a flag-off
    # response carries exactly the seven keys above and nothing else.
    #: The caller owns this pairing.
    owned_by_me: bool | None = None
    #: Display name of the local account that owns the pairing.
    paired_by: str | None = None
    #: The CALLER asks this peer as a linked person (never anyone else's link).
    linked: bool | None = None
    #: The caller may revoke: the owner, or an account holding `admin`.
    can_revoke: bool | None = None

    # Additive, set ONLY when there is something to say -- so a row without an
    # instance label keeps the exact key set it had before.
    #: The INSTANCE part of the peer's label: the name the far instance sent in
    #: a verified attachment, else the host of its stored endpoint. Absent when
    #: neither exists; the UI then shows `remote_display_name` alone, as before.
    #: Display text, never a key.
    instance_name: str | None = None
    #: Set together with `instance_name`: True = the name the far instance
    #: sent, False = only the host of its stored endpoint. The UI does not
    #: head a row with a host.
    instance_name_verified: bool | None = None

    # Additive, set ONLY while `federation_reachability_enabled` is on.
    #: Result of the last signed round trip: `{state, reason, checked_at}`.
    reachability: PeerReachability | None = None
    #: When THIS instance last sent the peer a real query (naive-UTC ISO).
    last_asked_at: str | None = None
    #: A real request in either direction within the last five minutes.
    recently_active: bool | None = None


class PeerListResponse(BaseModel):
    peers: list[PeerDetailResponse]


# =============================================================================
# Routes
# =============================================================================


@router.get("/identity", response_model=IdentityResponse)
async def get_identity(
    _current_user: User = Depends(get_user_or_default),
):
    """Return this Renfield's Ed25519 public key (for peer display + debugging)."""
    return IdentityResponse(pubkey_hex=get_federation_identity().public_key_hex())


@router.post(
    "/pair/offer",
    response_model=PairingOffer,
    # An instance without a name emits the offer without the two attachment
    # keys, i.e. exactly the JSON (and the QR code) it emitted before.
    response_model_exclude_none=True,
)
async def create_pair_offer(
    body: CreateOfferRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_user_or_default),
):
    """Initiator step 1 — create a signed offer. Stateless until accepted."""
    svc = PairingService(db)
    return svc.create_offer(
        current_user=current_user,
        display_name=body.display_name,
        offered_endpoints=await _resolve_advertised_endpoints(body.offered_endpoints),
    )


async def _resync_peer_registry(request: Request, db: AsyncSession, reason: str) -> None:
    """Rebuild the `peer_<id>` MCP servers so `query_brain` matches the DB.

    🛑 EVERY route that creates or revokes a pairing must call this. It was
    wired only into `revoke_peer` and app startup, so a pairing made while the
    backend was running stayed INVISIBLE to the agent loop until the next
    restart: the row was in `peer_users`, the tool was not in `_tool_index`,
    and a federated question failed as if the pairing had not happened.
    Measured 2026-10-28 — both pods started 13:35 UTC, both pairings went live
    14:22 UTC, neither tool was registered. The comment in `mcp_client.py`
    claiming a sync "on pair/unpair events" described an intention, not code.

    Non-fatal: the DB stays authoritative and the responder re-checks the peer
    per request, so a failed resync costs discoverability, never safety.
    """
    try:
        manager = getattr(request.app.state, "mcp_manager", None)
        if manager is not None:
            from services.peer_mcp_registry import sync_peers
            await sync_peers(manager, db)
    except Exception as e:
        logger.warning(f"Peer registry resync after {reason} failed (non-fatal): {error_text_without_content(e)}")


@router.post(
    "/pair/accept",
    response_model=PairingResponse,
    response_model_exclude_none=True,  # see `/pair/offer`
)
async def accept_pair_offer(
    body: AcceptOfferRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_user_or_default),
):
    """Responder step 2 — verify offer + create PeerUser + sign response."""
    svc = PairingService(db)
    try:
        response = await svc.accept_offer(
            current_user=current_user,
            offer=body.offer,
            my_tier_for_you=body.my_tier_for_you,
            accepted_endpoints=await _resolve_advertised_endpoints(body.accepted_endpoints),
        )
    except AlreadyPairedElsewhere as e:
        # 🛑 BEFORE the uniform catch: local state, not a cryptographic
        # finding. Kept opaque it sends the person to the wrong place.
        logger.warning(f"Pairing accept refused for user {current_user.id}: {error_text_without_content(e)}")
        raise HTTPException(status_code=409, detail=str(e)) from e
    except PairingError as e:
        logger.warning(f"Pairing accept failed for user {current_user.id}: {error_text_without_content(e)}")
        # Uniform error — no oracle on which check failed.
        raise HTTPException(status_code=400, detail="Pairing handshake failed")

    await _resync_peer_registry(request, db, "pair/accept")

    return response


@router.post("/pair/complete", response_model=PeerUserResponse)
async def complete_pair_handshake(
    body: CompleteHandshakeRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_user_or_default),
):
    """Initiator step 3 — verify response + create PeerUser. Pairing is live afterwards."""
    svc = PairingService(db)
    try:
        peer = await svc.complete_handshake(
            current_user=current_user,
            response=body.response,
            their_tier_for_me=body.their_tier_for_me,
        )
    except AlreadyPairedElsewhere as e:
        logger.warning(f"Pairing complete refused for user {current_user.id}: {error_text_without_content(e)}")
        raise HTTPException(status_code=409, detail=str(e)) from e
    except PairingError as e:
        logger.warning(f"Pairing complete failed for user {current_user.id}: {error_text_without_content(e)}")
        raise HTTPException(status_code=400, detail="Pairing handshake failed")

    await _resync_peer_registry(request, db, "pair/complete")

    return PeerUserResponse(
        id=peer.id,
        remote_pubkey=peer.remote_pubkey,
        remote_display_name=peer.remote_display_name,
        remote_user_id=peer.remote_user_id,
        paired_at=peer.paired_at.isoformat() if peer.paired_at else "",
    )


# =============================================================================
# Peer management (F4a)
# =============================================================================


def _tier_for_peer(peer: PeerUser) -> int:
    """The tier this owner granted the peer at pairing time.

    🛑 Since F-ID-3 it lives ON THE PAIRING. Until 2026-10-27 this looked up a
    `CircleMembership` whose `member_user_id` was the REMOTE user id -- with
    `scalar_one_or_none()`, which with two peers under one owner (both number
    their users from 1) would have raised `MultipleResultsFound` and, in the
    SQL branch, matched the WRONG peer's grant (BL-0135). This column removes
    both structurally: one pairing, one row, one tier.

    The column is `NOT NULL` with a default of 4 -- there is no failure case
    left that would need a fail-closed answer.
    """
    return peer.granted_tier


def _holds_admin(user: User) -> bool:
    """Whether the account holds `Permission.ADMIN`, checked explicitly.

    `admin` is not a wildcard in the permission hierarchy, so it is asked for
    by name. Fail closed: any lookup error (no role, role not loaded) is "no".
    """
    try:
        from models.permissions import Permission, has_permission

        return has_permission(user.get_permissions(), Permission.ADMIN)
    except Exception as e:
        logger.warning(f"Admin lookup failed for user {getattr(user, 'id', None)} (denied): {error_text_without_content(e)}")
        return False


def _account_label(user: User) -> str:
    """How an owning account is named to the other accounts of the instance."""
    full_name = " ".join(p for p in (user.first_name, user.last_name) if p).strip()
    return full_name or user.username or f"user#{user.id}"


def _peer_detail(peer: PeerUser) -> PeerDetailResponse:
    detail = PeerDetailResponse(
        id=peer.id,
        remote_pubkey=peer.remote_pubkey,
        remote_display_name=peer.remote_display_name,
        remote_user_id=peer.remote_user_id,
        paired_at=peer.paired_at.isoformat() if peer.paired_at else "",
        last_seen_at=peer.last_seen_at.isoformat() if peer.last_seen_at else None,
        circle_tier=_tier_for_peer(peer),
    )
    # Assigned (not passed) and only when present: the list serialises with
    # `response_model_exclude_unset`, so a pairing without a label emits no key.
    label = peer_instance_label(peer)
    if label:
        detail.instance_name = label
        detail.instance_name_verified = bool(stored_instance_name(peer))
    return detail


async def _with_reachability(
    db: AsyncSession, pairs: list[tuple[PeerUser, PeerDetailResponse]],
) -> None:
    """Add the reachability fields to each row -- only while the feature is on.

    Reads stored results only. Listing peers never sends a ping: a GET that
    made the backend talk to another instance would be a poll with extra steps.
    """
    if not settings.federation_reachability_enabled or not pairs:
        return
    from services.federation_reachability import (
        last_asked_at,
        read_reachability,
        recently_active,
    )

    peer_ids = [peer.id for peer, _ in pairs]
    readings = await read_reachability(peer_ids)
    asked = await last_asked_at(db, peer_ids)
    for peer, detail in pairs:
        asked_at = asked.get(peer.id)
        detail.reachability = PeerReachability(**readings[peer.id].as_payload())
        detail.last_asked_at = asked_at.isoformat() if asked_at else None
        detail.recently_active = recently_active(peer.last_seen_at, asked_at)


async def _list_all_active_peers(db: AsyncSession, current_user: User) -> PeerListResponse:
    """Every non-revoked pairing of the instance, as seen by `current_user`.

    Any local account can already USE any active pairing (`mcp_client.py`
    looks the peer up by id, without an owner check), so this shows an account
    what it can use and on whose grant it rests.

    What a non-owner gets, deliberately:
      - `remote_pubkey`: yes. It is the far instance's PUBLIC key, the page
        shows its fingerprint, and it is the filter key of the caller's own
        audit rows. Holding it authorises nothing -- requests are signed with
        the private half.
      - `remote_user_id`: no (`None`). It is the far-side account number of
        the person who paired, and nothing a non-owner does needs it.
      - `linked`: the CALLER's link only. Other accounts' links are not read
        here at all; `GET /links/mine` stays the only list of links.
    """
    rows = (await db.execute(
        select(PeerUser, User)
        .join(User, User.id == PeerUser.circle_owner_id)
        .where(PeerUser.revoked_at.is_(None))
        .order_by(
            # The caller's own pairings first, then newest first.
            (PeerUser.circle_owner_id != current_user.id),
            PeerUser.paired_at.desc(),
            PeerUser.id.desc(),
        )
    )).all()

    # `linked` mirrors what the asking side really sends: a `querier_ref`
    # goes out only while `federation_identity_links_enabled` is on
    # (`federation_query_asker.py`). A link row behind a dark flag is not
    # "you ask as yourself".
    linked_peer_ids: set[int] = set()
    if settings.federation_identity_links_enabled and rows:
        linked_peer_ids = set((await db.execute(
            select(FederationUserLink.peer_id).where(
                FederationUserLink.local_user_id == current_user.id,
            )
        )).scalars().all())

    is_admin = _holds_admin(current_user)
    pairs: list[tuple[PeerUser, PeerDetailResponse]] = []
    for peer, owner in rows:
        owned = peer.circle_owner_id == current_user.id
        detail = _peer_detail(peer)
        if not owned:
            detail.remote_user_id = None
        detail.owned_by_me = owned
        detail.paired_by = _account_label(owner)
        detail.linked = peer.id in linked_peer_ids
        detail.can_revoke = owned or is_admin
        pairs.append((peer, detail))
    await _with_reachability(db, pairs)
    return PeerListResponse(peers=[detail for _, detail in pairs])


@router.get(
    "/peers",
    response_model=PeerListResponse,
    # Keeps the flag-off response byte-identical: the four additive fields are
    # never set there, so they are not emitted (not even as `null`).
    response_model_exclude_unset=True,
)
async def list_peers(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_user_or_default),
):
    """List paired peers (non-revoked only).

    Default: the caller's own pairings. With `federation_peers_visible_to_all`
    every active pairing of the instance, see `_list_all_active_peers`.

    Response carries the tier the local owner granted each peer so the
    UI can render tier-badges. `last_seen_at` is the time of the peer's last
    authenticated REQUEST to us, not a connectivity state.
    """
    if settings.federation_peers_visible_to_all:
        return await _list_all_active_peers(db, current_user)

    rows = (await db.execute(
        select(PeerUser).where(
            PeerUser.circle_owner_id == current_user.id,
            PeerUser.revoked_at.is_(None),
        ).order_by(PeerUser.paired_at.desc())
    )).scalars().all()

    pairs = [(peer, _peer_detail(peer)) for peer in rows]
    await _with_reachability(db, pairs)
    return PeerListResponse(peers=[detail for _, detail in pairs])


@router.post("/peers/{peer_id}/check", response_model=PeerReachability)
async def check_peer_reachability(
    peer_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_user_or_default),
):
    """Probe one pairing now and return the result ("check now").

    Dark with the feature: 404, like a route that does not exist.

    Who may trigger it -- everyone who can SEE the pairing in `GET /peers`,
    plus an `admin` holder:
      - the owner, always;
      - an account holding `admin`, for any ACTIVE pairing;
      - with `federation_peers_visible_to_all`, every account, for any ACTIVE
        pairing -- such an account may already USE the pairing, and a query
        costs the far side a retrieval and an LLM call where a ping costs it a
        signature.
    Anyone else gets the same uniform 404 as for a missing id.

    A probe reveals nothing but a status and costs one request, and it cannot
    be turned into a flood: a pairing is probed at most once per
    `CLAIM_TTL_SECONDS` instance-wide, whoever asks, and the ping budget caps
    it per minute. Inside that window the STORED result comes back, with its
    own `checked_at`, so an old reading is never passed off as fresh.
    """
    if not settings.federation_reachability_enabled:
        raise HTTPException(status_code=404, detail="Not Found")

    visible = PeerUser.circle_owner_id == current_user.id
    if settings.federation_peers_visible_to_all or _holds_admin(current_user):
        visible = or_(visible, PeerUser.revoked_at.is_(None))
    peer = (await db.execute(
        select(PeerUser).where(
            PeerUser.id == peer_id,
            PeerUser.revoked_at.is_(None),
            visible,
        )
    )).scalar_one_or_none()
    if peer is None:
        raise HTTPException(status_code=404, detail="Peer not found")

    # 🛑 Give the connection back BEFORE the outbound round trip. The probe
    # waits on another instance for up to several seconds; a session held open
    # across it keeps a pooled connection (and its transaction) idle for that
    # long, once per person pressing "check now". The row is read, so it is
    # detached with its values and the probe needs nothing more from here.
    db.expunge(peer)
    await db.close()

    from services.federation_reachability import probe_peer

    reading = await probe_peer(peer, force=True)
    return PeerReachability(**reading.as_payload())


@router.delete("/peers/{peer_id}", status_code=204)
async def revoke_peer(
    peer_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_user_or_default),
):
    """Revoke a paired peer. Side effects:
      - PeerUser.revoked_at := now (the row stays for audit trail)
      - every person link of the pairing is deleted
      - one `federation_query_log` row records who revoked whose pairing
      - PeerUser.granted_tier := 4, the narrowest rung, so a later
        re-pairing cannot silently inherit the old grant
      - MCPManager peer registry re-synced so `mcp.peer_<id>.query_brain`
        vanishes from the agent loop's tool surface

    Owner-scoped: only the account that owns the pairing can revoke it,
    and a peer owned by someone else answers 404 like a missing one.

    With `federation_peers_visible_to_all` an account holding `admin` may
    additionally revoke a pairing it does not own -- but only an ACTIVE one,
    i.e. exactly what the list shows it. Everyone else keeps the uniform 404.
    """
    ownership = PeerUser.circle_owner_id == current_user.id
    if settings.federation_peers_visible_to_all and _holds_admin(current_user):
        ownership = or_(ownership, PeerUser.revoked_at.is_(None))
    peer = (await db.execute(
        select(PeerUser).where(
            PeerUser.id == peer_id,
            ownership,
        )
    )).scalar_one_or_none()
    if peer is None:
        # Uniform 404 whether the peer doesn't exist OR belongs to
        # another user — no existence oracle on peer ids.
        raise HTTPException(status_code=404, detail="Peer not found")

    was_active = peer.revoked_at is None
    peer.revoked_at = datetime.now(UTC).replace(tzinfo=None)

    # 🛑 The person links go with the pairing. The row is kept and pairing
    # again revives it under the same id; a link left behind would be live
    # again with it -- the far side still holds the `querier_ref` -- and lend a
    # person's FULL reach to a pairing nobody linked anew. Same reasoning as
    # the `granted_tier` reset below, one rung more serious.
    #
    # Each removed link gets a record of its own: most belong to accounts
    # other than the one revoking. And this runs for an ALREADY revoked pairing
    # too -- one revoked before 2026-11-14 still carries its links, and
    # revoking it again is how they are cleared.
    from services.federation_audit import (
        BASIS_ADMIN,
        BASIS_OWNER,
        PAIRING_REVOKED,
        record_revocation,
    )
    from services.federation_identity_link import revoke_links_of_pairing
    links_removed = await revoke_links_of_pairing(
        db, peer=peer, actor_user_id=current_user.id, cause=PAIRING_REVOKED,
    )

    # 🛑 The record is written in THIS transaction: a revocation without its
    # row, or a row without its revocation, cannot be committed. The PAIRING
    # row is recorded only for a real revocation -- revoking an already
    # revoked pairing again changes nothing about the pairing itself.
    if was_active:
        record_revocation(
            db,
            action=PAIRING_REVOKED,
            basis=BASIS_OWNER if peer.circle_owner_id == current_user.id else BASIS_ADMIN,
            actor_user_id=current_user.id,
            peer=peer,
            links_removed=links_removed,
        )

    # 🛑 Until 2026-10-27 there was a DELETE on `circle_memberships` here with
    # `member_user_id = peer.remote_user_id`. That was the bug itself -- the
    # row never belonged there -- and on top of that it deleted WITHOUT a
    # `dimension` filter, so it also took `tenant` and `project` rows of the
    # same pair. The peer's reach now depends on `revoked_at` and
    # `granted_tier`; both live on its own row.
    #
    # `granted_tier` is reset along with it, so a later un-revoke does not
    # silently inherit the old grant.
    peer.granted_tier = 4

    await db.commit()

    # The `CircleResolver` cache is no longer cleared: it holds
    # `(circle_owner_id, member_user_id)` pairs, and a peer no longer has such
    # a pair. In-flight requests are cleaned up by the call below.

    # Purge in-flight pending query_brain requests bound to this peer's
    # pubkey. Without this, a revoked peer could still poll /retrieve
    # with a request_id from before the revocation and get an answer —
    # handle_retrieve doesn't re-check revoked_at (the check is in
    # handle_initiate only). Purging here closes that window in O(pending).
    from services.federation_query_responder import purge_requests_for_pubkey
    discarded = await purge_requests_for_pubkey(peer.remote_pubkey)
    if discarded:
        logger.info(
            f"🔗 Purged {discarded} in-flight query_brain request(s) "
            f"for revoked peer {logged_content(peer.remote_display_name)}"
        )

    # Same helper as the two pairing routes — `mcp.peer_<id>.query_brain`
    # disappears from the agent loop here instead of appearing.
    await _resync_peer_registry(request, db, "revoke")

    logger.info(
        f"🔗 Peer {logged_content(peer.remote_display_name)} (id={peer.id}) revoked by "
        f"user {current_user.id}"
    )
    if peer.circle_owner_id != current_user.id:
        logger.warning(
            f"🔗 Peer id={peer.id} was revoked by admin {current_user.id}, "
            f"not by its owner {peer.circle_owner_id}"
        )
