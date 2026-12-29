"""Email-ingest bridge — backend seam for email-mailbox auto-ingest (Phase 1).

The dedicated ``renfield-mcp-email-ingest`` watcher pushes each allowlisted
attachment to ``POST /api/email-ingest/document`` (Bearer); the route hands the
bytes + email provenance (mailbox_id, message_id, sender, subject) here. This
module **reuses the folder-ingest bridge** (``ingest_document``) wholesale —
dedup (D2), KB filing, owner/tier, the 4-state contract, and the Paperless leg
(incl. correspondent resolve-or-create) — and adds only:

  - server-authoritative **per-mailbox sphere routing** (mailbox_id → owner/tier/kb),
  - the ``email_ingest_log`` provenance + idempotency ledger,
  - an email-specific Bearer token (independently revocable).

Sphere routing is server-side ON PURPOSE: the watcher sends a ``mailbox_id``,
never a tier/owner, so a leaked push token can't file company invoices at an
arbitrary tier. An unknown ``mailbox_id`` → ``failed``. Two mailboxes routing to
different KBs never cross-dedup (``ingest_document`` keys on ``(file_hash, kb)``)
and never cross-record (the ledger keys on ``mailbox_id``).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import (
    EMAIL_INGEST_SOURCE,
    SETTING_EMAIL_INGEST_TOKEN,
    EmailIngestLog,
    KnowledgeBase,
)
from services.folder_ingest import (
    IngestMeta,
    IngestResult,
    IngestStatus,
    ingest_document,
)
from services.ingest_common import (
    UnknownOwnerError,
    generate_ingest_token,
    get_ingest_token,
    get_or_create_owned_kb,
    resolve_ingest_owner,
    verify_ingest_token,
)
from utils.config import settings
from utils.log_safety import error_text_without_content

# Cross-repo push-contract version (mirrors FOLDER_INGEST_CONTRACT_VERSION).
# Sent in the request + response header; bump on ANY request/response shape or
# IngestStatus change.
EMAIL_INGEST_CONTRACT_VERSION = "2"  # 2: status "triaged", metadata "body"


@dataclass(frozen=True)
class MailboxTarget:
    """Resolved server-authoritative sphere routing for one mailbox_id."""

    mailbox_id: str
    owner: str  # username / numeric id / "" (ownerless)
    tier: int  # circle tier 0-4
    kb_name: str
    #: None = file every attachment; "trial" / "live" = services/email_triage.py
    triage: str | None = None
    #: Triage files only what is addressed to one of these; None = no such check.
    companies: tuple[str, ...] | None = None


def _triage_mode(entry: dict) -> str | None:
    """Only an exact "live" may import; anything else that is present is a trial."""
    if "triage" not in entry:
        return None
    return "live" if entry["triage"] == "live" else "trial"


def _companies(entry: dict) -> tuple[str, ...] | None:
    """A present but unusable list matches nothing: a typo holds everything."""
    if "companies" not in entry:
        return None
    names = entry["companies"]
    if not isinstance(names, list):
        return ()
    return tuple(n.strip() for n in names if isinstance(n, str) and n.strip())


def resolve_mailbox_target(mailbox_id: str) -> MailboxTarget | None:
    """Look up ``mailbox_id`` in the server-side routing table
    (``settings.email_ingest_mailboxes``). ``None`` when unknown — the route maps
    that to FAILED so a stray/forged mailbox_id never files anywhere."""
    mid = (mailbox_id or "").strip()
    if not mid:
        return None
    for entry in settings.email_ingest_mailboxes:
        # Defensive: a malformed routing entry (non-dict, non-numeric tier, …)
        # must NOT crash routing for OTHER mailboxes (or 500 the /health probe).
        # Skip the bad entry and keep scanning.
        try:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("id", "")).strip() != mid:
                continue
            tier = min(max(int(entry.get("tier", 0)), 0), 4)  # clamp to ladder
            return MailboxTarget(
                mailbox_id=mid,
                owner=str(entry.get("owner", "") or "").strip(),
                tier=tier,
                kb_name=str(entry.get("kb") or "").strip() or "Eingang",
                triage=_triage_mode(entry),
                companies=_companies(entry),
            )
        except (ValueError, TypeError, AttributeError) as exc:
            logger.warning(
                f"email-ingest: skipping malformed mailbox entry id={entry.get('id')!r}: "
                f"{error_text_without_content(exc)}"
            )
            continue
    return None


async def _resolve_kb(
    db: AsyncSession, kb_name: str, owner_user_id: int | None
) -> KnowledgeBase:
    """Get-or-create the mailbox owner's inbox ``kb_name`` (mirrors
    folder-ingest): looked up by (name, owner) and created for exactly that
    owner, so a mailbox never files into a KB somebody else owns. None → the
    shared ownerless KB of that name."""
    return await get_or_create_owned_kb(
        db, kb_name, owner_user_id,
        description="Auto-ingested documents from watched email mailboxes",
    )


async def _resolve_owner(db: AsyncSession, owner: str) -> int | None:
    """Resolve the mailbox's ``owner`` (username/id) to a user id; ``""`` → None.
    Thin wrapper over the shared resolver (folder-ingest uses the same); an
    owner that names no user raises :class:`UnknownOwnerError` (#1832); with
    auth on, an empty one raises its subclass ``NoOwnerError`` (#1850)."""
    return await resolve_ingest_owner(db, owner)


async def _record_ledger(
    db: AsyncSession,
    *,
    mailbox_id: str,
    message_id: str,
    attachment_sha256: str,
    sender: str | None,
    subject: str | None,
    result: IngestResult,
) -> None:
    """Idempotent provenance/audit row keyed (mailbox_id, message_id, sha).
    Best-effort — a ledger write failure never changes the 4-state result."""
    try:
        existing = (
            await db.execute(
                select(EmailIngestLog).where(
                    EmailIngestLog.mailbox_id == mailbox_id,
                    EmailIngestLog.message_id == message_id,
                    EmailIngestLog.attachment_sha256 == attachment_sha256,
                )
            )
        ).scalar_one_or_none()
        if existing:
            existing.document_id = result.document_id or existing.document_id
            # A re-push of a mail that already CREATED its document answers
            # duplicate; the row keeps "ingested" -- it is the record that the
            # document came by mail (read by obligation_bundles.AUTO_INGEST_SQL).
            if not (existing.status == IngestStatus.INGESTED.value
                    and result.status is IngestStatus.DUPLICATE):
                existing.status = result.status.value
        else:
            db.add(
                EmailIngestLog(
                    mailbox_id=mailbox_id,
                    message_id=message_id,
                    attachment_sha256=attachment_sha256,
                    document_id=result.document_id,
                    sender=sender,
                    subject=subject,
                    status=result.status.value,
                )
            )
        await db.commit()
    except Exception as exc:
        logger.warning(f"email-ingest: ledger write failed (non-fatal): {error_text_without_content(exc)}")
        await db.rollback()


async def ingest_email_document(
    file_bytes: bytes,
    *,
    db: AsyncSession,
    mailbox_id: str,
    message_id: str,
    filename: str,
    sender: str | None = None,
    subject: str | None = None,
    mime: str | None = None,
    sha256: str | None = None,
    file_to_paperless: bool = False,
) -> IngestResult:
    """Route one pushed email attachment through the reused folder-ingest bridge
    with server-authoritative per-mailbox sphere routing, then record provenance.
    Returns the same 4-state ``IngestResult`` the watcher keys its move on."""
    target = resolve_mailbox_target(mailbox_id)
    if target is None:
        logger.warning(f"email-ingest: unknown mailbox_id {mailbox_id!r}; rejecting")
        return IngestResult(IngestStatus.FAILED, detail="unknown_mailbox")

    try:
        owner_user_id = await _resolve_owner(db, target.owner)
    except UnknownOwnerError as refused:
        # Fail closed (#1832): a mistyped mailbox owner refuses the attachment —
        # nothing is created, and it is never filed ownerless (= the admin's).
        # With auth on, so does a mailbox without an owner (#1850, `no_owner`).
        return IngestResult(IngestStatus.FAILED, detail=refused.detail)
    kb = await _resolve_kb(db, target.kb_name, owner_user_id)

    # Coerce optional metadata to str|None — a watcher could send a non-string
    # (e.g. {"sha256": 123}) which would crash downstream `.lower()` / DB writes.
    sha = str(sha256).strip() if sha256 not in (None, "") else None
    meta = IngestMeta(
        filename=filename,
        root=target.mailbox_id,  # provenance: which mailbox
        relpath=f"{message_id}/{filename}",  # provenance: which message + attachment
        sha256=sha,
        mime=(str(mime) if mime else None),
    )
    result = await ingest_document(
        file_bytes,
        meta,
        db=db,
        kb_id=kb.id,
        owner_user_id=owner_user_id,
        default_tier=target.tier,
        file_to_paperless=file_to_paperless,
        grant_admins=settings.ingest_addressee_ownership_enabled,  # #1850
        # #1850: auto-ingested from the moment the row exists -- the ledger
        # below is written only after the enqueue, and the worker may already
        # run the addressee rule by then.
        source=EMAIL_INGEST_SOURCE,
        dedupe_across_inboxes=settings.ingest_addressee_ownership_enabled,
        ingest_owner_id=owner_user_id if settings.ingest_addressee_ownership_enabled else None,
    )

    # Record provenance + idempotency keyed by the CONTENT hash (matches
    # ingest_document's dedup key). Skip transient RETRY: a re-push that later
    # succeeds would otherwise leave an orphan row keyed by a stale hash.
    if result.status is not IngestStatus.RETRY:
        await _record_ledger(
            db,
            mailbox_id=target.mailbox_id,
            message_id=str(message_id or ""),
            attachment_sha256=hashlib.sha256(file_bytes).hexdigest(),
            sender=(str(sender) if sender else None),
            subject=(str(subject) if subject else None),
            result=result,
        )
    return result


# ---------------------------------------------------------------------------
# Bearer token (mirrors folder_ingest's helpers, SETTING_EMAIL_INGEST_TOKEN —
# separate so the two watchers are independently revocable).
# ---------------------------------------------------------------------------

async def get_email_ingest_token(db: AsyncSession) -> str | None:
    return await get_ingest_token(db, SETTING_EMAIL_INGEST_TOKEN)


async def generate_email_ingest_token(db: AsyncSession) -> str:
    """Mint/rotate the email-ingest token (shown once to the admin)."""
    return await generate_ingest_token(db, SETTING_EMAIL_INGEST_TOKEN)


async def verify_email_ingest_token(db: AsyncSession, token: str) -> bool:
    return await verify_ingest_token(db, SETTING_EMAIL_INGEST_TOKEN, token)


async def resolve_email_ingest_client(db: AsyncSession, token: str):
    """Resolve a Bearer token to the pushing client (or None). See
    :func:`services.folder_ingest.resolve_folder_ingest_client`."""
    from services.ingest_credentials import ROUTE_EMAIL, resolve_ingest_client

    return await resolve_ingest_client(
        db, ROUTE_EMAIL, token, legacy_verify=verify_email_ingest_token
    )
