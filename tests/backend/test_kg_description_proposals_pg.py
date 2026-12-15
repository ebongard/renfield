"""Owner-approved description proposals for shared entities (#1753).

Real Postgres, the real hooks on their own sessions, the real routes. What a
private source suggests for an entity that is shared more widely is kept as a
proposal ONLY the owner of the source sees; nothing reaches anyone else before
that owner approves.

Every block names its negative control: the same setup with the one condition
flipped, so a green test cannot come from "nothing happened at all".
"""
from __future__ import annotations

import asyncio
import json
import zlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from models.database import (
    EMBEDDING_DIMENSION,
    Atom,
    CircleMembership,
    Conversation,
    Document,
    KgDescriptionProposal,
    KGEntity,
    KGRelation,
    KnowledgeBase,
    Role,
    User,
)
from services import kg_description_proposals as proposals_mod
from services.circle_sql import PeerScope
from services.kg_description_proposals import (
    KgDescriptionProposalService,
    ProposalSource,
    rejection_digest,
)
from services.knowledge_graph_service import (
    KnowledgeGraphService,
    kg_post_document_ingest_hook,
    kg_post_message_hook,
)
from utils.config import settings

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

_TEXT = "Ort der Behandlung"
_OTHER_TEXT = "Stadt am Rhein"
_TYPE = "treatment site"

#: What the stubbed extraction returns; tests change it between turns.
_EXTRACTED: dict = {}


def _extraction(description: str | None = _TEXT, types: tuple[str, ...] = ("place", _TYPE),
                name: str = "Bonn") -> None:
    _EXTRACTED["json"] = json.dumps({
        "entities": [{"name": name, "types": list(types), "description": description or ""}],
        "relations": [],
    })


class _Client:
    async def chat(self, **_kw):
        return SimpleNamespace(message=SimpleNamespace(content=_EXTRACTED["json"]))


def _vector(text_input: str) -> list[float]:
    v = [0.0] * EMBEDDING_DIMENSION
    v[zlib.crc32(text_input.encode()) % EMBEDDING_DIMENSION] = 1.0
    return v


async def _embedding(_self, text_input: str) -> list[float]:
    return _vector(text_input)


async def _chat_client(_self):
    return _Client()


@pytest.fixture
def sessions(own_session_to_test_db, monkeypatch):
    """The hooks' own sessions on the test database, model calls stubbed, auth + flag on."""
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "kg_description_proposals_enabled", True)
    monkeypatch.setattr(KnowledgeGraphService, "_get_embedding", _embedding)
    monkeypatch.setattr(KnowledgeGraphService, "_get_chat_client", _chat_client)
    _extraction()
    return own_session_to_test_db


async def _user(db, name: str) -> int:
    role = Role(name=f"{name}_role", permissions=["kg.view"])
    db.add(role)
    await db.flush()
    user = User(username=name, email=f"{name}@ex.test", password_hash="x",
                role_id=role.id, is_active=True)
    db.add(user)
    await db.flush()
    return user.id


async def _entity(db, owner: int | None, *, name: str = "Bonn", tier: int = 2,
                  etype: str = "place", description: str | None = None) -> int:
    ent = KGEntity(user_id=owner, name=name, entity_type=etype, circle_tier=tier,
                   mention_count=1, description=description, is_active=True,
                   embedding=_vector(name))
    db.add(ent)
    await db.flush()
    return ent.id


async def _conversation(db, owner: int | None, session_id: str) -> int:
    conv = Conversation(session_id=session_id, user_id=owner, circle_tier=0)
    db.add(conv)
    await db.flush()
    return conv.id


async def _document(db, owner: int, *, tier: int = 0) -> int:
    kb = KnowledgeBase(name=f"KB {owner}", is_active=True, owner_id=owner)
    db.add(kb)
    await db.flush()
    atom_id = f"00000000-0000-0000-1753-{kb.id:06d}{owner:06d}"
    db.add(Atom(atom_id=atom_id, atom_type="kb_document", source_table="documents",
                source_id=atom_id[-12:], owner_user_id=owner, policy={"tier": tier}))
    await db.flush()
    doc = Document(filename="brief.pdf", title="Arztbrief", file_path="/x/brief.pdf",
                   status="completed", chunk_count=0, knowledge_base_id=kb.id,
                   circle_tier=tier, atom_id=atom_id)
    db.add(doc)
    await db.flush()
    return doc.id


async def _rows(db, **where) -> list[KgDescriptionProposal]:
    q = select(KgDescriptionProposal).order_by(KgDescriptionProposal.id)
    for column, value in where.items():
        q = q.where(getattr(KgDescriptionProposal, column) == value)
    return list((await db.execute(q)).scalars().all())


async def _seed(sessions, *, tier: int = 2, etype: str = "place", second_user: bool = True) -> dict:
    """A (owner of the source) and B (member of A's circle at tier 2), A's shared entity."""
    async with sessions() as db:
        a = await _user(db, "dp_a")
        b = await _user(db, "dp_b") if second_user else None
        if b is not None:
            db.add(CircleMembership(circle_owner_id=a, member_user_id=b,
                                    dimension="tier", value=2, granted_by=a))
        entity = await _entity(db, a, tier=tier, etype=etype)
        conversation = await _conversation(db, a, "dp-session")
        await db.commit()
    return {"a": a, "b": b, "entity": entity, "conversation": conversation}


async def _turn(user_id: int | None, session_id: str = "dp-session") -> None:
    await kg_post_message_hook("Ich war in Bonn.", "Verstanden.", user_id=user_id, session_id=session_id)


# --------------------------------------------------------------------------- #
# (1) Capture
# --------------------------------------------------------------------------- #

class TestCapture:
    async def test_private_turn_keeps_the_entity_empty_and_one_row_for_the_owner(self, sessions):
        ids = await _seed(sessions)
        await _turn(ids["a"])
        await _turn(ids["a"])          # the same turn again: still ONE row

        async with sessions() as db:
            entity = await db.get(KGEntity, ids["entity"])
            assert entity.description is None
            assert entity.entity_types in (None, [], ["place"])
            assert entity.mention_count == 3                    # the mention itself counted
            rows = await _rows(db)
            assert len(rows) == 1
            row = rows[0]
            assert (row.user_id, row.entity_id, row.status) == (ids["a"], ids["entity"], "pending")
            assert row.proposed_description == _TEXT
            assert row.proposed_types == [_TYPE]
            assert (row.source_kind, row.conversation_id, row.document_id) == (
                "turn", ids["conversation"], None)
            assert (row.source_tier, row.entity_tier_at_capture) == (0, 2)

    async def test_flag_off_keeps_nothing(self, sessions, monkeypatch):
        monkeypatch.setattr(settings, "kg_description_proposals_enabled", False)
        ids = await _seed(sessions)
        await _turn(ids["a"])
        async with sessions() as db:
            assert (await db.get(KGEntity, ids["entity"])).description is None
            assert await _rows(db) == []

    async def test_negative_control_an_equally_private_entity_is_enriched_not_proposed(self, sessions):
        ids = await _seed(sessions, tier=0)
        await _turn(ids["a"])
        async with sessions() as db:
            assert (await db.get(KGEntity, ids["entity"])).description == _TEXT
            assert await _rows(db) == []

    async def test_a_private_document_proposes_with_the_document_as_anchor(self, sessions):
        ids = await _seed(sessions)
        async with sessions() as db:
            doc_id = await _document(db, ids["a"], tier=0)
            await db.commit()
        await kg_post_document_ingest_hook(["Die Behandlung war in Bonn."], document_id=doc_id, user_id=ids["a"])
        async with sessions() as db:
            assert (await db.get(KGEntity, ids["entity"])).description is None
            (row,) = await _rows(db)
            assert (row.source_kind, row.document_id, row.conversation_id) == ("document", doc_id, None)
            assert row.user_id == ids["a"]

    async def test_no_stored_conversation_means_no_proposal(self, sessions):
        ids = await _seed(sessions)
        await _turn(ids["a"], session_id="never-stored")
        async with sessions() as db:
            assert await _rows(db) == []
            assert (await db.get(KGEntity, ids["entity"])).mention_count == 2  # the resolve itself ran

    async def test_types_alone_open_a_proposal_and_nothing_new_changes_nothing(self, sessions):
        ids = await _seed(sessions)
        _extraction(description=None, types=("place",))
        await _turn(ids["a"])
        async with sessions() as db:
            assert await _rows(db) == []                        # neither text nor a new type
        _extraction(description=None)
        await _turn(ids["a"])
        async with sessions() as db:
            (row,) = await _rows(db)
            assert (row.proposed_description, row.proposed_types) == (None, [_TYPE])

    async def test_ownerless_entity_is_proposed_an_entity_of_another_user_never(self, sessions):
        """The owner bar of #1752 captures too -- for an OWNERLESS entity only."""
        ids = await _seed(sessions)
        async with sessions() as db:
            await db.execute(text("UPDATE kg_entities SET user_id = NULL, circle_tier = 0 WHERE id = :e"),
                             {"e": ids["entity"]})
            foreign = await _entity(db, ids["b"], name="Köln")
            await db.commit()
        await _turn(ids["a"])
        async with sessions() as db:
            (row,) = await _rows(db)
            assert (row.user_id, row.entity_id) == (ids["a"], ids["entity"])
            assert (await db.get(KGEntity, ids["entity"])).description is None
            # B's entity: the service itself refuses, whatever the caller passes.
            kept = await KgDescriptionProposalService(db).capture(
                entity=await db.get(KGEntity, foreign),
                source=ProposalSource(kind="turn", owner_id=ids["a"], conversation_id=ids["conversation"]),
                description=_TEXT, types=[_TYPE], source_tier=0,
            )
            assert kept is None
            assert len(await _rows(db)) == 1


# --------------------------------------------------------------------------- #
# (2) Nobody but the owner sees anything before the approval
# --------------------------------------------------------------------------- #

@pytest.fixture
async def api(sessions, app_with_test_db):
    """The real routes, each request on a session of its own, signed in as a chosen user."""
    from services.auth_service import get_current_user, get_user_or_default
    from services.database import get_db

    app = app_with_test_db

    async def _fresh_db():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = _fresh_db

    class _Api:
        async def as_user(self, user_id: int) -> AsyncClient:
            async with sessions() as db:
                user = (await db.execute(
                    select(User).options(selectinload(User.role)).where(User.id == user_id)
                )).scalar_one()
            app.dependency_overrides[get_current_user] = lambda: user
            app.dependency_overrides[get_user_or_default] = lambda: user
            return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    return _Api()


_BASE = "/api/knowledge-graph/description-proposals"


def _no_model_server(monkeypatch) -> None:
    import services.kg_retrieval as kg_mod
    import services.memory_retrieval as mem_mod
    import services.rag_retrieval as rag_mod
    import services.skill_service as skill_mod
    import utils.llm_client as llm_mod

    class _Embedder:
        async def embeddings(self, **_kw):
            return SimpleNamespace(embedding=_vector("Bonn"))

    embedder = _Embedder()
    for mod in (kg_mod, mem_mod, rag_mod, skill_mod, llm_mod):
        monkeypatch.setattr(mod, "get_embed_client", lambda: embedder)

    async def _no_names(self, query, lang="de"):
        return []

    monkeypatch.setattr(kg_mod.KGRetrieval, "_extract_query_entities", _no_names)
    monkeypatch.setattr(settings, "graph_expansion_enabled", True)
    monkeypatch.setattr(settings, "skills_enabled", False)


async def _everything_b_can_read(sessions, ids: dict) -> dict[str, str]:
    """Each read path B (and a peer of A) has onto the entity, rendered to text."""
    from services.kg_retrieval import KGRetrieval
    from services.polymorphic_atom_store import PolymorphicAtomStore

    out: dict[str, str] = {}
    async with sessions() as db:
        entity = await KnowledgeGraphService(db).get_entity(
            ids["entity"], asker_id=ids["b"], enforce_circle=True)
        out["entity_get"] = repr((entity.name, entity.description, entity.entity_types)) if entity else ""
    async with sessions() as db:
        kg = KGRetrieval(db)
        out["kg_context"] = repr(await kg.get_relevant_context("Bonn", user_id=ids["b"]))
        out["kg_atoms"] = repr(await kg.get_relevant_atoms("Bonn", user_id=ids["b"]))
    async with sessions() as db:
        await db.execute(text("SELECT 1"))          # warm, as `get_db` hands it over
        out["store"] = repr(await PolymorphicAtomStore(db).query(
            "Bonn", asker_id=ids["b"], max_visible_tier=2, top_k=20))
    async with sessions() as db:
        await db.execute(text("SELECT 1"))
        out["peer"] = repr(await PolymorphicAtomStore(db).query(
            "Bonn", asker_id=ids["a"], max_visible_tier=2, top_k=20,
            peer=PeerScope(owner_id=ids["a"], tier=2), federated=True))
    return out


class TestInvisibleToEveryoneElse:
    async def test_b_sees_no_text_anywhere_until_a_approves(self, sessions, api, monkeypatch):
        _no_model_server(monkeypatch)
        ids = await _seed(sessions)
        async with sessions() as db:
            # An edge, so that the string context has something to say about the entity.
            rhein = await _entity(db, ids["a"], name="Rhein")
            db.add(KGRelation(user_id=ids["a"], subject_id=ids["entity"], predicate="liegt_am",
                              object_id=rhein, circle_tier=2, is_active=True, confidence=1.0))
            await db.commit()
        await _turn(ids["a"])
        async with sessions() as db:
            (row,) = await _rows(db)
        pid = row.id

        # B: an empty list, and A's id answers like an unknown one.
        async with await api.as_user(ids["b"]) as b:
            assert (await b.get(_BASE)).json() == {"proposals": []}
            foreign_approve = await b.post(f"{_BASE}/{pid}/approve", json={})
            foreign_reject = await b.post(f"{_BASE}/{pid}/reject")
            unknown = await b.post(f"{_BASE}/999999/approve", json={})
            assert foreign_approve.status_code == foreign_reject.status_code == 404
            assert foreign_approve.json() == unknown.json()
        async with sessions() as db:
            assert [r.status for r in await _rows(db)] == ["pending"]   # B changed nothing

        before = await _everything_b_can_read(sessions, ids)
        for path, rendered in before.items():
            # Reach first: B does read the entity on this path -- else "no text" proves nothing.
            assert "Bonn" in rendered, f"{path}: the entity itself is not reached"
            assert _TEXT not in rendered and _TYPE not in rendered, path

        # A sees it, with the source it can still read.
        async with await api.as_user(ids["a"]) as a:
            listed = (await a.get(_BASE)).json()["proposals"]
            assert [(p["id"], p["proposed_description"], p["proposed_types"]) for p in listed] == [
                (pid, _TEXT, [_TYPE])]
            assert listed[0]["entity"] == {
                "id": ids["entity"], "name": "Bonn", "entity_type": "place", "circle_tier": 2}
            assert listed[0]["source"]["kind"] == "turn" and listed[0]["source"]["readable"] is True
            approved = await a.post(f"{_BASE}/{pid}/approve", json={})
            assert approved.status_code == 200 and approved.json()["description"] == _TEXT

        after = await _everything_b_can_read(sessions, ids)
        assert _TEXT in after["entity_get"] and _TYPE in after["entity_get"]
        async with sessions() as db:
            (row,) = await _rows(db)
            assert (row.status, row.proposed_description, row.proposed_types) == ("approved", None, [])
            assert row.resolved_by_user_id == ids["a"] and row.resolved_at is not None

    async def test_flag_off_every_route_is_404(self, sessions, api, monkeypatch):
        ids = await _seed(sessions)
        await _turn(ids["a"])
        async with sessions() as db:
            (row,) = await _rows(db)
        monkeypatch.setattr(settings, "kg_description_proposals_enabled", False)
        async with await api.as_user(ids["a"]) as a:
            assert (await a.get(_BASE)).status_code == 404
            assert (await a.post(f"{_BASE}/{row.id}/approve", json={})).status_code == 404
            assert (await a.post(f"{_BASE}/{row.id}/reject")).status_code == 404
        async with sessions() as db:
            assert [r.status for r in await _rows(db)] == ["pending"]

    async def test_the_source_is_named_only_while_the_caller_can_read_it(self, sessions, api):
        ids = await _seed(sessions)
        async with sessions() as db:
            doc_id = await _document(db, ids["a"], tier=0)
            await db.commit()
        await kg_post_document_ingest_hook(["Text"], document_id=doc_id, user_id=ids["a"])
        async with await api.as_user(ids["a"]) as a:
            (shown,) = (await a.get(_BASE)).json()["proposals"]
            assert shown["source"] == {"kind": "document", "readable": True, "title": "Arztbrief", "date": None}
        # The KB (and with it the document) passes to B: A no longer reads it.
        async with sessions() as db:
            await db.execute(text(
                "UPDATE knowledge_bases SET owner_id = :b WHERE id = "
                "(SELECT knowledge_base_id FROM documents WHERE id = :d)"), {"b": ids["b"], "d": doc_id})
            await db.execute(text(
                "UPDATE atoms SET owner_user_id = :b WHERE atom_id = "
                "(SELECT atom_id FROM documents WHERE id = :d)"), {"b": ids["b"], "d": doc_id})
            await db.commit()
        async with await api.as_user(ids["a"]) as a:
            (shown,) = (await a.get(_BASE)).json()["proposals"]
            assert shown["source"] == {"kind": "document", "readable": False, "title": None, "date": None}


# --------------------------------------------------------------------------- #
# (3) Rejection
# --------------------------------------------------------------------------- #

class TestRejection:
    async def test_a_rejected_text_stays_away_another_one_comes(self, sessions, api):
        ids = await _seed(sessions)
        await _turn(ids["a"])
        async with sessions() as db:
            (row,) = await _rows(db)
        async with await api.as_user(ids["a"]) as a:
            assert (await a.post(f"{_BASE}/{row.id}/reject")).status_code == 200
            assert (await a.post(f"{_BASE}/{row.id}/reject")).status_code == 404   # closed = gone

        async with sessions() as db:
            (row,) = await _rows(db)
            assert (row.status, row.proposed_description, row.proposed_types) == ("rejected", None, [])
            raw = (await db.execute(text(
                "SELECT row_to_json(p)::text FROM kg_description_proposals p WHERE id = :i"),
                {"i": row.id})).scalar_one()
            assert _TEXT not in raw and _TYPE not in raw                  # no cleartext anywhere
            assert row.rejected_digests == [
                rejection_digest(ids["a"], "description", _TEXT),
                rejection_digest(ids["a"], "type", _TYPE),
            ]

        _extraction(description="  ort der  BEHANDLUNG. ")                 # the same text, re-spelled
        await _turn(ids["a"])
        async with sessions() as db:
            assert [r.status for r in await _rows(db)] == ["rejected"]

        _extraction(description=_OTHER_TEXT)                               # negative control
        await _turn(ids["a"])
        async with sessions() as db:
            _rejected, fresh = await _rows(db)
            assert (fresh.status, fresh.proposed_description) == ("pending", _OTHER_TEXT)
            assert fresh.proposed_types == []                              # the rejected type stays out

    async def test_the_digest_is_keyed_and_bound_to_the_owner(self, sessions, monkeypatch):
        import hashlib
        first = rejection_digest(1, "description", _TEXT)
        assert first != hashlib.sha256(_TEXT.encode()).hexdigest()
        assert first != hashlib.sha256(proposals_mod._normalize(_TEXT).encode()).hexdigest()
        assert first != rejection_digest(2, "description", _TEXT)
        assert first != rejection_digest(1, "type", _TEXT)
        monkeypatch.setattr(settings, "secret_key", "another-secret-for-this-test")
        assert first != rejection_digest(1, "description", _TEXT)          # not computable without the key


# --------------------------------------------------------------------------- #
# (4) One open proposal per (owner, entity)
# --------------------------------------------------------------------------- #

class TestOnePerOwnerAndEntity:
    async def test_a_newer_candidate_replaces_the_open_one(self, sessions):
        ids = await _seed(sessions)
        await _turn(ids["a"])
        async with sessions() as db:
            doc_id = await _document(db, ids["a"], tier=0)
            await db.commit()
        _extraction(description=_OTHER_TEXT, types=("place",))
        await kg_post_document_ingest_hook(["Text"], document_id=doc_id, user_id=ids["a"])
        async with sessions() as db:
            (row,) = await _rows(db)
            assert (row.proposed_description, row.proposed_types) == (_OTHER_TEXT, [])
            assert (row.source_kind, row.document_id, row.conversation_id) == ("document", doc_id, None)

    async def test_unique_holds_under_concurrent_capture(self, sessions):
        ids = await _seed(sessions)

        async def _capture(description: str) -> None:
            async with sessions() as db:
                entity = await db.get(KGEntity, ids["entity"])
                await KgDescriptionProposalService(db).capture(
                    entity=entity,
                    source=ProposalSource(kind="turn", owner_id=ids["a"], conversation_id=ids["conversation"]),
                    description=description, types=None, source_tier=0,
                )
                await asyncio.sleep(0.05)      # both hold their statement open before committing
                await db.commit()

        await asyncio.gather(*(_capture(f"Fassung {i}") for i in range(6)))
        async with sessions() as db:
            rows = await _rows(db)
            assert len(rows) == 1 and rows[0].proposed_description.startswith("Fassung ")

    async def test_the_database_itself_refuses_a_second_open_row(self, sessions):
        ids = await _seed(sessions)
        insert = text(
            "INSERT INTO kg_description_proposals (user_id, entity_id, status, source_kind, conversation_id) "
            "VALUES (:u, :e, :s, 'turn', :c)")
        params = {"u": ids["a"], "e": ids["entity"], "c": ids["conversation"]}
        async with sessions() as db:
            await db.execute(insert, {**params, "s": "pending"})
            await db.execute(insert, {**params, "s": "rejected"})    # negative control: closed rows may repeat
            await db.execute(insert, {**params, "s": "rejected"})
            await db.commit()
        async with sessions() as db:
            with pytest.raises(IntegrityError):
                await db.execute(insert, {**params, "s": "pending"})


# --------------------------------------------------------------------------- #
# (5) Source deleted, merge, tombstone, description set elsewhere
# --------------------------------------------------------------------------- #

class TestLifecycle:
    async def test_deleting_the_conversation_or_the_document_deletes_the_proposal(self, sessions):
        ids = await _seed(sessions)
        await _turn(ids["a"])
        async with sessions() as db:
            other = await _entity(db, ids["a"], name="Köln")
            doc_id = await _document(db, ids["a"], tier=0)
            await db.commit()
        _extraction(name="Köln")
        await kg_post_document_ingest_hook(["Text"], document_id=doc_id, user_id=ids["a"])
        async with sessions() as db:
            assert sorted(r.source_kind for r in await _rows(db)) == ["document", "turn"]
            await db.execute(text("DELETE FROM documents WHERE id = :d"), {"d": doc_id})
            await db.commit()
            assert [(r.source_kind, r.entity_id) for r in await _rows(db)] == [("turn", ids["entity"])]
            await db.execute(text("DELETE FROM conversations WHERE id = :c"), {"c": ids["conversation"]})
            await db.commit()
            assert await _rows(db) == []
            assert await db.get(KGEntity, other) is not None            # the entities stay

    async def test_merge_repoints_and_supersedes_the_older_of_two(self, sessions):
        ids = await _seed(sessions)
        await _turn(ids["a"])
        async with sessions() as db:
            survivor = await _entity(db, ids["a"], name="Bonn am Rhein")
            await db.commit()
        async with sessions() as db:
            assert await KnowledgeGraphService(db).merge_entities(ids["entity"], survivor) is not None
        async with sessions() as db:
            (row,) = await _rows(db)
            assert (row.entity_id, row.status, row.proposed_description) == (survivor, "pending", _TEXT)

            # A second duplicate with a NEWER open proposal: the older one ends.
            third = await _entity(db, ids["a"], name="Bonn (Stadt)")
            await db.flush()
            db.add(KgDescriptionProposal(
                user_id=ids["a"], entity_id=third, source_kind="turn", conversation_id=ids["conversation"],
                proposed_description=_OTHER_TEXT, proposed_types=[],
                updated_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=5)))
            await db.commit()
        async with sessions() as db:
            assert await KnowledgeGraphService(db).merge_entities(third, survivor) is not None
        async with sessions() as db:
            older, newer = await _rows(db)
            assert {older.entity_id, newer.entity_id} == {survivor}
            assert (older.status, older.proposed_description) == ("superseded", None)
            assert (newer.status, newer.proposed_description) == ("pending", _OTHER_TEXT)

    @pytest.mark.parametrize("damage", [
        "UPDATE kg_entities SET is_active = false WHERE id = :e",                       # soft delete
        "UPDATE kg_entities SET canonical_id = :other, is_active = false WHERE id = :e",  # merge tombstone
        "UPDATE kg_entities SET user_id = :b WHERE id = :e",                            # another owner's
    ])
    async def test_a_dead_or_foreign_entity_supersedes_on_read_and_on_approve(self, sessions, api, damage):
        ids = await _seed(sessions)
        await _turn(ids["a"])
        async with sessions() as db:
            (row,) = await _rows(db)
            other = await _entity(db, ids["a"], name="Köln")
            binds = {"e": ids["entity"], "other": other, "b": ids["b"]}
            await db.execute(text(damage), {k: v for k, v in binds.items() if f":{k}" in damage})
            await db.commit()
        async with await api.as_user(ids["a"]) as a:
            refused = await a.post(f"{_BASE}/{row.id}/approve", json={})
            assert (refused.status_code, refused.json()["detail"]) == (409, {"code": "entity_gone"})
            assert (await a.get(_BASE)).json() == {"proposals": []}
        async with sessions() as db:
            (row,) = await _rows(db)
            assert (row.status, row.proposed_description) == ("superseded", None)
            assert (await db.get(KGEntity, ids["entity"])).description is None

    async def test_a_description_set_elsewhere_is_409_and_the_text_part_lapses(self, sessions, api):
        ids = await _seed(sessions)
        await _turn(ids["a"])
        async with sessions() as db:
            (row,) = await _rows(db)
            await db.execute(text("UPDATE kg_entities SET description = 'Bundesstadt' WHERE id = :e"),
                             {"e": ids["entity"]})
            await db.commit()
        async with await api.as_user(ids["a"]) as a:
            refused = await a.post(f"{_BASE}/{row.id}/approve", json={})
            assert (refused.status_code, refused.json()["detail"]) == (409, {"code": "description_present"})
            (shown,) = (await a.get(_BASE)).json()["proposals"]       # the type is still on offer
            assert (shown["proposed_description"], shown["proposed_types"]) == (None, [_TYPE])
            assert (await a.post(f"{_BASE}/{row.id}/approve", json={})).status_code == 200
        async with sessions() as db:
            entity = await db.get(KGEntity, ids["entity"])
            assert entity.description == "Bundesstadt" and _TYPE in entity.entity_types

    async def test_without_types_left_the_lapsed_proposal_ends(self, sessions, api):
        ids = await _seed(sessions)
        _extraction(types=("place",))
        await _turn(ids["a"])
        async with sessions() as db:
            await db.execute(text("UPDATE kg_entities SET description = 'Bundesstadt' WHERE id = :e"),
                             {"e": ids["entity"]})
            await db.commit()
        async with await api.as_user(ids["a"]) as a:
            assert (await a.get(_BASE)).json() == {"proposals": []}
        async with sessions() as db:
            (row,) = await _rows(db)
            assert (row.status, row.proposed_description) == ("superseded", None)

    async def test_never_applied_on_its_own_when_the_entity_becomes_private(self, sessions, api):
        ids = await _seed(sessions)
        await _turn(ids["a"])
        async with sessions() as db:
            await db.execute(text("UPDATE kg_entities SET circle_tier = 0 WHERE id = :e"), {"e": ids["entity"]})
            await db.commit()
        async with await api.as_user(ids["a"]) as a:
            assert len((await a.get(_BASE)).json()["proposals"]) == 1
        async with sessions() as db:
            await KgDescriptionProposalService(db).sweep()
        async with sessions() as db:
            assert (await db.get(KGEntity, ids["entity"])).description is None
            assert [r.status for r in await _rows(db)] == ["pending"]


# --------------------------------------------------------------------------- #
# (6) Approval
# --------------------------------------------------------------------------- #

class TestApproval:
    async def test_the_edited_text_and_the_chosen_types_land_and_the_embedding_follows(self, sessions, api):
        ids = await _seed(sessions)
        _extraction(types=("place", _TYPE, "city"))
        await _turn(ids["a"])
        async with sessions() as db:
            (row,) = await _rows(db)
        edited = "Stadt, in der die Behandlung stattfand"
        async with await api.as_user(ids["a"]) as a:
            outside = await a.post(f"{_BASE}/{row.id}/approve", json={"types": ["city", "capital"]})
            assert (outside.status_code, outside.json()["detail"]) == (422, {"code": "types_not_proposed"})
            done = await a.post(f"{_BASE}/{row.id}/approve",
                                json={"description": f"  {edited}  ", "types": ["city"]})
            assert done.status_code == 200
        async with sessions() as db:
            entity = await db.get(KGEntity, ids["entity"])
            assert entity.description == edited
            assert entity.entity_types == ["place", "city"]              # _TYPE was not chosen
            assert entity.circle_tier == 2                                # tiers are not touched
            embedding = [float(x) for x in entity.embedding]
            assert embedding == _vector(f"Bonn: {edited}")
            assert embedding != _vector("Bonn")                           # control: it did move

    async def test_a_generic_person_description_is_refused(self, sessions, api):
        ids = await _seed(sessions, etype="person")
        _extraction(types=("person",))
        await _turn(ids["a"])
        async with sessions() as db:
            (row,) = await _rows(db)
        async with await api.as_user(ids["a"]) as a:
            generic = await a.post(f"{_BASE}/{row.id}/approve", json={"description": "Eine Person."})
            assert (generic.status_code, generic.json()["detail"]) == (422, {"code": "description_generic"})
            empty = await a.post(f"{_BASE}/{row.id}/approve", json={"description": "   "})
            assert empty.json()["detail"] == {"code": "description_empty"}
            long = await a.post(f"{_BASE}/{row.id}/approve", json={"description": "x" * 1001})
            assert long.json()["detail"] == {"code": "description_too_long"}
        async with sessions() as db:
            assert (await db.get(KGEntity, ids["entity"])).description is None
            assert [r.status for r in await _rows(db)] == ["pending"]
        async with await api.as_user(ids["a"]) as a:                     # control: a real one passes
            assert (await a.post(f"{_BASE}/{row.id}/approve", json={})).status_code == 200

    async def test_a_generic_person_description_is_not_even_captured(self, sessions):
        ids = await _seed(sessions, etype="person")
        _extraction(description="Vollständiger Name einer Person", types=("person",))
        await _turn(ids["a"])
        async with sessions() as db:
            assert await _rows(db) == []

    async def test_an_ownerless_shared_entity_can_be_approved(self, sessions):
        ids = await _seed(sessions)
        async with sessions() as db:
            await db.execute(text("UPDATE kg_entities SET user_id = NULL WHERE id = :e"), {"e": ids["entity"]})
            await db.commit()
        await _turn(ids["a"])
        async with sessions() as db:
            (row,) = await _rows(db)
            assert await KgDescriptionProposalService(db).approve(row.id, ids["b"]) is None  # not B's
        async with sessions() as db:
            entity = await KgDescriptionProposalService(db).approve(row.id, ids["a"])
            assert entity is not None and entity.description == _TEXT and entity.user_id is None


# --------------------------------------------------------------------------- #
# (7) Identity and retention
# --------------------------------------------------------------------------- #

class TestIdentityAndRetention:
    async def test_auth_on_a_turn_without_identity_proposes_nothing(self, sessions, monkeypatch):
        ids = await _seed(sessions)
        async with sessions() as db:
            await db.execute(text("UPDATE kg_entities SET user_id = NULL WHERE id = :e"), {"e": ids["entity"]})
            await db.commit()
        await _turn(None)
        async with sessions() as db:
            assert await _rows(db) == []
            assert (await db.get(KGEntity, ids["entity"])).mention_count == 2   # the resolve ran

        monkeypatch.setattr(settings, "auth_enabled", False)             # negative control
        await _turn(None)
        async with sessions() as db:
            (row,) = await _rows(db)
            assert row.user_id == ids["a"]                               # the single-user account

    async def test_the_retention_task_deletes_by_the_deadlines(self, sessions):
        from services.scheduled_tasks import builtins

        ids = await _seed(sessions)
        now = datetime.now(UTC).replace(tzinfo=None)

        def _row(status: str, age_days: int, entity: int) -> KgDescriptionProposal:
            when = now - timedelta(days=age_days)
            return KgDescriptionProposal(
                user_id=ids["a"], entity_id=entity, status=status, source_kind="turn",
                conversation_id=ids["conversation"],
                proposed_description=_TEXT if status == "pending" else None, proposed_types=[],
                created_at=when, updated_at=when, resolved_at=None if status == "pending" else when)

        async with sessions() as db:
            old_entity = await _entity(db, ids["a"], name="Köln")
            cases = {
                "pending_old": _row("pending", 91, old_entity),
                "pending_kept": _row("pending", 89, ids["entity"]),
                "rejected_old": _row("rejected", 366, ids["entity"]),
                "rejected_kept": _row("rejected", 364, ids["entity"]),
                "approved_old": _row("approved", 31, ids["entity"]),
                "approved_kept": _row("approved", 29, ids["entity"]),
                "superseded_old": _row("superseded", 31, ids["entity"]),
                "superseded_kept": _row("superseded", 29, ids["entity"]),
            }
            db.add_all(cases.values())
            await db.commit()
            by_id = {row.id: name for name, row in cases.items()}

        summary = await builtins._kg_description_proposal_retention_handler(None, {})
        assert summary == "0 Vorschläge erledigt, 4 gelöscht"
        async with sessions() as db:
            assert sorted(by_id[r.id] for r in await _rows(db)) == [
                "approved_kept", "pending_kept", "rejected_kept", "superseded_kept"]
        assert await builtins._kg_description_proposal_retention_handler(None, {}) is None

    async def test_the_task_is_registered_and_seeded(self):
        from services.scheduled_tasks import builtins
        from services.scheduled_tasks.registry import get_handler

        builtins.register_builtin_handlers()
        assert get_handler("kg_description_proposal_retention") is not None
        assert [s for s in builtins.builtin_task_seeds()
                if s.handler_key == "kg_description_proposal_retention"]

    async def test_no_row_count_leaks_into_the_list(self, sessions, api):
        """The list carries the proposals and nothing else -- no total, no counter."""
        ids = await _seed(sessions)
        async with await api.as_user(ids["b"]) as b:
            assert set((await b.get(_BASE)).json()) == {"proposals"}
        async with sessions() as db:
            assert (await db.execute(select(func.count(KgDescriptionProposal.id)))).scalar_one() == 0


# --------------------------------------------------------------------------- #
# (9) Review findings on #1763
# --------------------------------------------------------------------------- #

class TestReviewFindings:
    @pytest.mark.parametrize(("meanwhile", "code", "left"), [
        ("UPDATE kg_entities SET description = 'Bundesstadt' WHERE id = :e", "description_present", "Bundesstadt"),
        ("UPDATE kg_entities SET is_active = false WHERE id = :e", "entity_gone", None),
    ])
    async def test_a_write_during_the_embedding_call_is_seen_after_the_lock(
        self, sessions, api, monkeypatch, meanwhile, code, left,
    ):
        """The embedding call takes seconds and holds no lock. What another
        session writes meanwhile must be what the check after the lock sees --
        not the row as it was read before."""
        ids = await _seed(sessions)
        await _turn(ids["a"])
        async with sessions() as db:
            (row,) = await _rows(db)
        calls = []

        async def _embedding_with_a_concurrent_write(_self, text_input: str) -> list[float]:
            calls.append(text_input)
            async with sessions() as other:
                await other.execute(text(meanwhile), {"e": ids["entity"]})
                await other.commit()
            return _vector(text_input)

        monkeypatch.setattr(KnowledgeGraphService, "_get_embedding", _embedding_with_a_concurrent_write)
        async with await api.as_user(ids["a"]) as a:
            refused = await a.post(f"{_BASE}/{row.id}/approve", json={})
        assert calls, "the concurrent write never happened: the test would prove nothing"
        assert (refused.status_code, refused.json()["detail"]) == (409, {"code": code})
        async with sessions() as db:
            assert (await db.get(KGEntity, ids["entity"])).description == left

    async def test_free_text_onto_an_entity_that_is_not_the_callers_needs_kg_manage(self, sessions, api):
        ids = await _seed(sessions)
        async with sessions() as db:
            await db.execute(text("UPDATE kg_entities SET user_id = NULL WHERE id = :e"), {"e": ids["entity"]})
            await db.commit()
        await _turn(ids["a"])
        async with sessions() as db:
            (row,) = await _rows(db)
        async with await api.as_user(ids["a"]) as a:
            edited = await a.post(f"{_BASE}/{row.id}/approve", json={"description": "Etwas ganz anderes"})
            assert (edited.status_code, edited.json()["detail"]) == (403, {"code": "edit_not_allowed"})
        async with sessions() as db:
            assert (await db.get(KGEntity, ids["entity"])).description is None
            assert [r.status for r in await _rows(db)] == ["pending"]
        async with await api.as_user(ids["a"]) as a:
            # The text as proposed (also with stray whitespace) is no edit.
            same = await a.post(f"{_BASE}/{row.id}/approve", json={"description": f" {_TEXT} "})
            assert same.status_code == 200
        async with sessions() as db:
            assert (await db.get(KGEntity, ids["entity"])).description == _TEXT

    async def test_with_kg_manage_the_edit_onto_an_ownerless_entity_passes(self, sessions, api):
        ids = await _seed(sessions)
        async with sessions() as db:
            await db.execute(text("UPDATE kg_entities SET user_id = NULL WHERE id = :e"), {"e": ids["entity"]})
            user = (await db.execute(
                select(User).options(selectinload(User.role)).where(User.id == ids["a"])
            )).scalar_one()
            user.role.permissions = ["kg.view", "kg.manage"]
            await db.commit()
        await _turn(ids["a"])
        async with sessions() as db:
            (row,) = await _rows(db)
        async with await api.as_user(ids["a"]) as a:
            done = await a.post(f"{_BASE}/{row.id}/approve", json={"description": "Etwas ganz anderes"})
            assert done.status_code == 200
        async with sessions() as db:
            assert (await db.get(KGEntity, ids["entity"])).description == "Etwas ganz anderes"

    async def test_types_alone_join_only_the_proposal_of_their_own_source(self, sessions):
        ids = await _seed(sessions)
        await _turn(ids["a"])                                             # text + _TYPE from "dp-session"
        async with sessions() as db:
            await _conversation(db, ids["a"], "dp-2")
            await db.commit()
        _extraction(description=None, types=("place", "patient"))
        await _turn(ids["a"], "dp-2")                                     # another source: dropped
        async with sessions() as db:
            (row,) = await _rows(db)
            assert (row.proposed_types, row.conversation_id) == ([_TYPE], ids["conversation"])
        await _turn(ids["a"])                                             # control: the same source joins
        async with sessions() as db:
            (row,) = await _rows(db)
            assert (row.proposed_description, row.proposed_types) == (_TEXT, [_TYPE, "patient"])

    async def test_the_joined_type_list_is_capped_and_ignores_case(self, sessions):
        ids = await _seed(sessions)
        await _turn(ids["a"])
        _extraction(description=None, types=("place", _TYPE.upper(), *[f"kind {i}" for i in range(20)]))
        await _turn(ids["a"])
        async with sessions() as db:
            (row,) = await _rows(db)
            assert len(row.proposed_types) == 12
            assert [t.casefold() for t in row.proposed_types].count(_TYPE) == 1

    async def test_a_conversation_of_somebody_else_anchors_nothing(self, sessions):
        ids = await _seed(sessions)
        async with sessions() as db:
            await _conversation(db, ids["b"], "dp-of-b")
            await _conversation(db, None, "dp-of-nobody")
            await db.commit()
        await _turn(ids["a"], "dp-of-b")
        await _turn(ids["a"], "dp-of-nobody")
        async with sessions() as db:
            assert await _rows(db) == []
        await _turn(ids["a"])                                             # control: the own one does
        async with sessions() as db:
            assert len(await _rows(db)) == 1

    async def test_a_failing_capture_does_not_fail_the_extraction(self, sessions, monkeypatch):
        ids = await _seed(sessions)

        async def _broken(_self, **_kw):
            raise RuntimeError("capture is down")

        monkeypatch.setattr(KgDescriptionProposalService, "capture", _broken)
        async with sessions() as db:
            before = (await db.get(KGEntity, ids["entity"])).mention_count
        await _turn(ids["a"])
        async with sessions() as db:
            assert await _rows(db) == []
            entity = await db.get(KGEntity, ids["entity"])
            assert entity.mention_count == before + 1                     # the turn itself was saved
            assert entity.description is None

    async def test_a_types_only_proposal_takes_no_text_and_needs_a_chosen_type(self, sessions, api):
        ids = await _seed(sessions)
        _extraction(description=None, types=("place", _TYPE))
        await _turn(ids["a"])
        async with sessions() as db:
            (row,) = await _rows(db)
            assert (row.proposed_description, row.proposed_types) == (None, [_TYPE])
        async with await api.as_user(ids["a"]) as a:
            text_in = await a.post(f"{_BASE}/{row.id}/approve", json={"description": "Ein Text"})
            assert (text_in.status_code, text_in.json()["detail"]) == (422, {"code": "description_not_proposed"})
            nothing = await a.post(f"{_BASE}/{row.id}/approve", json={"types": []})
            assert (nothing.status_code, nothing.json()["detail"]) == (422, {"code": "nothing_to_apply"})
            assert (await a.post(f"{_BASE}/{row.id}/approve", json={})).status_code == 200   # control
        async with sessions() as db:
            entity = await db.get(KGEntity, ids["entity"])
            assert entity.description is None and _TYPE in entity.entity_types
