"""Owner-approved description proposals for shared entities (#1753).

``resolve_entity`` refuses to put a description or extra types from a source
onto an entity whose reach is not covered by that source (#1747, #1752). This
service keeps the refused candidate as a proposal that ONLY THE OWNER OF THE
SOURCE sees, and applies it when that owner approves.

Design: ``docs/design/kg-description-proposals.md``. The invariants:

- The table is not an atom (no tier, no embedding), so no retrieval path can
  reach it. Nobody but ``proposal.user_id`` ever reads a row.
- A proposal is never applied on its own, whatever the tiers become.
- A closed row carries no text. A rejection is remembered as a keyed digest.
- No resolvable source row = no proposal (no text without a delete anchor).
"""
from __future__ import annotations

import hashlib
import hmac
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from loguru import logger
from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import (
    KG_DESCRIPTION_PROPOSAL_APPROVED,
    KG_DESCRIPTION_PROPOSAL_PENDING,
    KG_DESCRIPTION_PROPOSAL_REJECTED,
    KG_DESCRIPTION_PROPOSAL_SUPERSEDED,
    KG_DESCRIPTION_SOURCE_DOCUMENT,
    KG_DESCRIPTION_SOURCE_TURN,
    Conversation,
    Document,
    KgDescriptionProposal,
    KGEntity,
)
from utils.config import settings

# Retention, counted from the last change (pending) or the decision (closed).
# Code constants on purpose: they are part of the privacy design, not tuning.
PENDING_RETENTION_DAYS = 90
REJECTED_RETENTION_DAYS = 365      # textless; only the digests are kept that long
CLOSED_RETENTION_DAYS = 30         # approved / superseded

MAX_DESCRIPTION_CHARS = 1000
MAX_PROPOSED_TYPES = 12
MAX_TYPE_CHARS = 64

# Purpose label of the digest key. A bare hash of a rejected text would let
# anyone with read access to the table CONFIRM a guessed text; keyed with a
# SECRET_KEY-derived key it cannot be recomputed from the database alone.
_DIGEST_PURPOSE = b"renfield/kg-description-proposals/rejected-digest/v1"


class ProposalError(Exception):
    """A refused approval. ``code`` is stable and translated by the UI."""

    def __init__(self, code: str, status: int = 422):
        super().__init__(code)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class ProposalSource:
    """Where a candidate came from; passed to ``resolve_entity`` by the two
    extraction callers only (conversation turn, document)."""

    kind: str
    owner_id: int | None
    document_id: int | None = None
    conversation_id: int | None = None


@dataclass
class ProposalView:
    """One open proposal as its owner sees it."""

    proposal: KgDescriptionProposal
    entity: KGEntity
    source_readable: bool = False
    source_title: str | None = None
    source_date: datetime | None = None
    types: list[str] = field(default_factory=list)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _digest_key() -> bytes:
    raw = settings.secret_key
    secret = raw.get_secret_value() if hasattr(raw, "get_secret_value") else str(raw or "")
    return hmac.new(secret.encode(), _DIGEST_PURPOSE, hashlib.sha256).digest()


def _normalize(value: str) -> str:
    norm = " ".join(unicodedata.normalize("NFKC", value or "").casefold().split())
    return norm[:-1].rstrip() if norm.endswith(".") else norm


def rejection_digest(user_id: int, part: str, value: str) -> str:
    """HMAC-SHA256 of a normalized candidate, bound to its owner.

    ``part`` is ``"description"`` or ``"type"``. Not bound to the entity: a
    merge moves the row to the survivor and the rejection must keep holding.
    """
    message = f"{int(user_id)}\x1f{part}\x1f{_normalize(value)}".encode()
    return hmac.new(_digest_key(), message, hashlib.sha256).hexdigest()


def _entity_types(entity: KGEntity) -> list[str]:
    return [t for t in (entity.entity_types or [entity.entity_type]) if t]


def _clean_types(types: list[str] | None, entity: KGEntity) -> list[str]:
    carried = {t.casefold() for t in _entity_types(entity)}
    out: list[str] = []
    for raw in types or []:
        t = " ".join(str(raw).split())[:MAX_TYPE_CHARS]
        if t and t.casefold() not in carried and t not in out:
            out.append(t)
    return out[:MAX_PROPOSED_TYPES]


def _is_live_for(entity: KGEntity | None, owner_id: int) -> bool:
    """The entity still exists, is canonical, and is the owner's or nobody's."""
    return (
        entity is not None
        and bool(entity.is_active)
        and entity.canonical_id is None
        and (entity.user_id is None or entity.user_id == owner_id)
    )


def _close(p: KgDescriptionProposal, status: str, resolved_by: int | None = None) -> None:
    """Every closing transition drops the text."""
    now = _now()
    p.status = status
    p.proposed_description = None
    p.proposed_types = []
    p.resolved_at = now
    p.updated_at = now
    p.resolved_by_user_id = resolved_by


def _lapse(p: KgDescriptionProposal, entity: KGEntity | None) -> bool:
    """Bring an open proposal in line with its entity. True = still open.

    Never applies anything: an entity that meanwhile became private enough is
    still only changed by an explicit approval.
    """
    if not _is_live_for(entity, p.user_id):
        _close(p, KG_DESCRIPTION_PROPOSAL_SUPERSEDED)
        return False
    assert entity is not None
    types = _clean_types(list(p.proposed_types or []), entity)
    description = p.proposed_description
    if description and (entity.description or "").strip():
        description = None  # the entity got a description by other means
    if not description and not types:
        _close(p, KG_DESCRIPTION_PROPOSAL_SUPERSEDED)
        return False
    if description != p.proposed_description or types != list(p.proposed_types or []):
        p.proposed_description = description
        p.proposed_types = types
        p.updated_at = _now()
    return True


class KgDescriptionProposalService:
    def __init__(self, db: AsyncSession):
        self.db = db

    # ------------------------------------------------------------------ capture

    async def _source_anchor(self, source: ProposalSource) -> dict | None:
        """The FK columns of a source that still exists, else None (fail closed)."""
        if source.kind == KG_DESCRIPTION_SOURCE_DOCUMENT and source.document_id:
            found = (await self.db.execute(
                select(Document.id).where(Document.id == int(source.document_id))
            )).scalar_one_or_none()
            return {"document_id": found, "conversation_id": None} if found else None
        if source.kind == KG_DESCRIPTION_SOURCE_TURN and source.conversation_id:
            found = (await self.db.execute(
                select(Conversation.id).where(Conversation.id == int(source.conversation_id))
            )).scalar_one_or_none()
            return {"document_id": None, "conversation_id": found} if found else None
        return None

    async def capture(
        self,
        *,
        entity: KGEntity,
        source: ProposalSource | None,
        description: str | None,
        types: list[str] | None,
        source_tier: int,
    ) -> int | None:
        """Keep a candidate ``resolve_entity`` refused as a proposal for the source owner.

        Returns the proposal id, or None when nothing was kept. Runs inside the
        caller's transaction and never commits.
        """
        if not settings.kg_description_proposals_enabled or source is None:
            return None
        owner_id = source.owner_id
        if owner_id is None or not _is_live_for(entity, int(owner_id)):
            return None
        owner_id = int(owner_id)

        candidate = (description or "").strip()[:MAX_DESCRIPTION_CHARS].strip() or None
        if candidate and (entity.description or "").strip():
            candidate = None  # resolve_entity only ever fills an EMPTY description
        new_types = _clean_types(types, entity)
        if candidate and "person" in {*_entity_types(entity), *new_types}:
            from services.knowledge_graph_service import is_generic_person_description
            if is_generic_person_description(candidate):
                candidate = None
        if not candidate and not new_types:
            return None

        rejected: set[str] = set()
        for digests in (await self.db.execute(
            select(KgDescriptionProposal.rejected_digests).where(
                KgDescriptionProposal.user_id == owner_id,
                KgDescriptionProposal.entity_id == entity.id,
            )
        )).scalars():
            rejected.update(digests or [])
        if candidate and rejection_digest(owner_id, "description", candidate) in rejected:
            candidate = None
        new_types = [t for t in new_types if rejection_digest(owner_id, "type", t) not in rejected]
        if not candidate and not new_types:
            return None

        anchor = await self._source_anchor(source)
        if anchor is None:
            return None

        if not candidate:
            # Types alone may only join an open proposal of the SAME source: the
            # row has one delete anchor, and a type drawn from another source
            # would outlive that source and be shown under the wrong one.
            open_row = (await self.db.execute(
                select(KgDescriptionProposal).where(
                    KgDescriptionProposal.user_id == owner_id,
                    KgDescriptionProposal.entity_id == entity.id,
                    KgDescriptionProposal.status == KG_DESCRIPTION_PROPOSAL_PENDING,
                ).with_for_update().execution_options(populate_existing=True)
            )).scalar_one_or_none()
            if open_row is not None:
                if (open_row.document_id, open_row.conversation_id) != (
                    anchor["document_id"], anchor["conversation_id"],
                ):
                    return None
                held = list(open_row.proposed_types or [])
                seen = {t.casefold() for t in held}
                room = MAX_PROPOSED_TYPES - len(held)
                added = [t for t in new_types if t.casefold() not in seen][:max(room, 0)]
                if not added:
                    return None
                open_row.proposed_types = held + added
                open_row.updated_at = _now()
                await self.db.flush()
                return int(open_row.id)

        now = _now()
        table = KgDescriptionProposal.__table__
        stmt = pg_insert(table).values(
            user_id=owner_id, entity_id=entity.id, status=KG_DESCRIPTION_PROPOSAL_PENDING,
            proposed_description=candidate, proposed_types=new_types,
            source_kind=source.kind, rejected_digests=[],
            source_tier=int(source_tier), entity_tier_at_capture=int(entity.circle_tier or 0),
            created_at=now, updated_at=now, **anchor,
        )
        pending = text("status = 'pending'")
        if candidate:
            # The newest candidate WITH a description replaces the open one entirely.
            stmt = stmt.on_conflict_do_update(
                index_elements=["user_id", "entity_id"], index_where=pending,
                set_={
                    "proposed_description": stmt.excluded.proposed_description,
                    "proposed_types": stmt.excluded.proposed_types,
                    "source_kind": stmt.excluded.source_kind,
                    "document_id": stmt.excluded.document_id,
                    "conversation_id": stmt.excluded.conversation_id,
                    "source_tier": stmt.excluded.source_tier,
                    "entity_tier_at_capture": stmt.excluded.entity_tier_at_capture,
                    "updated_at": stmt.excluded.updated_at,
                },
            )
        else:
            # No open row was found above. If one appears concurrently, leave it
            # alone (its source is unknown here); the candidate is dropped.
            stmt = stmt.on_conflict_do_nothing(index_elements=["user_id", "entity_id"], index_where=pending)
        proposal_id = (await self.db.execute(stmt.returning(table.c.id))).scalar_one_or_none()
        if proposal_id is None:
            return None
        logger.info(
            "KG description proposal kept: id={} entity={} owner={} kind={}",
            proposal_id, entity.id, owner_id, source.kind,
        )
        return int(proposal_id)

    # --------------------------------------------------------------------- read

    async def _pending(self, user_id: int | None) -> list[KgDescriptionProposal]:
        q = (
            select(KgDescriptionProposal)
            .where(KgDescriptionProposal.status == KG_DESCRIPTION_PROPOSAL_PENDING)
            .order_by(KgDescriptionProposal.updated_at.desc(), KgDescriptionProposal.id.desc())
        )
        if user_id is not None:  # None = single-user mode (auth off)
            q = q.where(KgDescriptionProposal.user_id == user_id)
        return list((await self.db.execute(q)).scalars().all())

    async def _entities(self, ids: set[int]) -> dict[int, KGEntity]:
        if not ids:
            return {}
        rows = (await self.db.execute(select(KGEntity).where(KGEntity.id.in_(ids)))).scalars().all()
        return {e.id: e for e in rows}

    async def list_open(self, user_id: int | None) -> list[ProposalView]:
        """The caller's open proposals, after the lazy supersede. Commits."""
        rows = await self._pending(user_id)
        entities = await self._entities({p.entity_id for p in rows})
        views = [
            ProposalView(proposal=p, entity=entities[p.entity_id], types=list(p.proposed_types or []))
            for p in rows if _lapse(p, entities.get(p.entity_id))
        ]
        await self.db.commit()
        await self._attach_sources(views, user_id)
        return views

    async def _attach_sources(self, views: list[ProposalView], user_id: int | None) -> None:
        """Name the source only where the caller can still READ it."""
        from services.circle_sql import conversations_circles_filter, documents_circles_filter

        doc_ids = {v.proposal.document_id for v in views if v.proposal.document_id}
        conv_ids = {v.proposal.conversation_id for v in views if v.proposal.conversation_id}
        open_read = not settings.auth_enabled
        if not open_read and user_id is None:
            return
        titles: dict[int, str | None] = {}
        if doc_ids:
            clause, params = ("TRUE", {}) if open_read else documents_circles_filter(int(user_id))  # type: ignore[arg-type]
            for r in (await self.db.execute(text(
                "SELECT d.id, d.generated_title, d.title, d.filename FROM documents d "
                "LEFT JOIN knowledge_bases kb ON d.knowledge_base_id = kb.id "
                f"WHERE d.id = ANY(:ids) AND ({clause})"
            ), {"ids": list(doc_ids), **params})).all():
                titles[r.id] = r.generated_title or r.title or r.filename or None
        readable_convs: set[int] = set()
        if conv_ids:
            clause, params = ("TRUE", {}) if open_read else conversations_circles_filter(int(user_id), alias="c")  # type: ignore[arg-type]
            readable_convs = set((await self.db.execute(text(
                f"SELECT c.id FROM conversations c WHERE c.id = ANY(:ids) AND ({clause})"
            ), {"ids": list(conv_ids), **params})).scalars().all())
        for v in views:
            p = v.proposal
            if p.document_id in titles:
                v.source_readable, v.source_title = True, titles[p.document_id]
            elif p.conversation_id in readable_convs:
                v.source_readable, v.source_date = True, p.updated_at

    # ------------------------------------------------------------------ decide

    async def _owned_pending(
        self, proposal_id: int, user_id: int | None, *, lock: bool = False,
    ) -> KgDescriptionProposal | None:
        q = select(KgDescriptionProposal).where(
            KgDescriptionProposal.id == proposal_id,
            KgDescriptionProposal.status == KG_DESCRIPTION_PROPOSAL_PENDING,
        )
        if user_id is not None:
            q = q.where(KgDescriptionProposal.user_id == user_id)
        if lock:
            # populate_existing: the session may already hold this row from an
            # unlocked read; without it the locked SELECT hands back that
            # snapshot and every check after the lock tests stale data.
            q = q.with_for_update().execution_options(populate_existing=True)
        return (await self.db.execute(q)).scalar_one_or_none()

    async def reject(self, proposal_id: int, user_id: int | None) -> bool:
        """Reject: the text goes, its keyed digest stays. False = not the caller's / not open."""
        p = await self._owned_pending(proposal_id, user_id, lock=True)
        if p is None:
            await self.db.rollback()
            return False
        digests = list(p.rejected_digests or [])
        if p.proposed_description:
            digests.append(rejection_digest(p.user_id, "description", p.proposed_description))
        digests.extend(rejection_digest(p.user_id, "type", t) for t in (p.proposed_types or []))
        p.rejected_digests = list(dict.fromkeys(digests))
        entity_id = p.entity_id
        _close(p, KG_DESCRIPTION_PROPOSAL_REJECTED, resolved_by=user_id)
        await self.db.commit()
        logger.info("KG description proposal rejected: id={} entity={} by={}", proposal_id, entity_id, user_id)
        return True

    async def approve(
        self,
        proposal_id: int,
        user_id: int | None,
        *,
        description: str | None = None,
        types: list[str] | None = None,
        may_edit_shared: bool = False,
    ) -> KGEntity | None:
        """Apply an open proposal of the caller. None = not the caller's / not open.

        ``may_edit_shared``: the caller may write free text onto an entity that
        is not their own (the route passes KG_MANAGE). Without it an approval
        onto such an entity takes the text AS PROPOSED or not at all --
        otherwise the edit field would be a write path onto shared entities for
        everybody who can get a proposal for one.

        Raises :class:`ProposalError` for a refused approval. No chat-model
        call; only the entity embedding is recomputed (name + text), before any
        row lock is taken.
        """
        from services.knowledge_graph_service import (
            KnowledgeGraphService,
            is_generic_person_description,
        )

        preview = await self._owned_pending(proposal_id, user_id)
        if preview is None:
            return None
        ent_preview = (await self.db.execute(
            select(KGEntity).where(KGEntity.id == preview.entity_id)
        )).scalar_one_or_none()
        if not _is_live_for(ent_preview, preview.user_id):
            _close(preview, KG_DESCRIPTION_PROPOSAL_SUPERSEDED)
            await self.db.commit()
            raise ProposalError("entity_gone", 409)
        assert ent_preview is not None

        proposed_types = list(preview.proposed_types or [])
        chosen = proposed_types if types is None else list(dict.fromkeys(types))
        if any(t not in proposed_types for t in chosen):
            raise ProposalError("types_not_proposed")
        if description is not None and not preview.proposed_description:
            raise ProposalError("description_not_proposed")
        body = (preview.proposed_description if description is None else description) or ""
        body = body.strip()
        edited = description is not None and body != (preview.proposed_description or "").strip()
        if edited and ent_preview.user_id != preview.user_id and not may_edit_shared:
            raise ProposalError("edit_not_allowed", 403)
        if preview.proposed_description and not body:
            raise ProposalError("description_empty")
        if len(body) > MAX_DESCRIPTION_CHARS:
            raise ProposalError("description_too_long")
        final_types = list(dict.fromkeys(_entity_types(ent_preview) + chosen))
        if body and "person" in final_types and is_generic_person_description(body):
            raise ProposalError("description_generic")
        if not body and not chosen:
            raise ProposalError("nothing_to_apply")

        preview_name = ent_preview.name
        embedding: list[float] | None = None
        if body:
            kg = KnowledgeGraphService(self.db)
            try:
                embedding = await kg._get_embedding(kg._embed_input(preview_name, body))
            except Exception as e:  # best effort, like merge_entities
                logger.warning("KG description proposal {}: embedding failed ({})", proposal_id, type(e).__name__)

        # populate_existing is what makes the re-check below real: the embedding
        # call above can take seconds, and a plain locked SELECT would return
        # the identity-mapped ``ent_preview`` unrefreshed (same trap as in
        # kg_reconciler_service). Without it a description written meanwhile is
        # overwritten and a deleted entity is written onto.
        entity = (await self.db.execute(
            select(KGEntity).where(KGEntity.id == preview.entity_id)
            .with_for_update().execution_options(populate_existing=True)
        )).scalar_one_or_none()
        p = await self._owned_pending(proposal_id, user_id, lock=True)
        if p is None:  # a concurrent decision won
            await self.db.rollback()
            return None
        if not _is_live_for(entity, p.user_id):
            _close(p, KG_DESCRIPTION_PROPOSAL_SUPERSEDED)
            await self.db.commit()
            raise ProposalError("entity_gone", 409)
        assert entity is not None
        if body and ((entity.description or "").strip() or entity.name != preview_name):
            await self.db.rollback()
            raise ProposalError("description_present", 409)

        if body:
            entity.description = body
            if embedding is not None:
                entity.embedding = embedding
        if chosen:
            entity.entity_types = list(dict.fromkeys(_entity_types(entity) + chosen))
        _close(p, KG_DESCRIPTION_PROPOSAL_APPROVED, resolved_by=user_id)
        entity_id = entity.id
        await self.db.commit()
        await self.db.refresh(entity)
        logger.info("KG description proposal approved: id={} entity={} by={}", proposal_id, entity_id, user_id)
        return entity

    # --------------------------------------------------------- merge / retention

    async def repoint_after_merge(self, loser_id: int, winner_id: int) -> None:
        """Move the loser's proposals to the survivor, inside the merge transaction.

        Where one owner has an open proposal on both, the older one ends as
        ``superseded``. Closed rows move too, so a rejection keeps holding.
        """
        rows = (await self.db.execute(
            select(KgDescriptionProposal)
            .where(
                KgDescriptionProposal.entity_id.in_([loser_id, winner_id]),
                KgDescriptionProposal.status == KG_DESCRIPTION_PROPOSAL_PENDING,
            )
            .order_by(KgDescriptionProposal.updated_at.desc(), KgDescriptionProposal.id.desc())
            .with_for_update()
        )).scalars().all()
        newest_of: set[int] = set()
        for p in rows:
            if p.user_id in newest_of:
                _close(p, KG_DESCRIPTION_PROPOSAL_SUPERSEDED)
            else:
                newest_of.add(p.user_id)
        await self.db.flush()
        await self.db.execute(
            KgDescriptionProposal.__table__.update()
            .where(KgDescriptionProposal.entity_id == loser_id)
            .values(entity_id=winner_id)
        )

    async def sweep(self) -> dict[str, int]:
        """Retention + lapse over every owner's rows (the built-in task). Commits."""
        rows = await self._pending(None)
        entities = await self._entities({p.entity_id for p in rows})
        superseded = sum(1 for p in rows if not _lapse(p, entities.get(p.entity_id)))
        await self.db.flush()
        now = _now()
        t = KgDescriptionProposal
        deleted = 0
        for condition in (
            (t.status == KG_DESCRIPTION_PROPOSAL_PENDING)
            & (t.updated_at < now - timedelta(days=PENDING_RETENTION_DAYS)),
            (t.status == KG_DESCRIPTION_PROPOSAL_REJECTED)
            & (t.resolved_at < now - timedelta(days=REJECTED_RETENTION_DAYS)),
            t.status.in_([KG_DESCRIPTION_PROPOSAL_APPROVED, KG_DESCRIPTION_PROPOSAL_SUPERSEDED])
            & (t.resolved_at < now - timedelta(days=CLOSED_RETENTION_DAYS)),
        ):
            deleted += (await self.db.execute(delete(t).where(condition))).rowcount or 0
        await self.db.commit()
        return {"superseded": superseded, "deleted": deleted}
