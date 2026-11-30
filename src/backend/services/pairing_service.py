"""
PairingService — backend for the QR-code federation handshake.

Three-step protocol (design ref: second-brain-circles v2 § Pairing
Handshake State Machine):

  1. Initiator calls create_offer() on their own Renfield. Gets a signed
     PairingOffer (serializable to QR). Also gets a short-lived nonce
     cached server-side; only that exact nonce can be completed later.

  2. Responder's Renfield receives the scanned offer (via frontend) and
     calls accept_offer(). Verifies the initiator's signature, checks
     the offer hasn't expired, persists a PeerUser row on the responder
     side with `granted_tier = my_tier_for_you`, and returns a signed
     PairingResponse for the initiator to ingest.

  3. Initiator calls complete_handshake() with the scanned response.
     Verifies the responder's signature, validates the cached nonce,
     persists a PeerUser row on the initiator side with
     `granted_tier = their_tier_for_me`. The pairing is live.

🛑 Since 2026-10-27 (F-ID-3) the granted tier sits ON THE PAIRING, no longer
as a `CircleMembership`. Before that the REMOTE user id ended up in
`circle_memberships.member_user_id` -- a column whose foreign key points at the
LOCAL `users.id`. That broke the key on one instance and silently bound the
wrong person on the other.

Adversary model (design doc § Threat Model):
  - Offers expire in 10 minutes. The nonce cache is TTL'd + single-use.
  - Signatures use the Ed25519 identity per host (federation_identity.py).
  - At every step: signature verification is mandatory; expiry checked
    against the responder's clock; nonce validated before any state
    mutation. Failed verification returns a uniform error — no oracle
    (e.g. "your signature failed" vs "nonce stale" telegraphs info).

This module is the backend. F4 (frontend) adds the QR encode/scan UX.
F3 (query_brain) consumes PeerUser rows created here.
"""
from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import (
    MIN_PEER_GRANTED_TIER,
    TIER_PUBLIC,
    Circle,
    PeerUser,
    User,
)
from services.federation_cert_pin import probe_peer_cert_fingerprint
from services.federation_endpoint_guard import EndpointRefused, check_peer_endpoints
from services.federation_identity import canonical_bytes, get_federation_identity
from services.federation_instance_name import (
    ATTACHMENT_FIELDS,
    sign_name_attachment,
    verify_name_attachment,
)

#: The two fields of the instance-name attachment ride on the offer and the
#: response but are NOT part of what `signature` covers -- the verifier
#: recomputes the signed bytes from the parsed model, so a field an older
#: version does not know would otherwise break verification in BOTH directions
#: (old verifier drops it, new verifier adds a `None` the old signer never
#: signed). See services/federation_instance_name.py.
#: Everything `signature` does not cover.
_UNSIGNED_FIELDS = frozenset({"signature", *ATTACHMENT_FIELDS})
#: Wire bound for both attachment fields (see federation_query_schemas).
_ATTACHMENT_WIRE_MAX = 512

OFFER_TTL_SECONDS = 600  # 10 minutes — enough to scan + accept, short
                         # enough that a leaked QR code doesn't outlive its usefulness
NONCE_CACHE_MAX = 1024   # bounded LRU; production sees ≤1 pairing per minute


# =============================================================================
# Wire-format schemas (Pydantic) — what goes into QR codes and over HTTP
# =============================================================================


class PairingOffer(BaseModel):
    """
    Initiator-signed pairing invitation. Encoded into the QR-code scanned
    by the responder's phone/tablet. Round-tripped verbatim — the signature
    covers every non-signature field as JSON with sorted keys.
    """
    version: int = 1
    initiator_pubkey: str = Field(..., min_length=64, max_length=64)  # hex
    initiator_user_id: int
    display_name: str = Field(..., max_length=255)
    offered_endpoints: list[dict[str, Any]] = Field(default_factory=list)
    nonce: str = Field(..., min_length=16)
    issued_at: int  # unix seconds
    expires_at: int  # unix seconds
    signature: str = Field(..., min_length=128, max_length=128)  # hex
    # The initiator INSTANCE's name -- separately signed attachment, absent on
    # an offer from an older version or from an instance without a name.
    instance_name: str | None = Field(default=None, max_length=_ATTACHMENT_WIRE_MAX)
    instance_name_signature: str | None = Field(default=None, max_length=_ATTACHMENT_WIRE_MAX)


class PairingResponse(BaseModel):
    """
    Responder-signed completion of a handshake. Returned to the initiator
    (typically by the responder's frontend displaying a second QR, or via
    Tailscale round-trip in fully-automated flows).
    """
    version: int = 1
    nonce: str = Field(..., min_length=16)  # echoes initiator's nonce
    responder_pubkey: str = Field(..., min_length=64, max_length=64)
    responder_user_id: int
    responder_display_name: str = Field(..., max_length=255)
    accepted_endpoints: list[dict[str, Any]] = Field(default_factory=list)
    # Tier the RESPONDER grants the INITIATOR (responder's view of initiator).
    my_tier_for_you: int = Field(..., ge=0, le=4)
    accepted_at: int  # unix seconds
    signature: str = Field(..., min_length=128, max_length=128)
    # The responder INSTANCE's name -- see `PairingOffer.instance_name`.
    instance_name: str | None = Field(default=None, max_length=_ATTACHMENT_WIRE_MAX)
    instance_name_signature: str | None = Field(default=None, max_length=_ATTACHMENT_WIRE_MAX)


# =============================================================================
# Exceptions (all wrapped in a uniform HTTPException at the route layer)
# =============================================================================


class PairingError(Exception):
    """Any handshake failure — signature/expiry/nonce/FK/tier. Uniform
    at the API boundary so we don't leak which check failed."""

class AlreadyPairedElsewhere(PairingError):
    """ANOTHER local person is already paired with this far side.

    🛑 Deliberately its own class, so the route layer can surface it.
    The "no oracle" rule protects the cryptographic checks -- signature, nonce,
    expiry -- so nobody can read off WHICH of them caught. This case is
    something else: local state the signed-in person may change anyway. Hiding
    it behind the same "Pairing handshake failed" sends them to the wrong place;
    that very failure mode cost an hour of searching on 2026-10-27.
    """



# =============================================================================
# Nonce cache (single-process LRU)
# =============================================================================


@dataclass
class _CachedNonce:
    expires_at: int
    initiator_user_id: int


# Module-level cache. Single-process since Renfield ships one backend
# container; a multi-process deploy would need Redis (noted in F5 hardening).
_nonce_cache: dict[str, _CachedNonce] = {}


def _cache_nonce(nonce: str, expires_at: int, initiator_user_id: int) -> None:
    # Evict the oldest if over capacity — bounded so a leak can't DoS memory.
    if len(_nonce_cache) >= NONCE_CACHE_MAX:
        oldest = min(_nonce_cache.items(), key=lambda kv: kv[1].expires_at)
        _nonce_cache.pop(oldest[0], None)
    _nonce_cache[nonce] = _CachedNonce(expires_at=expires_at, initiator_user_id=initiator_user_id)


def _pop_cached_nonce(nonce: str, initiator_user_id: int) -> bool:
    """
    Single-use + bound to the issuing user. Returns True iff the nonce
    was present, not expired, and issued to this user.
    """
    cached = _nonce_cache.pop(nonce, None)
    if cached is None:
        return False
    if cached.initiator_user_id != initiator_user_id:
        return False
    return cached.expires_at >= int(time.time())


def _clear_nonce_cache_for_tests() -> None:
    """Test-only — resets the cache between tests."""
    _nonce_cache.clear()


# =============================================================================
# F5e — TOFU auto-pin helper
# =============================================================================


# Pair-time probe timeout is tighter than the runtime F5d default:
# LAN + Tailscale LAN peers handshake in <500ms; 2s is enough margin
# without making the user wait on a stalled probe. A failed probe
# still succeeds the pairing (no pin) — worst case is federation
# queries later fall back to default CA validation.
_TOFU_PROBE_TIMEOUT_SECONDS = 2.0


async def _refuse_unacceptable_endpoints(endpoints: list[Any] | None) -> None:
    """Refuse the far side's endpoint list unless every entry is acceptable.

    🛑 Runs BEFORE `_with_tofu_fingerprint` and before the row is written: the
    endpoints come from the far side, the TOFU probe below opens a TLS
    connection to the first of them, and every later query and ping goes
    there. Until 2026-11-14 whatever the far side signed was probed and
    stored. The rules live in `services/federation_endpoint_guard.py`.

    Raised as a plain `PairingError`: the route answers with the uniform
    "Pairing handshake failed", the reason is in the log.
    """
    try:
        await check_peer_endpoints(endpoints)
    except EndpointRefused as e:
        raise PairingError(f"Peer endpoint refused: {e}") from e


async def _with_tofu_fingerprint(endpoints: list[Any] | None) -> dict:
    """
    Build a `transport_config` dict from the peer's advertised endpoints,
    optionally enriched with a TLS cert SHA-256 captured at pair time.

    TOFU semantics: the first time we see this peer (which is pair time),
    we trust whatever cert their endpoint presents and record its SHA-256
    as a pin. All subsequent federation requests verify against this
    pin via F5d. If the peer rotates their cert, the next query fails
    with a clear "fingerprint mismatch" and the operator re-pairs to
    refresh the pin.

    Best-effort: probe failures (non-HTTPS, connection timeout, plain
    TCP servers) just skip the pin — transport_config omits
    `tls_fingerprint` and F5d falls back to default CA validation
    (which won't work for self-signed deploys, but the operator at
    least sees "couldn't probe" in the pairing logs).

    An empty endpoints list is logged separately — pairing succeeds
    but no federation query to this peer will succeed until an endpoint
    is added. The distinction matters so operators can tell "probe
    failed" apart from "the other side never advertised an endpoint".
    """
    config: dict = {"endpoints": endpoints or []}
    if not endpoints:
        logger.warning(
            "Pairing: peer advertised no endpoints — federation queries "
            "to them will fail until an endpoint is added to their "
            "PeerUser.transport_config"
        )
        return config

    first_url = _first_https_url(endpoints)
    if not first_url:
        return config

    fingerprint = await probe_peer_cert_fingerprint(
        first_url, timeout=_TOFU_PROBE_TIMEOUT_SECONDS,
    )
    if fingerprint:
        config["tls_fingerprint"] = fingerprint
        logger.info(
            f"Pairing TOFU: pinned peer cert {fingerprint[:16]}… for {first_url}"
        )
    else:
        logger.warning(
            f"Pairing TOFU: could not probe cert for {first_url} — "
            f"pinning skipped. Federation queries may fail until the "
            f"operator sets `tls_fingerprint` manually or re-pairs."
        )
    return config


def _first_https_url(endpoints: list[Any] | None) -> str | None:
    """Extract the first https:// URL from a list of endpoint entries.
    Entries tolerated: bare strings, `{"url": ...}`, `{"endpoint_url": ...}`.
    Anything else (None, non-str/dict, protocol-less hostnames, ws://)
    is skipped. Scheme match is case-insensitive."""
    for ep in endpoints or []:
        if isinstance(ep, str):
            url = ep
        elif isinstance(ep, dict):
            url = ep.get("url") or ep.get("endpoint_url")
        else:
            continue
        if url and str(url).lower().startswith("https://"):
            return str(url)
    return None


# =============================================================================
# Service
# =============================================================================


def _refuse_ungrantable_tier(tier: int) -> None:
    """A pairing grants tier 1..4. Tier 0 ("self") is owner-only and never
    goes to another instance (``MIN_PEER_GRANTED_TIER``)."""
    if not (MIN_PEER_GRANTED_TIER <= int(tier) <= TIER_PUBLIC):
        raise PairingError(
            f"Tier must be between {MIN_PEER_GRANTED_TIER} and {TIER_PUBLIC}"
        )


class PairingService:
    """
    One per AsyncSession (request scope). The federation identity is
    process-wide (loaded once in federation_identity).
    """

    def __init__(self, db: AsyncSession):
        self.db = db
        self.identity = get_federation_identity()

    # -------------------------------------------------------------------------
    # Step 1 — initiator creates offer
    # -------------------------------------------------------------------------

    def create_offer(
        self,
        current_user: User,
        display_name: str | None = None,
        offered_endpoints: list[dict[str, Any]] | None = None,
    ) -> PairingOffer:
        """
        Mint a signed offer + cache the nonce so only the matching
        response completes the handshake. No DB write — the offer is
        stateless until the responder accepts.
        """
        now = int(time.time())
        nonce = secrets.token_hex(16)  # 32-char hex, 128 bits of entropy
        expires_at = now + OFFER_TTL_SECONDS

        unsigned = {
            "version": 1,
            "initiator_pubkey": self.identity.public_key_hex(),
            "initiator_user_id": current_user.id,
            "display_name": display_name or current_user.username or f"user#{current_user.id}",
            "offered_endpoints": offered_endpoints or [],
            "nonce": nonce,
            "issued_at": now,
            "expires_at": expires_at,
        }
        signature = self.identity.sign(_canonical_bytes(unsigned)).hex()

        _cache_nonce(nonce, expires_at=expires_at, initiator_user_id=current_user.id)

        return PairingOffer(
            **unsigned, signature=signature,
            **sign_name_attachment(self.identity, signature),
        )

    # -------------------------------------------------------------------------
    # Step 2 — responder accepts
    # -------------------------------------------------------------------------

    async def accept_offer(
        self,
        current_user: User,
        offer: PairingOffer,
        my_tier_for_you: int,
        accepted_endpoints: list[dict[str, Any]] | None = None,
    ) -> PairingResponse:
        """
        Verify the offer + create the responder-side PeerUser row carrying
        `granted_tier = my_tier_for_you`. Returns a signed response for the
        initiator to ingest. NO `CircleMembership` any more — see the
        module docstring.
        """
        self._verify_offer(offer)

        _refuse_ungrantable_tier(my_tier_for_you)

        await _refuse_unacceptable_endpoints(offer.offered_endpoints)

        # Persist the initiator as our peer + as a member of our circle at the chosen tier.
        # F5e — TOFU-capture the initiator's TLS fingerprint at pair time
        # so subsequent queries to them are pinned automatically. Best-
        # effort: non-HTTPS endpoints, unreachable hosts, and certs that
        # can't be retrieved all return None and we skip pinning
        # (logged by the probe helper).
        transport_config = await _with_tofu_fingerprint(offer.offered_endpoints)
        await self._upsert_peer_user(
            owner_user_id=current_user.id,
            remote_pubkey=offer.initiator_pubkey,
            remote_display_name=offer.display_name,
            # Verified AFTER `_verify_offer` above; `None` from an older
            # initiator or on an attachment that does not verify.
            remote_instance_name=verify_name_attachment(
                name=offer.instance_name,
                signature_hex=offer.instance_name_signature,
                signer_pubkey_hex=offer.initiator_pubkey,
                envelope_signature_hex=offer.signature,
            ),
            remote_user_id=offer.initiator_user_id,
            # 🛑 The tier sits ON THE PAIRING, since F-ID-3. Until
            # 2026-10-27 an `_upsert_circle_membership(member_user_id=
            # offer.initiator_user_id, ...)` stood here -- the REMOTE id in a
            # column with a foreign key onto the LOCAL `users.id`. On x-idra
            # that broke the key (500); in the household the number existed, so
            # an access row for the WRONG person came into being silently.
            granted_tier=my_tier_for_you,
            transport_config=transport_config,
        )
        # The `circles` row stays: it is read elsewhere, and a security change
        # does not tidy up on the side.
        await _get_or_create_circle(self.db, current_user.id)

        now = int(time.time())
        unsigned = {
            "version": 1,
            "nonce": offer.nonce,
            "responder_pubkey": self.identity.public_key_hex(),
            "responder_user_id": current_user.id,
            "responder_display_name": current_user.username or f"user#{current_user.id}",
            "accepted_endpoints": accepted_endpoints or [],
            "my_tier_for_you": my_tier_for_you,
            "accepted_at": now,
        }
        signature = self.identity.sign(_canonical_bytes(unsigned)).hex()
        return PairingResponse(
            **unsigned, signature=signature,
            **sign_name_attachment(self.identity, signature),
        )

    # -------------------------------------------------------------------------
    # Step 3 — initiator completes
    # -------------------------------------------------------------------------

    async def complete_handshake(
        self,
        current_user: User,
        response: PairingResponse,
        their_tier_for_me: int,
    ) -> PeerUser:
        """
        Verify the responder's signature + the cached nonce + create the
        initiator-side PeerUser row. `their_tier_for_me` is the tier the
        initiator's local user wants to grant the responder (completes
        the bidirectional trust — two independent tiers, one per direction).

        Check order matters: signature FIRST (non-mutating), then nonce
        pop (single-use mutation). A forged signature submitted with a
        guessed nonce would otherwise burn the legitimate user's nonce
        and DoS their in-flight pairing. Signature verify is cheap and
        catches 100% of forged responses before we touch state.
        """
        # Signature verification first — non-mutating, catches forgeries.
        self._verify_response(response)

        # Non-mutating as well, so it stands before the nonce is consumed.
        await _refuse_unacceptable_endpoints(response.accepted_endpoints)

        # Only now consume the nonce (single-use, user-bound).
        if not _pop_cached_nonce(response.nonce, current_user.id):
            raise PairingError("Handshake nonce expired, unknown, or issued to a different user")

        _refuse_ungrantable_tier(their_tier_for_me)

        # F5e — TOFU-capture the responder's TLS fingerprint.
        transport_config = await _with_tofu_fingerprint(response.accepted_endpoints)
        peer = await self._upsert_peer_user(
            owner_user_id=current_user.id,
            remote_pubkey=response.responder_pubkey,
            remote_display_name=response.responder_display_name,
            remote_instance_name=verify_name_attachment(
                name=response.instance_name,
                signature_hex=response.instance_name_signature,
                signer_pubkey_hex=response.responder_pubkey,
                envelope_signature_hex=response.signature,
            ),
            remote_user_id=response.responder_user_id,
            granted_tier=their_tier_for_me,   # see `accept_offer`
            transport_config=transport_config,
        )
        await _get_or_create_circle(self.db, current_user.id)
        return peer

    # -------------------------------------------------------------------------
    # Internals
    # -------------------------------------------------------------------------

    def _verify_offer(self, offer: PairingOffer) -> None:
        if offer.version != 1:
            raise PairingError("Unsupported pairing offer version")
        now = int(time.time())
        if offer.issued_at > now + 60:
            raise PairingError("Offer issued in the future — clock skew")
        if offer.expires_at < now:
            raise PairingError("Offer expired")

        unsigned = offer.model_dump(exclude=set(_UNSIGNED_FIELDS))
        try:
            pubkey = bytes.fromhex(offer.initiator_pubkey)
            signature = bytes.fromhex(offer.signature)
        except ValueError as e:
            raise PairingError("Malformed pubkey or signature hex") from e
        if not self.identity.verify(pubkey, signature, _canonical_bytes(unsigned)):
            raise PairingError("Offer signature failed verification")

    def _verify_response(self, response: PairingResponse) -> None:
        if response.version != 1:
            raise PairingError("Unsupported pairing response version")
        unsigned = response.model_dump(exclude=set(_UNSIGNED_FIELDS))
        try:
            pubkey = bytes.fromhex(response.responder_pubkey)
            signature = bytes.fromhex(response.signature)
        except ValueError as e:
            raise PairingError("Malformed pubkey or signature hex") from e
        if not self.identity.verify(pubkey, signature, _canonical_bytes(unsigned)):
            raise PairingError("Response signature failed verification")

    async def _upsert_peer_user(
        self,
        *,
        owner_user_id: int,
        remote_pubkey: str,
        remote_display_name: str,
        remote_user_id: int | None,
        granted_tier: int,
        transport_config: dict[str, Any],
        remote_instance_name: str | None = None,
    ) -> PeerUser:
        # The one writer of `granted_tier` re-checks: no path reaches the row
        # with "self" (tier 0), whatever the caller validated.
        _refuse_ungrantable_tier(granted_tier)
        # 🛑 A second ACTIVE pairing with the same far side under a
        # DIFFERENT local account must not come into being. The uniqueness index
        # `(circle_owner_id, remote_pubkey)` permits it, but the responder finds
        # its pairing by the key alone -- two active rows make every federated
        # request ambiguous, and it then refuses them ALL (`_lookup_peer`).
        # Better to fail here with a readable reason than silently there.
        other_owner_rows = (await self.db.execute(
            select(PeerUser).where(
                PeerUser.remote_pubkey == remote_pubkey,
                PeerUser.circle_owner_id != owner_user_id,
                PeerUser.revoked_at.is_(None),
            )
        )).scalars().all()
        if other_owner_rows:
            raise AlreadyPairedElsewhere(
                "Diese Instanz ist bereits mit einem anderen lokalen Konto "
                "gepaart. Erst dort widerrufen, dann neu paaren."
            )

        existing = (await self.db.execute(
            select(PeerUser).where(
                PeerUser.circle_owner_id == owner_user_id,
                PeerUser.remote_pubkey == remote_pubkey,
            )
        )).scalar_one_or_none()

        now = datetime.now(UTC).replace(tzinfo=None)
        if existing is not None:
            if existing.revoked_at is not None:
                # 🛑 A revoked row comes back to life under the SAME id, and
                # with it every person link still pointing at it. Pairing anew
                # is not linking anew: the links go, each on record
                # (`revoke_links_of_pairing`), in this transaction.
                from services.federation_audit import PAIRING_REVIVED
                from services.federation_identity_link import revoke_links_of_pairing
                await revoke_links_of_pairing(
                    self.db, peer=existing, actor_user_id=owner_user_id,
                    cause=PAIRING_REVIVED,
                )
            existing.remote_display_name = remote_display_name
            # Only a verified name replaces a stored one. Pairing again with a
            # far side that sends none (an older version) keeps what the same
            # key vouched for earlier -- same pubkey, same instance.
            if remote_instance_name:
                existing.remote_instance_name = remote_instance_name
            existing.remote_user_id = remote_user_id
            # Pairing again sets the tier ANEW -- otherwise a second pairing
            # would silently keep the old grant, and the interface would show a
            # number that does not hold.
            existing.granted_tier = granted_tier
            existing.transport_config = transport_config
            existing.last_seen_at = now
            existing.revoked_at = None
            await self.db.commit()
            await self.db.refresh(existing)
            return existing

        peer = PeerUser(
            circle_owner_id=owner_user_id,
            remote_pubkey=remote_pubkey,
            remote_display_name=remote_display_name,
            remote_instance_name=remote_instance_name,
            remote_user_id=remote_user_id,
            granted_tier=granted_tier,
            transport_config=transport_config,
            paired_at=now,
            last_seen_at=now,
        )
        self.db.add(peer)
        try:
            await self.db.commit()
        except IntegrityError:
            # Race: two accept calls hit simultaneously. Roll back, re-SELECT,
            # return the now-existing row.
            await self.db.rollback()
            existing = (await self.db.execute(
                select(PeerUser).where(
                    PeerUser.circle_owner_id == owner_user_id,
                    PeerUser.remote_pubkey == remote_pubkey,
                )
            )).scalar_one_or_none()
            if existing is None:
                raise
            return existing
        await self.db.refresh(peer)
        return peer

    # 🛑 `_upsert_circle_membership` was REMOVED on 2026-10-27 (F-ID-3).
    # It wrote the REMOTE user id into `circle_memberships.member_user_id`, a
    # column with a foreign key onto the LOCAL `users.id`. The tier now sits on
    # the pairing as `peer_users.granted_tier`. Whoever wants to write a
    # membership here again rebuilds the defect -- a structural test in
    # `tests/backend/test_peer_tier_isolation.py` holds that down.

# =============================================================================
# Helpers
# =============================================================================


#: 🛑 The body moved to `federation_identity.canonical_bytes` on
#: 2026-10-27, because the person handshake (F-ID-2) signs THE SAME bytes. Two
#: copies would be the silent break: both sides sign away diligently, and
#: nothing verifies any more. The private name stays here because this module's
#: tests introduce it -- and because every call below keeps running unchanged.
_canonical_bytes = canonical_bytes


async def _get_or_create_circle(db: AsyncSession, owner_user_id: int) -> Circle:
    """
    Ensure a `circles` row exists for the pairing user. Since F-ID-3 the
    PAIRING no longer needs it (the tier sits on `peer_users`), but the row is
    read elsewhere and this is idempotent -- a security change does not tidy up
    on the side.
    Mirrors the helper in api/routes/circles.py:
    IntegrityError recovery for concurrent-first-hit races.
    """
    existing = (await db.execute(
        select(Circle).where(Circle.owner_user_id == owner_user_id)
    )).scalar_one_or_none()
    if existing is not None:
        return existing

    new_circle = Circle(
        owner_user_id=owner_user_id,
        dimension_config={
            "tier": {
                "shape": "ladder",
                "values": ["self", "trusted", "household", "extended", "public"],
            },
        },
        default_capture_policy={"tier": 0},
    )
    db.add(new_circle)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = (await db.execute(
            select(Circle).where(Circle.owner_user_id == owner_user_id)
        )).scalar_one_or_none()
        if existing is None:
            raise
        return existing
    await db.refresh(new_circle)
    return new_circle
