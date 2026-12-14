"""The graph of a document belongs to the document's owner (#1752).

Real Postgres, the real ingest hook on its own session: whoever TRIGGERS an
ingest (an admin reindexing another user's document, a member uploading into a
shared KB) is only the actor. Entities, edges and enrichment go to the owner;
the actor's graph is not read, not written and not enriched.
"""
from __future__ import annotations

import zlib

import pytest
from sqlalchemy import func, select

from models.database import (
    EMBEDDING_DIMENSION,
    Atom,
    Document,
    KGEntity,
    KGRelation,
    KnowledgeBase,
    Role,
    User,
)
from services import knowledge_graph_service as kg_mod
from services.knowledge_graph_service import (
    KnowledgeGraphService,
    _source_owner,
    kg_post_document_ingest_hook,
)
from utils.config import settings

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

_TEXT = "Die Klinik Nord liegt in Bonn."
_EXTRACTION_JSON = (
    '{"entities": ['
    '{"name": "Bonn", "types": ["place", "treatment site"], "description": "Ort der Behandlung"},'
    '{"name": "Klinik Nord", "types": ["organization"], "description": "Behandelnde Klinik"}],'
    ' "relations": [{"subject": "Klinik Nord", "predicate": "located_in",'
    ' "object": "Bonn", "confidence": 0.9}]}'
)


class _Reply:
    def __init__(self, content: str):
        self.message = type("M", (), {"content": content})()


class _Client:
    async def chat(self, **_kw):
        return _Reply(_EXTRACTION_JSON)


async def _embedding(_self, text_input: str) -> list[float]:
    """One axis per distinct input, so no two names fold on similarity."""
    v = [0.0] * EMBEDDING_DIMENSION
    v[zlib.crc32(text_input.encode()) % EMBEDDING_DIMENSION] = 1.0
    return v


async def _chat_client(_self):
    return _Client()


@pytest.fixture
def sessions(own_session_to_test_db, monkeypatch):
    """The hook's own session on the test database, model calls stubbed, auth on."""
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(KnowledgeGraphService, "_get_embedding", _embedding)
    monkeypatch.setattr(KnowledgeGraphService, "_get_chat_client", _chat_client)
    return own_session_to_test_db


async def _user(db, name: str) -> int:
    role = Role(name=f"{name}_role")
    db.add(role)
    await db.flush()
    user = User(username=name, email=f"{name}@ex.test", password_hash="x",
                role_id=role.id, is_active=True)
    db.add(user)
    await db.flush()
    return user.id


async def _document(db, *, kb_owner: int | None, atom_owner: int | None,
                    with_kb: bool = True, tier: int = 0) -> int:
    kb_id = None
    if with_kb:
        kb = KnowledgeBase(name=f"KB {kb_owner}-{atom_owner}", is_active=True, owner_id=kb_owner)
        db.add(kb)
        await db.flush()
        kb_id = kb.id
    atom_id = None
    if atom_owner is not None:
        atom_id = f"00000000-0000-0000-1752-{(kb_id or 0):06d}{atom_owner:06d}"
        db.add(Atom(atom_id=atom_id, atom_type="kb_document", source_table="documents",
                    source_id=atom_id[-12:], owner_user_id=atom_owner, policy={"tier": tier}))
        await db.flush()
    doc = Document(filename="d.pdf", file_path="/x/d.pdf", status="completed", chunk_count=0,
                   knowledge_base_id=kb_id, circle_tier=tier, atom_id=atom_id)
    db.add(doc)
    await db.flush()
    return doc.id


async def _bonn(db, owner: int | None) -> int:
    ent = KGEntity(user_id=owner, name="Bonn", entity_type="place", circle_tier=0, mention_count=1)
    db.add(ent)
    await db.flush()
    return ent.id


async def _graph_of(db, user_id: int) -> tuple[dict[str, KGEntity], int]:
    """A user's entities by name, and the number of that user's edges."""
    ents = (await db.execute(
        select(KGEntity).where(KGEntity.user_id == user_id)
    )).scalars().all()
    edges = (await db.execute(
        select(func.count(KGRelation.id)).where(KGRelation.user_id == user_id)
    )).scalar_one()
    return {e.name: e for e in ents}, int(edges)


class TestReindexByAnotherUser:
    async def test_actor_graph_untouched_owner_gets_everything(self, sessions):
        async with sessions() as db:
            actor, owner = await _user(db, "so_actor"), await _user(db, "so_owner")
            doc_id = await _document(db, kb_owner=owner, atom_owner=owner)
            actor_bonn = await _bonn(db, actor)
            await db.commit()

        # An admin reindexes the owner's document: user_id is the ACTOR.
        await kg_post_document_ingest_hook([_TEXT], document_id=doc_id, user_id=actor)

        async with sessions() as db:
            actor_ents, actor_edges = await _graph_of(db, actor)
            assert list(actor_ents) == ["Bonn"]            # nothing created under the actor
            bonn = actor_ents["Bonn"]
            assert bonn.id == actor_bonn
            assert bonn.description is None                # not enriched
            assert bonn.entity_types in (None, [], ["place"])
            assert bonn.mention_count == 1                 # not even counted
            assert actor_edges == 0

            owner_ents, owner_edges = await _graph_of(db, owner)
            assert sorted(owner_ents) == ["Bonn", "Klinik Nord"]
            assert owner_ents["Bonn"].description == "Ort der Behandlung"
            assert owner_edges == 1
            edge = (await db.execute(select(KGRelation))).scalar_one()
            assert edge.source_session_id == f"doc:{doc_id}"
            atom_owners = set((await db.execute(
                select(Atom.owner_user_id).where(Atom.atom_type.in_(["kg_node", "kg_edge"]))
            )).scalars().all())
            assert atom_owners == {owner}

    async def test_without_owner_resolution_the_actor_is_written(self, sessions, monkeypatch):
        """Negative control for the test above: the same scene with the owner
        resolution taken out files everything under the actor — so the test
        above is able to fail."""
        async def _as_actor(_db, _document_id, actor_id):
            return True, actor_id
        monkeypatch.setattr(kg_mod, "_extraction_owner", _as_actor)
        async with sessions() as db:
            actor, owner = await _user(db, "so_ctl_actor"), await _user(db, "so_ctl_owner")
            doc_id = await _document(db, kb_owner=owner, atom_owner=owner)
            await _bonn(db, actor)
            await db.commit()

        await kg_post_document_ingest_hook([_TEXT], document_id=doc_id, user_id=actor)

        async with sessions() as db:
            actor_ents, actor_edges = await _graph_of(db, actor)
            assert sorted(actor_ents) == ["Bonn", "Klinik Nord"]
            assert actor_ents["Bonn"].description == "Ort der Behandlung"
            assert actor_edges == 1
            assert (await _graph_of(db, owner))[0] == {}

    async def test_owner_reindex_enriches_the_owners_entity(self, sessions):
        """The owner's own reindex behaves as before."""
        async with sessions() as db:
            owner = await _user(db, "so_self")
            doc_id = await _document(db, kb_owner=owner, atom_owner=owner)
            own_bonn = await _bonn(db, owner)
            await db.commit()

        await kg_post_document_ingest_hook([_TEXT], document_id=doc_id, user_id=owner)

        async with sessions() as db:
            ents, edges = await _graph_of(db, owner)
            assert sorted(ents) == ["Bonn", "Klinik Nord"]
            assert ents["Bonn"].id == own_bonn
            assert ents["Bonn"].description == "Ort der Behandlung"
            assert "treatment site" in ents["Bonn"].entity_types
            assert ents["Bonn"].mention_count == 2
            assert edges == 1


class TestWhoTheOwnerIs:
    async def test_kb_owner_decides_over_the_atom_owner(self, sessions):
        """A document moved across owners before #1460: the KB owner reads it
        as owner (``circle_sql``), so the KB owner gets the graph."""
        async with sessions() as db:
            atom_owner, kb_owner = await _user(db, "so_atom"), await _user(db, "so_kb")
            doc_id = await _document(db, kb_owner=kb_owner, atom_owner=atom_owner)
            assert await _source_owner(db, doc_id) == kb_owner
            await db.commit()

        await kg_post_document_ingest_hook([_TEXT], document_id=doc_id, user_id=atom_owner)

        async with sessions() as db:
            assert sorted((await _graph_of(db, kb_owner))[0]) == ["Bonn", "Klinik Nord"]
            assert (await _graph_of(db, atom_owner))[0] == {}

    async def test_atom_owner_where_the_kb_names_none(self, sessions):
        async with sessions() as db:
            actor, owner = await _user(db, "so_nokb_actor"), await _user(db, "so_nokb_owner")
            kb_less = await _document(db, kb_owner=None, atom_owner=owner, with_kb=False)
            ownerless_kb = await _document(db, kb_owner=None, atom_owner=owner)
            assert await _source_owner(db, kb_less) == owner
            assert await _source_owner(db, ownerless_kb) == owner
            assert await _source_owner(db, 987654321) is None
            await db.commit()

        await kg_post_document_ingest_hook([_TEXT], document_id=kb_less, user_id=actor)

        async with sessions() as db:
            assert sorted((await _graph_of(db, owner))[0]) == ["Bonn", "Klinik Nord"]
            assert (await _graph_of(db, actor))[0] == {}


class TestNoOwner:
    async def _ownerless(self, sessions) -> tuple[int, int]:
        async with sessions() as db:
            actor = await _user(db, "so_none_actor")
            doc_id = await _document(db, kb_owner=None, atom_owner=None)
            await db.commit()
        return actor, doc_id

    async def _entity_count(self, sessions) -> int:
        async with sessions() as db:
            return int((await db.execute(select(func.count(KGEntity.id)))).scalar_one())

    async def test_ownerless_document_is_skipped_with_auth_on(self, sessions):
        actor, doc_id = await self._ownerless(sessions)
        await kg_post_document_ingest_hook([_TEXT], document_id=doc_id, user_id=actor)
        assert await self._entity_count(sessions) == 0

    async def test_missing_document_is_skipped_with_auth_on(self, sessions):
        actor, _ = await self._ownerless(sessions)
        await kg_post_document_ingest_hook([_TEXT], document_id=987654321, user_id=actor)
        assert await self._entity_count(sessions) == 0

    async def test_auth_off_keeps_the_callers_user(self, sessions, monkeypatch):
        """Single-user mode is one trust domain: unchanged, and the negative
        control for the two skips above (the same call does extract)."""
        monkeypatch.setattr(settings, "auth_enabled", False)
        actor, doc_id = await self._ownerless(sessions)
        await kg_post_document_ingest_hook([_TEXT], document_id=doc_id, user_id=actor)
        async with sessions() as db:
            assert sorted((await _graph_of(db, actor))[0]) == ["Bonn", "Klinik Nord"]

    async def test_chat_upload_belongs_to_the_uploader(self, sessions):
        async with sessions() as db:
            uploader = await _user(db, "so_upload")
            await db.commit()
        await kg_post_document_ingest_hook([_TEXT], document_id=None, user_id=uploader)
        async with sessions() as db:
            assert sorted((await _graph_of(db, uploader))[0]) == ["Bonn", "Klinik Nord"]

    async def test_chat_upload_without_identity_is_skipped_with_auth_on(self, sessions):
        async with sessions() as db:
            await _user(db, "so_first_user")  # the fallback account it used to land on
            await db.commit()
        await kg_post_document_ingest_hook([_TEXT], document_id=None, user_id=None)
        assert await self._entity_count(sessions) == 0
