"""An auto-ingested document belongs to the person it is addressed to (#1850).

Ingest files a watch-folder / scanner / mailbox document under a PROVISIONAL
owner (the credential's owner). After Schicht A has stored the facts, the
``post_document_ingest`` hook below decides the real owner from the recipient
party facts (``empf*`` / ``recipient*`` / ``adressat*``, the same prefixes as
``document_contact_points.RECIPIENT_KIND_PREFIXES``):

* every recipient fact is matched against the instance's people by their first
  and last name OR one of the aliases an admin maintains for them
  (``users.addressee_aliases``), NORMALISED and EXACT (no fuzzy guessing): case,
  accents-as-typed, punctuation and salutations ("Herrn", "Frau", "Dr.") are
  folded, nothing else. "Familie Muster" reaches a person only as an alias --
  it is never inferred from a surname;
* exactly one person per matching recipient: the FIRST becomes the owner, the
  others get an explicit grant (``atom_explicit_grants``, ``origin='addressee'``);
* no match: an explicitly configured ingest owner (credential, mailbox,
  ``FOLDER_INGEST_TARGET_USER``) keeps the document; the provisional owner of
  an OWNERLESS credential hands it to the admin account (the lowest-id active
  person whose role holds ``admin``) -- owner decision 2026-12-20;
* a recipient that names more than one person (one line with two people, or a
  name/alias two people share) is AMBIGUOUS: it stays with that same fallback
  owner and a review row (``document_addressee_reviews``) asks an admin on
  ``/brain/review`` to pick the person; resolving it re-homes the document
  through this same rule, and the resolution is what a re-run follows;
* the addressee already holds this very file (``target_duplicate``): the
  document stays, the addressee gets a grant on it, and ``addressee_hold``
  keeps a re-run from retrying the move;
* in EVERY case every ``admin`` reaches the document and its facts through a
  role-following grant (``atom_permission_grants``, evaluated at query time by
  ``circle_sql``) -- a former admin loses it without anything being synced.

The owner moves through ``AtomService.rehome_document`` into the new owner's
inbox of the same name (the document filters read ``kb.owner_id``; one inbox
per person), keeping every per-fact ``tier_overridden`` sticky and the
document's tier unchanged.

Derived data follows the owner by DERIVING it under the right owner, never by
re-owning rows: in the ingest chain this hook runs BEFORE the knowledge-graph
and contact-point hooks (``document_ingest_hooks``), the KG hook defers a
document whose review is pending, and a move outside the chain (backfill,
review resolution) re-derives the graph and the contact points under the new
owner (:func:`rederive_document`). See ``docs/CIRCLES.md`` for why rows already
derived under a previous owner are not moved.

Idempotent: a re-run computes the same result and writes nothing new. A
document somebody moved by hand after the rule ran (effective owner !=
``documents.addressee_owner_id``) keeps its owner; only the grants are kept in
line. A document the rule never placed that no longer sits in an ingest inbox
(:class:`IngestInboxes`) was moved by hand before the rule existed: it is left
untouched altogether.

Identity is server-side only. 🛑 No name ever reaches a log line: ids and
counts only.
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import (
    ADDRESSEE_REVIEW_PENDING,
    ADDRESSEE_REVIEW_REASON_ALIAS,
    ADDRESSEE_REVIEW_REASON_RECIPIENT,
    ADDRESSEE_REVIEW_RESOLVED,
    ATOM_GRANT_ORIGIN_ADDRESSEE,
    ATOM_GRANT_READ,
    DOC_STATUS_COMPLETED,
)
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

#: ``documents.addressee_hold``: the addressee already holds this file.
HOLD_TARGET_DUPLICATE = "target_duplicate"

# Salutations and academic titles that stand in front of a name in an address
# block. Folded away before the exact comparison; never part of a user's name.
_SALUTATIONS = frozenset({
    "herr", "herrn", "frau", "dr", "prof", "professor", "mr", "mrs", "ms", "miss",
    "signor", "signora", "sig", "monsieur", "madame", "mme",
})
_NON_NAME = re.compile(r"[^\w\s-]", re.UNICODE)
# What joins two people on ONE recipient line ("Erika Musterfrau und Max
# Mustermann", "... & ...", "... / ..."). Each part is matched on its own, so a
# line that names two people is recognised as ambiguous.
_JOINERS = re.compile(r"\s*(?:[,;/&+]|\b(?:und|and|et|e)\b)\s*", re.IGNORECASE | re.UNICODE)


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


def alias_key(alias: str | None) -> str:
    """The matching form of an admin-maintained alias, or "" when it is too
    weak to match on: like a name it needs at least two tokens ("Familie
    Muster", "Erika Beispiel-Muster"), a single word would reach far too much."""
    key = normalize_name(alias)
    return key if len(key.split()) >= 2 else ""


def recipient_candidates(value: str | None) -> set[str]:
    """The name forms one recipient fact can carry: the whole value, its first
    line, and every part of the first line between joiners -- a comma, "und",
    "&", "/" ("Erika Musterfrau, Musterweg 1" -> "erika musterfrau" and
    "musterweg 1"; "Erika Musterfrau und Max Mustermann" -> both names)."""
    raw = (value or "").strip()
    if not raw:
        return set()
    first_line = raw.splitlines()[0]
    out = {normalize_name(raw), normalize_name(first_line)}
    out.update(normalize_name(part) for part in _JOINERS.split(first_line))
    out.discard("")
    return out


@dataclass
class PersonIndex:
    """Normalised name form -> ids of the ACTIVE people (no device accounts),
    by first + last name and by alias."""

    names: dict[str, set[int]] = field(default_factory=dict)
    aliases: dict[str, set[int]] = field(default_factory=dict)


async def load_person_index(db: AsyncSession) -> PersonIndex:
    """Index every active person (no device accounts) by name and alias."""
    rows = (await db.execute(text(
        "SELECT id, first_name, last_name, addressee_aliases FROM users "
        "WHERE is_active AND NOT is_device_account"
    ))).all()
    index = PersonIndex()
    for row in rows:
        for key in person_keys(row.first_name, row.last_name):
            index.names.setdefault(key, set()).add(int(row.id))
        for alias in row.addressee_aliases or []:
            key = alias_key(alias) if isinstance(alias, str) else ""
            if key:
                index.aliases.setdefault(key, set()).add(int(row.id))
    return index


@dataclass(frozen=True)
class AddresseeMatch:
    """The people a document's recipient facts name, in document order.

    Ambiguous: ``candidates`` holds the people the ambiguous recipient names
    and ``reason`` says why (``ADDRESSEE_REVIEW_REASON_*``)."""

    user_ids: tuple[int, ...] = ()
    ambiguous: bool = False
    recipients: int = 0
    reason: str | None = None
    candidates: tuple[int, ...] = ()

    @property
    def status(self) -> str:
        if self.ambiguous:
            return AMBIGUOUS
        return MATCHED if self.user_ids else NO_MATCH


async def match_addressees(
    db: AsyncSession, document_id: int, index: PersonIndex | None = None,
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
        via_alias = False
        for candidate in recipient_candidates(value):
            hits |= index.names.get(candidate, set())
            alias_hits = index.aliases.get(candidate, set())
            via_alias = via_alias or bool(alias_hits)
            hits |= alias_hits
        if len(hits) > 1:
            reason = ADDRESSEE_REVIEW_REASON_ALIAS if via_alias else ADDRESSEE_REVIEW_REASON_RECIPIENT
            return AddresseeMatch((), True, len(recipients), reason, tuple(sorted(hits)))
        for uid in hits:
            if uid not in ordered:
                ordered.append(uid)
    return AddresseeMatch(tuple(ordered), False, len(recipients))


async def admin_account_id(db: AsyncSession) -> int | None:
    """The instance's admin account: the lowest-id active PERSON (never a device
    account) whose role holds ``admin`` (the bootstrap admin on every real install)."""
    return (await db.execute(text(
        "SELECT u.id FROM users u JOIN roles r ON r.id = u.role_id "
        "WHERE u.is_active AND NOT u.is_device_account "
        "AND CAST(r.permissions AS jsonb) @> jsonb_build_array(CAST(:p AS text)) "
        "ORDER BY u.id LIMIT 1"
    ), {"p": ADMIN_PERMISSION})).scalar()


@dataclass
class IngestInboxes:
    """Where auto-ingest files documents, from the configuration (#1850).

    ``names``: the inbox KB names (``FOLDER_INGEST_KB_NAME``, every credential's
    ``kb_name``, every mailbox's ``kb``). ``explicit_owner_ids``: the owners
    configured explicitly (``FOLDER_INGEST_TARGET_USER``, credential and mailbox
    owners) -- the people who keep a document the rule finds no (unambiguous)
    addressee for."""

    names: set[str] = field(default_factory=set)
    explicit_owner_ids: set[int] = field(default_factory=set)

    def holds(self, row: Any, admin_id: int | None) -> bool:
        """Whether the document still sits where ingest filed it: no KB, or a KB
        named like an ingest inbox that is ownerless (the pre-#1850 inbox of an
        ownerless credential) or belongs to a configured owner or the admin
        account (the provisional owner of an ownerless credential)."""
        if row.knowledge_base_id is None:
            return True
        if row.kb_name not in self.names:
            return False
        owners = self.explicit_owner_ids | ({admin_id} if admin_id is not None else set())
        return row.kb_owner_id is None or row.kb_owner_id in owners


async def load_ingest_inboxes(db: AsyncSession) -> IngestInboxes:
    """Read the inbox names and the explicitly configured owners."""
    from utils.config import settings

    names = {settings.folder_ingest_kb_name}
    owners = {(settings.folder_ingest_target_user or "").strip()}
    for row in (await db.execute(text("SELECT owner, kb_name FROM ingest_credentials"))).all():
        owners.add((row.owner or "").strip())
        if (row.kb_name or "").strip():
            names.add(row.kb_name.strip())
    for entry in settings.email_ingest_mailboxes:
        if isinstance(entry, dict):
            owners.add(str(entry.get("owner", "") or "").strip())
            names.add(str(entry.get("kb") or "").strip() or "Eingang")
    owners.discard("")
    ids: set[int] = set()
    if owners:
        ids = {int(u) for u in (await db.execute(text(
            "SELECT id FROM users WHERE username = ANY(:o) OR CAST(id AS text) = ANY(:o)"
        ), {"o": sorted(owners)})).scalars()}
    return IngestInboxes(names={n for n in names if n}, explicit_owner_ids=ids)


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
    previous_owner_id: int | None = None
    review_opened: bool = False
    rederived: bool = False


_DOC_SQL = (
    "SELECT d.id, d.atom_id, d.status, d.knowledge_base_id, d.circle_tier, d.file_hash, "
    "       d.addressee_owner_id, d.addressee_hold, d.ingest_owner_id, kb.name AS kb_name, kb.description AS kb_description, "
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
    index: PersonIndex | None = None,
    admin_id: int | None = None,
    rederive: bool = False,
    inboxes: IngestInboxes | None = None,
) -> AddresseeOutcome:
    """Decide (and unless ``dry_run`` apply) the owner of one auto-ingested document.

    Commits on a write; a dry run leaves the session untouched. ``index`` and
    ``admin_id`` may be passed in by a caller that handles many documents.
    ``rederive``: a caller OUTSIDE the ingest chain (backfill, review
    resolution) re-derives the graph and contact points under the new owner
    after a move; inside the chain the KG and contact-point hooks run after
    this one anyway.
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
    resolved = await _resolved_review_user(db, document_id)
    if resolved is not None:
        # An admin decided who it is: that decision, not a new guess, owns it.
        match = AddresseeMatch((resolved,), False, match.recipients)
    if admin_id is None:
        admin_id = await admin_account_id(db)
    if inboxes is None:
        inboxes = await load_ingest_inboxes(db)
    current = _effective_owner(row)
    if row.addressee_owner_id is None and not inboxes.holds(row, admin_id):
        # The rule never placed it and it no longer sits in an ingest inbox:
        # somebody moved it by hand before the rule existed. Left untouched --
        # no move, no grant, no review.
        return AddresseeOutcome(
            document_id, match.status, owner_id=current, kept_manual=True, previous_owner_id=current,
        )
    # No (unambiguous) addressee: an explicitly configured ingest owner keeps
    # it; only the provisional owner of an ownerless credential hands it to the
    # admin account (owner decision 2026-12-20). "Who delivered it" is the
    # recorded ingest owner; a row from before that record reads its holder.
    deliverer = row.ingest_owner_id if row.ingest_owner_id is not None else current
    fallback = deliverer if deliverer in inboxes.explicit_owner_ids else admin_id
    desired = match.user_ids[0] if match.status == MATCHED else fallback
    if desired is None:
        return AddresseeOutcome(document_id, SKIPPED, reason="no_admin")

    kept_manual = row.addressee_owner_id is not None and current != row.addressee_owner_id
    held = not kept_manual and row.addressee_hold == HOLD_TARGET_DUPLICATE
    owner = current if (kept_manual or held) else desired
    outcome = AddresseeOutcome(
        document_id, match.status, owner_id=owner, kept_manual=kept_manual,
        grantees=[u for u in match.user_ids if u != owner],
        moved=(not kept_manual and not held and owner != current),
        reason=HOLD_TARGET_DUPLICATE if held else None,
        previous_owner_id=current,
    )

    def _stay(reason: str) -> None:
        outcome.moved = False
        outcome.owner_id = current
        outcome.reason = reason
        outcome.grantees = [u for u in match.user_ids if u != current]

    if dry_run:
        if outcome.moved and await _duplicate_in_target(db, row, owner):
            _stay(HOLD_TARGET_DUPLICATE)
        return outcome

    try:
        if outcome.moved:
            stayed = await _move_to_owner(db, row, owner)
            if stayed is not None:
                _stay(stayed)
        if match.ambiguous and not kept_manual:
            # A document somebody placed by hand needs no decision: resolving
            # would not move it.
            outcome.review_opened = await _open_review(db, document_id, match)
        await _sync_grants(db, row.atom_id, outcome)
        if not kept_manual and outcome.reason in (None, HOLD_TARGET_DUPLICATE):
            await db.execute(
                text("UPDATE documents SET addressee_owner_id = :o, addressee_hold = :h WHERE id = :d"),
                {"o": outcome.owner_id, "h": outcome.reason, "d": int(document_id)},
            )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    from services.circle_resolver import CircleResolver

    CircleResolver.invalidate_for_atom(row.atom_id)
    if rederive and outcome.moved:
        outcome.rederived = await rederive_document(int(document_id))
    return outcome


async def _resolved_review_user(db: AsyncSession, document_id: int) -> int | None:
    """The person an admin picked for this document's addressee, if any."""
    return (await db.execute(text(
        "SELECT resolved_user_id FROM document_addressee_reviews "
        "WHERE document_id = :d AND status = :s"
    ), {"d": int(document_id), "s": ADDRESSEE_REVIEW_RESOLVED})).scalar()


async def _open_review(db: AsyncSession, document_id: int, match: AddresseeMatch) -> bool:
    """One review row per document (no commit). True when it was created now;
    an existing one -- pending or resolved -- is left as it is."""
    created = (await db.execute(text(
        "INSERT INTO document_addressee_reviews "
        "  (document_id, reason, candidate_user_ids, status, created_at) "
        "VALUES (:d, :r, CAST(:c AS jsonb), :s, now() AT TIME ZONE 'utc') "
        "ON CONFLICT (document_id) DO NOTHING RETURNING id"
    ), {
        "d": int(document_id), "r": match.reason or ADDRESSEE_REVIEW_REASON_RECIPIENT,
        "c": json.dumps(list(match.candidates)), "s": ADDRESSEE_REVIEW_PENDING,
    })).first()
    if created is not None:
        logger.info(
            f"addressee review {created.id} opened for doc {document_id}: "
            f"{match.reason} candidates={len(match.candidates)}"
        )
    return created is not None


async def addressee_review_pending(db: AsyncSession, document_id: int) -> bool:
    """Whether an admin still has to name this document's addressee: the KG
    hook waits for that decision instead of deriving under the admin account."""
    return bool((await db.execute(text(
        "SELECT 1 FROM document_addressee_reviews WHERE document_id = :d AND status = :s"
    ), {"d": int(document_id), "s": ADDRESSEE_REVIEW_PENDING})).first())


class ReviewError(Exception):
    """A review cannot be resolved; ``code`` is the API's error detail."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


async def resolve_review(
    db: AsyncSession, review_id: int, *, user_id: int, resolved_by: int | None,
) -> AddresseeOutcome:
    """An admin names the addressee of an ambiguous document.

    The decision is stored on the review row first (so a re-run of the rule
    follows it), then the rule re-homes the document through the same path as
    at ingest, and its graph and contact points are derived under the owner it
    ends up with -- also when it does not move (the KG deferred it).
    Raises :class:`ReviewError` (``not_found`` / ``not_pending`` /
    ``unknown_user``)."""
    review = (await db.execute(text(
        "SELECT id, document_id, status FROM document_addressee_reviews WHERE id = :id FOR UPDATE"
    ), {"id": int(review_id)})).first()
    if review is None:
        await db.rollback()
        raise ReviewError("not_found")
    if review.status != ADDRESSEE_REVIEW_PENDING:
        await db.rollback()
        raise ReviewError("not_pending")
    if not (await db.execute(text(
        "SELECT 1 FROM users WHERE id = :u AND is_active AND NOT is_device_account"
    ), {"u": int(user_id)})).first():
        await db.rollback()
        raise ReviewError("unknown_user")
    await db.execute(text(
        "UPDATE document_addressee_reviews SET status = :s, resolved_user_id = :u, "
        "resolved_by = :by, resolved_at = now() AT TIME ZONE 'utc' WHERE id = :id"
    ), {"s": ADDRESSEE_REVIEW_RESOLVED, "u": int(user_id), "by": resolved_by, "id": int(review_id)})
    await db.commit()
    outcome = await apply_addressee_rule(db, int(review.document_id))
    # Always: the KG waited for this decision (it deferred the document while
    # the review was pending), whether or not the document moves now.
    outcome.rederived = await rederive_document(int(review.document_id))
    logger.info(
        f"addressee review {review_id} resolved: doc {review.document_id} owner={outcome.owner_id} "
        f"moved={outcome.moved}{'/' + outcome.reason if outcome.reason else ''}"
    )
    return outcome


async def list_pending_reviews(db: AsyncSession) -> list[dict[str, Any]]:
    """The pending reviews, oldest first, with what an admin needs to decide:
    the document's id and name, the reason, and the candidates."""
    rows = (await db.execute(text(
        "SELECT r.id, r.document_id, r.reason, r.candidate_user_ids, r.created_at, "
        "       COALESCE(d.generated_title, d.title, d.filename) AS document_name "
        "FROM document_addressee_reviews r JOIN documents d ON d.id = r.document_id "
        "WHERE r.status = :s ORDER BY r.created_at, r.id"
    ), {"s": ADDRESSEE_REVIEW_PENDING})).all()
    ids = sorted({int(u) for r in rows for u in (r.candidate_user_ids or [])})
    people: dict[int, Any] = {}
    if ids:
        for u in (await db.execute(text(
            "SELECT id, username, first_name, last_name FROM users WHERE id = ANY(:ids)"
        ), {"ids": ids})).all():
            people[int(u.id)] = u
    out = []
    for r in rows:
        candidates = []
        for uid in r.candidate_user_ids or []:
            person = people.get(int(uid))
            if person is None:
                continue
            full = " ".join(p for p in (person.first_name, person.last_name) if p)
            candidates.append({"id": int(uid), "username": person.username, "name": full or person.username})
        out.append({
            "id": int(r.id), "document_id": int(r.document_id), "document_name": r.document_name,
            "reason": r.reason, "created_at": r.created_at, "candidates": candidates,
        })
    return out


async def rederive_document(document_id: int) -> bool:
    """Derive this document's graph and contact points again, under its CURRENT
    owner (own sessions; after the move is committed). Best effort: a failure
    is logged (ids only) and the move stands.

    The KG hook reads the owner itself (#1752); the contact points sync
    document-scoped, so the rows a previous owner's run stored for THIS
    document are replaced. Rows derived into a previous owner's graph by the
    KG stay there (``docs/CIRCLES.md``)."""
    from services.database import AsyncSessionLocal
    from services.document_contact_points import contact_points_post_extraction, document_text
    from services.knowledge_graph_service import kg_post_document_ingest_hook
    from services.rag_service import detect_document_language, stored_kg_chunks
    from utils.config import settings

    try:
        async with AsyncSessionLocal() as db:
            chunks = await stored_kg_chunks(db, document_id)
            body = await document_text(db, document_id)
        if settings.knowledge_graph_enabled and chunks:
            await kg_post_document_ingest_hook(
                chunks, document_id=document_id,
                lang=detect_document_language(body, settings.default_language),
            )
        await contact_points_post_extraction(document_id, body)
    except Exception as e:
        logger.warning(
            f"addressee: re-deriving doc {document_id} failed: "
            f"{type(e).__name__}: {error_text_without_content(e)}"
        )
        return False
    return True


async def _duplicate_in_target(db: AsyncSession, row: Any, owner: int) -> bool:
    """Whether ``owner``'s inbox of the same name already holds this file.

    Read-only, so the dry run asks it too (no inbox yet: no duplicate)."""
    if row.knowledge_base_id is None or not row.file_hash:
        return False
    kb_id = (await db.execute(text(
        "SELECT id FROM knowledge_bases WHERE name = :n AND owner_id = :o"
    ), {"n": row.kb_name, "o": int(owner)})).scalar()
    if kb_id is None:
        return False
    return bool((await db.execute(text(
        "SELECT 1 FROM documents WHERE knowledge_base_id = :kb AND file_hash = :h AND id <> :d"
    ), {"kb": int(kb_id), "h": row.file_hash, "d": int(row.id)})).first())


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
        if await _duplicate_in_target(db, row, owner):
            # The addressee already holds this file: moving would break the
            # (file_hash, kb) uniqueness. Stays; she gets a grant on it.
            return HOLD_TARGET_DUPLICATE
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
    # Like RAGService.move_documents: a share-derived grant belonged to the KB
    # the document leaves; a co-addressee grant (origin set) stays with it.
    await db.execute(
        text("DELETE FROM atom_explicit_grants WHERE atom_id = :a AND origin IS NULL"),
        {"a": row.atom_id},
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


async def split_children_get_admin_grant(db: AsyncSession, parent_id: int) -> bool:
    """Whether the PDF-split children of ``parent_id`` get the admin grant at
    creation (``folder_ingest.ingest_document(grant_admins=...)``): when the
    parent carries it, or when the rule is on and the parent is auto-ingested
    (its children are, too: ``AUTO_INGEST_SQL`` follows ``split_from``). The
    children then wait for the rule under the same reach as their parent."""
    from utils.config import settings

    row = (await db.execute(text(
        "SELECT EXISTS (SELECT 1 FROM atom_permission_grants g "
        "               WHERE g.atom_id = d.atom_id AND g.permission = :p) AS granted, "
        f"      {AUTO_INGEST_SQL} AS auto_ingest "
        "FROM documents d WHERE d.id = :d"
    ), {"d": int(parent_id), "p": ADMIN_PERMISSION, **AUTO_INGEST_PARAMS})).first()
    if row is None:
        return False
    return bool(row.granted) or (settings.ingest_addressee_ownership_enabled and bool(row.auto_ingest))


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
    reviews_opened: int = 0
    rederived: int = 0
    #: Documents the addressee already holds as a file (ids only).
    target_duplicate_ids: list[int] = field(default_factory=list)


async def backfill_addressee_ownership(
    db: AsyncSession, *, commit: bool, limit: int | None = None,
) -> BackfillTotals:
    """Apply (or with ``commit=False`` only count) the rule for every completed
    auto-ingested document, oldest first. One commit per document; a document
    that fails is rolled back, counted and skipped. A moved document's graph and
    contact points are re-derived under its new owner (write mode only)."""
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
    inboxes = await load_ingest_inboxes(db)
    totals = BackfillTotals()
    for doc_id in ids:
        try:
            outcome = await apply_addressee_rule(
                db, doc_id, dry_run=not commit, index=index, admin_id=admin_id, rederive=commit,
                inboxes=inboxes,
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
        totals.reviews_opened += int(outcome.review_opened)
        totals.rederived += int(outcome.rederived)
        if outcome.reason == HOLD_TARGET_DUPLICATE:
            totals.target_duplicate_ids.append(doc_id)
    if not commit:
        await db.rollback()
    return totals
