"""An auto-ingested document belongs to the person it is addressed to (#1850).

Ingest files a watch-folder / scanner / mailbox document under a PROVISIONAL
owner (the credential's owner). After Schicht A has stored the facts, the
``post_document_ingest`` hook below decides the real owner from the recipient
party facts (``empf*`` / ``recipient*`` / ``adressat*``, the same prefixes as
``document_contact_points.RECIPIENT_KIND_PREFIXES``):

* every recipient fact is matched against the instance's people by their first
  and last name, NORMALISED and EXACT (no fuzzy guessing): case, accents-as-typed,
  punctuation and salutations ("Herrn", "Frau", "Dr.") are folded, nothing else;
* exactly one person per matching recipient: the FIRST becomes the owner, the
  others get an explicit grant (``atom_explicit_grants``, ``origin='addressee'``);
* no match, or a recipient that names more than one person (ambiguous): the
  owner is the admin account (the lowest-id active user whose role holds
  ``admin``);
* in EVERY case every ``admin`` reaches the document and its facts through a
  role-following grant (``atom_permission_grants``, evaluated at query time by
  ``circle_sql``) -- a former admin loses it without anything being synced.

The owner moves through ``AtomService.rehome_document`` into the new owner's
inbox of the same name (the document filters read ``kb.owner_id``; one inbox
per person), keeping every per-fact ``tier_overridden`` sticky and the
document's tier unchanged.

Idempotent: a re-run computes the same result and writes nothing new. A
document somebody moved by hand after the rule ran (effective owner !=
``documents.addressee_owner_id``) keeps its owner; only the grants are kept in
line.

Identity is server-side only. 🛑 No name ever reaches a log line: ids and
counts only.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import ATOM_GRANT_ORIGIN_ADDRESSEE, ATOM_GRANT_READ, DOC_STATUS_COMPLETED
from models.permissions import Permission
from services.document_contact_points import RECIPIENT_KIND_PREFIXES
from services.obligation_bundles import AUTO_INGEST_PARAMS, AUTO_INGEST_SQL
from utils.log_safety import error_text_without_content

#: The permission whose holders always reach an auto-ingested document.
ADMIN_PERMISSION = Permission.ADMIN.value

# Outcome statuses (also the backfill's count keys).
MATCHED = "matched"
NO_MATCH = "no_match"
AMBIGUOUS = "ambiguous"
SKIPPED = "skipped"

# Salutations and academic titles that stand in front of a name in an address
# block. Folded away before the exact comparison; never part of a user's name.
_SALUTATIONS = frozenset({
    "herr", "herrn", "frau", "dr", "prof", "professor", "mr", "mrs", "ms", "miss",
    "signor", "signora", "sig", "monsieur", "madame", "mme",
})
_NON_NAME = re.compile(r"[^\w\s-]", re.UNICODE)


def normalize_name(value: str | None) -> str:
    """Fold a name for an EXACT comparison: NFKC, casefold, punctuation to
    blanks, salutations dropped, whitespace collapsed. Nothing is guessed:
    "Erika Musterfrau" never equals "Erika Musterfra"."""
    folded = unicodedata.normalize("NFKC", value or "").casefold()
    folded = _NON_NAME.sub(" ", folded).replace("_", " ")
    return " ".join(t for t in folded.split() if t not in _SALUTATIONS)


def person_keys(first_name: str | None, last_name: str | None) -> set[str]:
    """The forms a user's name is matched in: "first last" and "last first"
    (the latter covers "Last, First" once the comma is folded). A user needs
    BOTH names: a single token would match far too much ("Max")."""
    first, last = normalize_name(first_name), normalize_name(last_name)
    if not first or not last:
        return set()
    return {f"{first} {last}", f"{last} {first}"}


def recipient_candidates(value: str | None) -> set[str]:
    """The name forms one recipient fact can carry: the whole value, its first
    line and the part of the first line before the first comma ("Erika
    Musterfrau, Musterweg 1" -> "erika musterfrau")."""
    raw = (value or "").strip()
    if not raw:
        return set()
    first_line = raw.splitlines()[0]
    out = {normalize_name(raw), normalize_name(first_line), normalize_name(first_line.split(",")[0])}
    out.discard("")
    return out


async def load_person_index(db: AsyncSession) -> dict[str, set[int]]:
    """Normalised name form -> ids of the ACTIVE people (no device accounts)."""
    rows = (await db.execute(text(
        "SELECT id, first_name, last_name FROM users "
        "WHERE is_active AND NOT is_device_account"
    ))).all()
    index: dict[str, set[int]] = {}
    for row in rows:
        for key in person_keys(row.first_name, row.last_name):
            index.setdefault(key, set()).add(int(row.id))
    return index


@dataclass(frozen=True)
class AddresseeMatch:
    """The people a document's recipient facts name, in document order."""

    user_ids: tuple[int, ...] = ()
    ambiguous: bool = False
    recipients: int = 0

    @property
    def status(self) -> str:
        if self.ambiguous:
            return AMBIGUOUS
        return MATCHED if self.user_ids else NO_MATCH


async def match_addressees(
    db: AsyncSession, document_id: int, index: dict[str, set[int]] | None = None,
) -> AddresseeMatch:
    """Match the recipient facts of one document (in extraction order).

    A recipient whose name forms reach more than one person makes the whole
    document AMBIGUOUS: guessing which one it is would be exactly the fuzzy
    match the rule forbids."""
    if index is None:
        index = await load_person_index(db)
    facts = (await db.execute(text(
        "SELECT lower(kind) AS kind, value FROM document_facts "
        "WHERE document_id = :d ORDER BY id"
    ), {"d": int(document_id)})).all()
    recipients = [f.value for f in facts if (f.kind or "").startswith(RECIPIENT_KIND_PREFIXES)]
    ordered: list[int] = []
    for value in recipients:
        hits: set[int] = set()
        for candidate in recipient_candidates(value):
            hits |= index.get(candidate, set())
        if len(hits) > 1:
            return AddresseeMatch((), True, len(recipients))
        for uid in hits:
            if uid not in ordered:
                ordered.append(uid)
    return AddresseeMatch(tuple(ordered), False, len(recipients))


async def admin_account_id(db: AsyncSession) -> int | None:
    """The instance's admin account: the lowest-id active user whose role holds
    ``admin`` (the bootstrap admin on every real install)."""
    return (await db.execute(text(
        "SELECT u.id FROM users u JOIN roles r ON r.id = u.role_id "
        "WHERE u.is_active AND CAST(r.permissions AS jsonb) @> jsonb_build_array(CAST(:p AS text)) "
        "ORDER BY u.id LIMIT 1"
    ), {"p": ADMIN_PERMISSION})).scalar()


@dataclass
class AddresseeOutcome:
    """What the rule decided (and, unless a dry run, wrote) for one document."""

    document_id: int
    status: str
    owner_id: int | None = None
    reason: str | None = None
    moved: bool = False
    kept_manual: bool = False
    grantees: list[int] = field(default_factory=list)


_DOC_SQL = (
    "SELECT d.id, d.atom_id, d.status, d.knowledge_base_id, d.circle_tier, d.file_hash, "
    "       d.addressee_owner_id, kb.name AS kb_name, kb.description AS kb_description, "
    "       kb.owner_id AS kb_owner_id, a.owner_user_id AS atom_owner_id, "
    f"      {AUTO_INGEST_SQL} AS auto_ingest "
    "FROM documents d "
    "LEFT JOIN knowledge_bases kb ON kb.id = d.knowledge_base_id "
    "LEFT JOIN atoms a ON a.atom_id = d.atom_id "
    "WHERE d.id = :d"
)


def _effective_owner(row: Any) -> int | None:
    """The owner the document filters see: the KB owner, else (ownerless or
    no KB) the atom owner -- the ``circle_sql`` owner branch."""
    return row.kb_owner_id if row.kb_owner_id is not None else row.atom_owner_id


async def apply_addressee_rule(
    db: AsyncSession,
    document_id: int,
    *,
    dry_run: bool = False,
    index: dict[str, set[int]] | None = None,
    admin_id: int | None = None,
) -> AddresseeOutcome:
    """Decide (and unless ``dry_run`` apply) the owner of one auto-ingested document.

    Commits on a write; a dry run leaves the session untouched. ``index`` and
    ``admin_id`` may be passed in by a caller that handles many documents.
    """
    row = (await db.execute(text(_DOC_SQL), {"d": int(document_id), **AUTO_INGEST_PARAMS})).first()
    if row is None:
        return AddresseeOutcome(document_id, SKIPPED, reason="no_document")
    if not row.auto_ingest:
        return AddresseeOutcome(document_id, SKIPPED, reason="not_auto_ingested")
    if row.status != DOC_STATUS_COMPLETED:
        return AddresseeOutcome(document_id, SKIPPED, reason="not_completed")
    if row.atom_id is None:
        return AddresseeOutcome(document_id, SKIPPED, reason="no_atom")

    match = await match_addressees(db, document_id, index)
    if admin_id is None:
        admin_id = await admin_account_id(db)
    desired = match.user_ids[0] if match.status == MATCHED else admin_id
    if desired is None:
        return AddresseeOutcome(document_id, SKIPPED, reason="no_admin")

    current = _effective_owner(row)
    kept_manual = row.addressee_owner_id is not None and current != row.addressee_owner_id
    owner = current if kept_manual else desired
    outcome = AddresseeOutcome(
        document_id, match.status, owner_id=owner, kept_manual=kept_manual,
        grantees=[u for u in match.user_ids if u != owner],
        moved=(not kept_manual and owner != current),
    )
    if dry_run:
        return outcome

    try:
        if outcome.moved:
            moved = await _move_to_owner(db, row, owner)
            if moved is not None:
                outcome.moved = False
                outcome.owner_id = current
                outcome.reason = moved
                outcome.grantees = [u for u in match.user_ids if u != current]
        await _sync_grants(db, row.atom_id, outcome)
        if not kept_manual and outcome.reason is None:
            await db.execute(
                text("UPDATE documents SET addressee_owner_id = :o WHERE id = :d"),
                {"o": owner, "d": int(document_id)},
            )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    from services.circle_resolver import CircleResolver

    CircleResolver.invalidate_for_atom(row.atom_id)
    return outcome


async def _move_to_owner(db: AsyncSession, row: Any, owner: int) -> str | None:
    """Hand the document to ``owner`` (no commit). Returns None on success, else
    the reason it stayed where it is.

    Into ``owner``'s inbox of the same name, through ``AtomService`` (owner +
    tier cascade, overrides kept). The inbox is created first (that helper
    commits); the document row is then locked and re-read, so a concurrent move
    is noticed instead of overwritten."""
    from services.atom_service import AtomService
    from services.ingest_common import get_or_create_owned_kb

    target_kb_id: int | None = None
    if row.knowledge_base_id is not None:
        target_kb = await get_or_create_owned_kb(
            db, row.kb_name, owner, description=row.kb_description or "",
        )
        target_kb_id = int(target_kb.id)
        if row.file_hash and (await db.execute(text(
            "SELECT 1 FROM documents WHERE knowledge_base_id = :kb AND file_hash = :h AND id <> :d"
        ), {"kb": target_kb_id, "h": row.file_hash, "d": int(row.id)})).first():
            # The addressee already holds this file: moving would break the
            # (file_hash, kb) uniqueness. Stays; the admins still reach it.
            return "target_duplicate"
    locked = (await db.execute(text(
        "SELECT knowledge_base_id FROM documents WHERE id = :d FOR UPDATE"
    ), {"d": int(row.id)})).first()
    if locked is None or locked.knowledge_base_id != row.knowledge_base_id:
        return "concurrent_change"
    if target_kb_id is not None:
        await db.execute(
            text("UPDATE documents SET knowledge_base_id = :kb WHERE id = :d"),
            {"kb": target_kb_id, "d": int(row.id)},
        )
    stale = await AtomService(db).rehome_document(
        int(row.id), atom_id=row.atom_id, owner_user_id=owner,
        tier=int(row.circle_tier or 0), reset_fact_overrides=False,
    )
    from services.circle_resolver import CircleResolver

    for atom_id in stale:
        CircleResolver.invalidate_for_atom(atom_id)
    return None


async def grant_admin_permission(db: AsyncSession, atom_id: str) -> None:
    """Every admin reaches this document atom (and its facts), role-following
    (no commit, idempotent). Written at ingest (provisional window) and by the
    rule."""
    await db.execute(text(
        "INSERT INTO atom_permission_grants (atom_id, permission, granted_at) "
        "VALUES (:a, :p, now() AT TIME ZONE 'utc') ON CONFLICT DO NOTHING"
    ), {"a": atom_id, "p": ADMIN_PERMISSION})


async def _sync_grants(db: AsyncSession, atom_id: str, outcome: AddresseeOutcome) -> None:
    """The admin grant, and the co-addressee grants in line with this run (no commit).

    A co-addressee grant no longer named is removed; a share-derived grant of
    the same person (``origin`` NULL) is never touched."""
    await grant_admin_permission(db, atom_id)
    await db.execute(text(
        "DELETE FROM atom_explicit_grants WHERE atom_id = :a AND origin = :o "
        "AND NOT (granted_to_user_id = ANY(:keep))"
    ), {"a": atom_id, "o": ATOM_GRANT_ORIGIN_ADDRESSEE, "keep": list(outcome.grantees)})
    for uid in outcome.grantees:
        await db.execute(text(
            "INSERT INTO atom_explicit_grants "
            "  (atom_id, granted_to_user_id, permission_level, granted_by, granted_at, origin) "
            "VALUES (:a, :u, :lvl, :by, now() AT TIME ZONE 'utc', :o) ON CONFLICT DO NOTHING"
        ), {
            "a": atom_id, "u": uid, "lvl": ATOM_GRANT_READ, "by": outcome.owner_id,
            "o": ATOM_GRANT_ORIGIN_ADDRESSEE,
        })


async def addressee_post_document_ingest_hook(
    chunks: list[str] | None = None,
    document_id: int | None = None,
    **kwargs: Any,
) -> None:
    """``post_document_ingest`` consumer, registered right after Schicht A.

    Best effort, like every hook of the chain: a failure is logged (ids only)
    and the document stays with its provisional owner; the backfill script
    applies the same rule later."""
    from utils.config import settings

    if not settings.ingest_addressee_ownership_enabled or document_id is None:
        return
    from services.database import AsyncSessionLocal

    try:
        async with AsyncSessionLocal() as db:
            outcome = await apply_addressee_rule(db, int(document_id))
    except Exception as e:
        logger.warning(
            f"addressee rule failed for doc {document_id}: "
            f"{type(e).__name__}: {error_text_without_content(e)}"
        )
        return
    if outcome.status != SKIPPED or outcome.reason not in ("not_auto_ingested",):
        logger.info(
            f"addressee rule doc {document_id}: {outcome.status}"
            f"{'/' + outcome.reason if outcome.reason else ''} owner={outcome.owner_id} "
            f"moved={outcome.moved} kept_manual={outcome.kept_manual} "
            f"grantees={len(outcome.grantees)}"
        )


@dataclass
class BackfillTotals:
    """Counts only -- never a name, a title or a file name."""

    documents: int = 0
    by_status: dict[str, int] = field(default_factory=dict)
    by_owner: dict[int, int] = field(default_factory=dict)
    skipped: dict[str, int] = field(default_factory=dict)
    moved: int = 0
    kept_manual: int = 0
    grants: int = 0
    failed: int = 0


async def backfill_addressee_ownership(
    db: AsyncSession, *, commit: bool, limit: int | None = None,
) -> BackfillTotals:
    """Apply (or with ``commit=False`` only count) the rule for every completed
    auto-ingested document, oldest first. One commit per document; a document
    that fails is rolled back, counted and skipped."""
    sql = (
        f"SELECT d.id FROM documents d WHERE d.status = :completed AND {AUTO_INGEST_SQL} "
        "ORDER BY d.id"
    )
    params: dict[str, Any] = {"completed": DOC_STATUS_COMPLETED, **AUTO_INGEST_PARAMS}
    if limit is not None:
        sql += " LIMIT :limit"
        params["limit"] = int(limit)
    ids = [int(r[0]) for r in (await db.execute(text(sql), params)).all()]
    index = await load_person_index(db)
    admin_id = await admin_account_id(db)
    totals = BackfillTotals()
    for doc_id in ids:
        try:
            outcome = await apply_addressee_rule(
                db, doc_id, dry_run=not commit, index=index, admin_id=admin_id,
            )
        except Exception as e:
            await db.rollback()
            totals.failed += 1
            logger.warning(
                f"addressee backfill: doc {doc_id} failed: "
                f"{type(e).__name__}: {error_text_without_content(e)}"
            )
            continue
        totals.documents += 1
        if outcome.status == SKIPPED:
            totals.skipped[outcome.reason or "?"] = totals.skipped.get(outcome.reason or "?", 0) + 1
            continue
        totals.by_status[outcome.status] = totals.by_status.get(outcome.status, 0) + 1
        if outcome.reason:
            totals.skipped[outcome.reason] = totals.skipped.get(outcome.reason, 0) + 1
        if outcome.owner_id is not None:
            totals.by_owner[outcome.owner_id] = totals.by_owner.get(outcome.owner_id, 0) + 1
        totals.moved += int(outcome.moved)
        totals.kept_manual += int(outcome.kept_manual)
        totals.grants += len(outcome.grantees)
    if not commit:
        await db.rollback()
    return totals
