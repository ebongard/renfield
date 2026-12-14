"""Postgres-only tests for the Phase 1 resolve_entity cascade (T3).

Cascade: exact-name -> surface-form (jsonb @>) -> embedding (same-tier + high
threshold, name+desc) -> create new. Real PG via ``pg_db_session`` (the @>
operator + halfvec cosine are PG-only). ``_get_embedding`` is mocked so the
embedding step is deterministic and never calls Ollama.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import EMBEDDING_DIMENSION, KGEntity, Role, User
from services.knowledge_graph_service import (
    KnowledgeGraphService,
    is_generic_person_description,
)

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]


@pytest.mark.unit
@pytest.mark.parametrize("desc,generic", [
    ("Vollständiger Name einer Person", True),
    ("  vollständiger name einer person.  ", True),  # trim + trailing dot
    ("Eine Person", True),
    ("A person.", True),
    ("full name of a person", True),
    ("Vollständiger Name laut Ausweis: Anna B.", False),  # contains phrase + identity
    ("Vorsitzende, eine Person des öffentlichen Lebens", False),
    ("Nachbarin aus Bonn", False),
    ("", False),
    (None, False),
])
def test_is_generic_person_description(desc, generic):
    assert is_generic_person_description(desc) is generic


def _vec(seed: int) -> list[float]:
    v = [0.0] * EMBEDDING_DIMENSION
    v[seed % EMBEDDING_DIMENSION] = 1.0
    return v


async def _make_user(db: AsyncSession, name: str) -> User:
    role = Role(name=f"{name}_role")
    db.add(role)
    await db.flush()
    user = User(username=name, email=f"{name}@ex.test", password_hash="x",
                role_id=role.id, is_active=True)
    db.add(user)
    await db.flush()
    return user


async def _entity(db, owner, name, *, tier=0, etype="person", **kw) -> KGEntity:
    e = KGEntity(user_id=owner.id, name=name, entity_type=etype, circle_tier=tier, **kw)
    db.add(e)
    await db.flush()
    return e


def _svc(db, monkeypatch, *, embed=None) -> KnowledgeGraphService:
    svc = KnowledgeGraphService(db)
    monkeypatch.setattr(svc, "_get_embedding",
                        AsyncMock(return_value=embed if embed is not None else _vec(1)))
    return svc


class TestExactAndSurfaceForm:
    async def test_exact_name_bumps_existing(self, pg_db_session, monkeypatch):
        owner = await _make_user(pg_db_session, "rc_exact")
        ent = await _entity(pg_db_session, owner, "Alice", mention_count=1)
        svc = _svc(pg_db_session, monkeypatch)

        got = await svc.resolve_entity("Alice", "person", owner.id)

        assert got.id == ent.id
        assert got.mention_count == 2  # bumped, no new row

    async def test_surface_form_match(self, pg_db_session, monkeypatch):
        owner = await _make_user(pg_db_session, "rc_sf")
        canon = await _entity(pg_db_session, owner, "Alice",
                              surface_forms=["Alice Brown"], mention_count=4)
        svc = _svc(pg_db_session, monkeypatch)

        # "Alice Brown" has no exact-name row, but it's a known surface form.
        got = await svc.resolve_entity("Alice Brown", "person", owner.id)

        assert got.id == canon.id
        assert got.mention_count == 5

    async def test_pointer_chase_skips_tombstone(self, pg_db_session, monkeypatch):
        owner = await _make_user(pg_db_session, "rc_ptr")
        live = await _entity(pg_db_session, owner, "Alice", mention_count=2)
        # a merge tombstone with the SAME name must never be returned
        await _entity(pg_db_session, owner, "Alice", mention_count=9,
                      is_active=False, canonical_id=live.id)
        svc = _svc(pg_db_session, monkeypatch)

        got = await svc.resolve_entity("Alice", "person", owner.id)
        assert got.id == live.id


class TestEmbeddingStep:
    async def test_same_tier_attaches(self, pg_db_session, monkeypatch):
        owner = await _make_user(pg_db_session, "rc_emb_same")
        bonn = await _entity(pg_db_session, owner, "Bonn", tier=0, etype="place",
                             embedding=_vec(7))
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(7))  # cosine 1.0 >= 0.85

        # different surface name, no exact/surface hit -> embedding match (same tier)
        got = await svc.resolve_entity("Bnn", "place", owner.id)
        assert got.id == bonn.id

    async def test_cross_tier_creates_new(self, pg_db_session, monkeypatch):
        owner = await _make_user(pg_db_session, "rc_emb_cross")
        bonn = await _entity(pg_db_session, owner, "Bonn", tier=2, etype="place",
                             embedding=_vec(8))
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(8))

        # embedding is identical, but the candidate is tier 2 and a fresh
        # extraction defaults to tier 0 -> same-tier guard refuses the fold,
        # a NEW tier-0 entity is created (reconciler proposes the cross-tier merge).
        got = await svc.resolve_entity("Bnn", "place", owner.id)
        assert got.id != bonn.id
        assert got.circle_tier == 0

    async def test_version_sibling_is_never_folded_inline(self, pg_db_session, monkeypatch):
        # #1329: a new release embeds >= the threshold to the previous one, yet
        # the names differ only in the version token — a different release.
        # Refused inline; a fresh entity is created (the reconciler proposes).
        owner = await _make_user(pg_db_session, "rc_emb_version")
        prev = await _entity(pg_db_session, owner, "Product A - 1.2.4", tier=0,
                             etype="thing", embedding=_vec(9), mention_count=3)
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(9))  # cosine 1.0

        got = await svc.resolve_entity("Product A - 1.2.5", "thing", owner.id)
        assert got.id != prev.id
        assert got.name == "Product A - 1.2.5"
        assert got.canonical_id is None
        assert prev.mention_count == 3  # the sibling was not bumped

    async def test_ocr_salvage_with_digit_in_shared_token_still_folds(
        self, pg_db_session, monkeypatch
    ):
        # Negative control for the refusal above: the differing token carries no
        # digit (only a SHARED token does), so the salvage still applies.
        owner = await _make_user(pg_db_session, "rc_emb_ocr_digit")
        room = await _entity(pg_db_session, owner, "Raum 12 Besprechung", tier=0,
                             etype="place", embedding=_vec(10))
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(10))

        got = await svc.resolve_entity("Raum 12 Besprchung", "place", owner.id)
        assert got.id == room.id


class TestCreateNew:
    async def test_new_entity_gets_multitype_and_is_canonical(self, pg_db_session, monkeypatch):
        owner = await _make_user(pg_db_session, "rc_new")
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(99))

        got = await svc.resolve_entity("Wikipedia", "organization", owner.id)

        assert got.id is not None
        assert got.entity_type == "organization"
        assert got.entity_types == ["organization"]  # multi-type seeded from scalar
        assert got.canonical_id is None               # canonical/live
        assert got.circle_tier == 0

    async def test_unknown_type_coerced_to_thing(self, pg_db_session, monkeypatch):
        owner = await _make_user(pg_db_session, "rc_new2")
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(98))

        got = await svc.resolve_entity("Quux", "spaceship", owner.id)
        assert got.entity_type == "thing"
        assert got.entity_types == ["thing"]


class TestPhase3CreateTier:
    async def test_create_tier_honored(self, pg_db_session, monkeypatch):
        # Phase 3: a backfilled household (tier 2) fact must mint a tier-2 entity,
        # not the legacy hardcoded tier-0.
        owner = await _make_user(pg_db_session, "rc_ct")
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(40))
        got = await svc.resolve_entity("Hausmeister", "person", owner.id, create_tier=2)
        assert got.id is not None and got.circle_tier == 2

    async def test_create_tier_clamped(self, pg_db_session, monkeypatch):
        owner = await _make_user(pg_db_session, "rc_clamp")
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(41))
        got = await svc.resolve_entity("Out", "person", owner.id, create_tier=99)
        assert got.circle_tier == 4  # clamped to the top of the 0..4 ladder

    async def test_create_tier_scopes_embedding_search(self, pg_db_session, monkeypatch):
        # An identical-embedding candidate at tier 0 must NOT be folded into when
        # create_tier=2 (same-tier guard now keyed on create_tier) -> new tier-2 row.
        owner = await _make_user(pg_db_session, "rc_ct_emb")
        t0 = await _entity(pg_db_session, owner, "Bonn", tier=0, etype="place", embedding=_vec(42))
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(42))  # cosine 1.0
        got = await svc.resolve_entity("Bnn", "place", owner.id, create_tier=2)
        assert got.id != t0.id and got.circle_tier == 2


class TestPhase3MatchEntityType:
    async def test_exact_name_wrong_type_skipped_when_scoped(self, pg_db_session, monkeypatch):
        # A "Bella" PLACE must not absorb a "Bella" PERSON resolve when type-scoped.
        owner = await _make_user(pg_db_session, "rc_mt_exact")
        place = await _entity(pg_db_session, owner, "Bella", tier=0, etype="place")
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(50))

        scoped = await svc.resolve_entity("Bella", "person", owner.id, match_entity_type=True)
        assert scoped.id != place.id and scoped.entity_type == "person"

    async def test_exact_name_matches_cross_type_by_default(self, pg_db_session, monkeypatch):
        # Control: without the flag, resolution stays type-blind (legacy behavior).
        owner = await _make_user(pg_db_session, "rc_mt_default")
        place = await _entity(pg_db_session, owner, "Bella", tier=0, etype="place")
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(51))

        got = await svc.resolve_entity("Bella", "person", owner.id)  # no flag
        assert got.id == place.id and got.entity_type == "place"  # matched the place

    async def test_surface_form_wrong_type_skipped_when_scoped(self, pg_db_session, monkeypatch):
        owner = await _make_user(pg_db_session, "rc_mt_sf")
        place = await _entity(pg_db_session, owner, "Bonn", tier=0, etype="place",
                              surface_forms=["Beuel"])
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(52))

        scoped = await svc.resolve_entity("Beuel", "person", owner.id, match_entity_type=True)
        assert scoped.id != place.id and scoped.entity_type == "person"

    async def test_embedding_wrong_type_skipped_when_scoped(self, pg_db_session, monkeypatch):
        owner = await _make_user(pg_db_session, "rc_mt_emb")
        place = await _entity(pg_db_session, owner, "Bella", tier=0, etype="place", embedding=_vec(53))
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(53))  # cosine 1.0, same tier

        scoped = await svc.resolve_entity("Bella2", "person", owner.id, match_entity_type=True)
        assert scoped.id != place.id and scoped.entity_type == "person"


class TestUseEmbeddingGuard:
    async def test_use_embedding_false_never_folds_a_different_name(self, pg_db_session, monkeypatch):
        # The bridge path (use_embedding=False) skips the embedding match for ANY
        # type, not just person — a non-person sanity check that the explicit opt-out
        # still works independently of the person rule.
        owner = await _make_user(pg_db_session, "rc_ue_false")
        bonn = await _entity(pg_db_session, owner, "Bonn", tier=0, etype="place",
                             embedding=_vec(60))
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(60))  # 'Beuel' embeds == Bonn

        got = await svc.resolve_entity("Beuel", "place", owner.id, create_tier=0,
                                       use_embedding=False)
        assert got.id != bonn.id and got.name == "Beuel"  # own entity despite the opt-out

    async def test_person_never_embedding_folds_even_when_enabled(self, pg_db_session, monkeypatch):
        # The live extraction-path fix: PERSON entities skip the embedding match
        # UNCONDITIONALLY (use_embedding default True), because a bare name embeds
        # onto a generic-person centroid and folded different people into one magnet
        # hub (entity #11). Even with embedding enabled, Jutta must get her own row.
        owner = await _make_user(pg_db_session, "rc_ue_true")
        anna = await _entity(pg_db_session, owner, "Anna Johanna von den Musterberg",
                             tier=0, etype="person", embedding=_vec(61))
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(61))  # 'Jutta' embeds == Anna

        got = await svc.resolve_entity("Jutta", "person", owner.id, create_tier=0,
                                       match_entity_type=True)  # use_embedding default True
        assert got.id != anna.id and got.name == "Jutta"  # own entity, NOT the Anna hub

    async def test_nonperson_still_embedding_folds_when_enabled(self, pg_db_session, monkeypatch):
        # Guard against over-disabling: NON-person types keep the embedding match on
        # the live path (it salvages OCR/typo variants like "Bnn"→"Bonn").
        owner = await _make_user(pg_db_session, "rc_ue_place")
        bonn = await _entity(pg_db_session, owner, "Bonn", tier=0, etype="place",
                             embedding=_vec(62))
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(62))  # cosine 1.0

        got = await svc.resolve_entity("Bnn", "place", owner.id, create_tier=0)
        assert got.id == bonn.id  # place still folds via embedding


class TestGenericDescriptionEnforcement:
    async def test_new_person_generic_desc_stripped(self, pg_db_session, monkeypatch):
        # Defense in depth: a new person row never STORES a generic meta-description
        # (which would re-create the magnet centroid), even though the LLM emitted one.
        owner = await _make_user(pg_db_session, "ge_strip")
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(70))
        got = await svc.resolve_entity("Jutta", "person", owner.id,
                                       description="Vollständiger Name einer Person")
        assert got.name == "Jutta" and got.description is None

    async def test_new_person_specific_desc_kept(self, pg_db_session, monkeypatch):
        owner = await _make_user(pg_db_session, "ge_keep")
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(71))
        got = await svc.resolve_entity("Jutta", "person", owner.id,
                                       description="Nachbarin aus Bonn")
        assert got.description == "Nachbarin aus Bonn"

    async def test_multitype_person_desc_stripped(self, pg_db_session, monkeypatch):
        # Person as a SECONDARY type still triggers the strip + the no-embed gate.
        owner = await _make_user(pg_db_session, "ge_multi")
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(72))
        got = await svc.resolve_entity("Die Musterbergs", "organization", owner.id,
                                       extra_types=["person"],
                                       description="Vollständiger Name einer Person")
        assert got.description is None
        assert "person" in (got.entity_types or [])

    async def test_nonperson_generic_like_desc_kept(self, pg_db_session, monkeypatch):
        # The strip is person-scoped: a non-person keeps its description verbatim.
        owner = await _make_user(pg_db_session, "ge_nonperson")
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(73))
        got = await svc.resolve_entity("Bonn", "place", owner.id,
                                       description="Eine Person")  # nonsensical but must be kept
        assert got.description == "Eine Person"


class _Reply:
    """Stands in for the extraction model's chat reply."""

    def __init__(self, content: str):
        self.message = type("M", (), {"content": content})()


class _Client:
    def __init__(self, content: str):
        self._content = content

    async def chat(self, **_kw):
        return _Reply(self._content)


_EXTRACTION_JSON = (
    '{"entities": [{"name": "Bonn", "types": ["place", "treatment site"],'
    ' "description": "Ort der Behandlung"}], "relations": []}'
)


class TestSourceTierGuard:
    """Content from a source never lands on an entity readable more widely (#1747).

    Tiers: 0 = self … 4 = public; a HIGHER tier is the wider one.
    """

    async def test_private_source_leaves_a_shared_entity_unenriched(self, pg_db_session, monkeypatch):
        owner = await _make_user(pg_db_session, "st_private")
        bonn = await _entity(pg_db_session, owner, "Bonn", tier=2, etype="place", mention_count=1)
        svc = _svc(pg_db_session, monkeypatch)

        got = await svc.resolve_entity(
            "Bonn", "place", owner.id, description="Ort der Behandlung",
            extra_types=["treatment site"], source_tier=0,
        )

        assert got.id == bonn.id
        assert got.description is None
        assert "treatment site" not in (got.entity_types or [])
        # The mention itself still counts.
        assert got.mention_count == 2 and got.last_seen_at is not None

    async def test_same_tier_source_still_enriches(self, pg_db_session, monkeypatch):
        owner = await _make_user(pg_db_session, "st_same")
        bonn = await _entity(pg_db_session, owner, "Bonn", tier=2, etype="place")
        svc = _svc(pg_db_session, monkeypatch)

        got = await svc.resolve_entity(
            "Bonn", "place", owner.id, description="Stadt am Rhein",
            extra_types=["city"], source_tier=2,
        )

        assert got.id == bonn.id
        assert got.description == "Stadt am Rhein"
        assert "city" in got.entity_types

    async def test_wider_source_enriches_a_more_private_entity(self, pg_db_session, monkeypatch):
        owner = await _make_user(pg_db_session, "st_wider")
        await _entity(pg_db_session, owner, "Bonn", tier=0, etype="place")
        svc = _svc(pg_db_session, monkeypatch)

        got = await svc.resolve_entity(
            "Bonn", "place", owner.id, description="Stadt am Rhein", source_tier=2,
        )
        assert got.description == "Stadt am Rhein"

    async def test_unknown_source_fails_closed(self, pg_db_session, monkeypatch):
        owner = await _make_user(pg_db_session, "st_unknown")
        shared = await _entity(pg_db_session, owner, "Bonn", tier=1, etype="place")
        own = await _entity(pg_db_session, owner, "Köln", tier=0, etype="place")
        svc = _svc(pg_db_session, monkeypatch)

        # No source tier = tier 0: a shared entity is not enriched …
        got = await svc.resolve_entity("Bonn", "place", owner.id, description="x", extra_types=["y"])
        assert got.id == shared.id and got.description is None
        assert "y" not in (got.entity_types or [])
        # … a self-tier entity is (nothing is narrower than tier 0).
        got = await svc.resolve_entity("Köln", "place", owner.id, description="Stadt am Rhein")
        assert got.id == own.id and got.description == "Stadt am Rhein"

    async def test_surface_form_path_is_guarded(self, pg_db_session, monkeypatch):
        owner = await _make_user(pg_db_session, "st_sf")
        canon = await _entity(pg_db_session, owner, "Bonn", tier=2, etype="place",
                              surface_forms=["Bundesstadt Bonn"])
        svc = _svc(pg_db_session, monkeypatch)

        got = await svc.resolve_entity(
            "Bundesstadt Bonn", "place", owner.id, description="Ort der Behandlung", source_tier=0,
        )
        assert got.id == canon.id and got.description is None

    async def test_embedding_path_is_guarded(self, pg_db_session, monkeypatch):
        # The embedding step searches at ``create_tier``; a caller creating at a
        # wider tier than its source must not enrich the match either.
        owner = await _make_user(pg_db_session, "st_emb")
        bonn = await _entity(pg_db_session, owner, "Bonn", tier=2, etype="place",
                             embedding=_vec(90))
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(90))

        got = await svc.resolve_entity(
            "Bnn", "place", owner.id, description="Ort der Behandlung",
            create_tier=2, source_tier=0,
        )
        assert got.id == bonn.id and got.description is None

    async def test_create_wider_than_the_source_carries_no_content(self, pg_db_session, monkeypatch):
        owner = await _make_user(pg_db_session, "st_create")
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(91))

        got = await svc.resolve_entity(
            "Bonn", "place", owner.id, description="Ort der Behandlung",
            extra_types=["treatment site"], create_tier=2, source_tier=0,
        )

        assert got.circle_tier == 2
        assert got.description is None
        assert got.entity_types == ["place"]
        # The embedding is built from the name alone.
        assert [c.args[0] for c in svc._get_embedding.await_args_list] == [svc._embed_input("Bonn", None)]

    async def test_create_at_the_source_tier_keeps_content(self, pg_db_session, monkeypatch):
        owner = await _make_user(pg_db_session, "st_create_same")
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(92))

        got = await svc.resolve_entity(
            "Bonn", "place", owner.id, description="Stadt am Rhein",
            extra_types=["city"], create_tier=2, source_tier=2,
        )

        assert got.circle_tier == 2
        assert got.description == "Stadt am Rhein"
        assert got.entity_types == ["place", "city"]
        assert [c.args[0] for c in svc._get_embedding.await_args_list] == [
            svc._embed_input("Bonn", "Stadt am Rhein")]

    async def test_document_extraction_passes_the_document_tier(self, pg_db_session, monkeypatch):
        monkeypatch.setattr(pg_db_session, "commit", pg_db_session.flush)
        owner = await _make_user(pg_db_session, "st_doc")
        bonn = await _entity(pg_db_session, owner, "Bonn", tier=2, etype="place")
        svc = _svc(pg_db_session, monkeypatch)
        svc._chat_client = _Client(_EXTRACTION_JSON)

        # A private document (tier 0) names the household entity.
        entities, _ = await svc.extract_from_text(
            "Behandlung in Bonn.", user_id=owner.id, source_ref="doc:1", tier_cap=0,
        )
        assert [e.id for e in entities] == [bonn.id]
        assert bonn.description is None
        assert "treatment site" not in (bonn.entity_types or [])

        # Negative control: a household document enriches it.
        await svc.extract_from_text(
            "Behandlung in Bonn.", user_id=owner.id, source_ref="doc:2", tier_cap=2,
        )
        assert bonn.description == "Ort der Behandlung"
        assert "treatment site" in bonn.entity_types

    async def test_document_extraction_without_a_cap_fails_closed(self, pg_db_session, monkeypatch):
        monkeypatch.setattr(pg_db_session, "commit", pg_db_session.flush)
        owner = await _make_user(pg_db_session, "st_doc_nocap")
        bonn = await _entity(pg_db_session, owner, "Bonn", tier=2, etype="place")
        svc = _svc(pg_db_session, monkeypatch)
        svc._chat_client = _Client(_EXTRACTION_JSON)

        await svc.extract_from_text("Behandlung in Bonn.", user_id=owner.id)
        assert bonn.description is None

    async def test_conversation_turn_is_a_self_tier_source(self, pg_db_session, monkeypatch):
        monkeypatch.setattr(pg_db_session, "commit", pg_db_session.flush)
        owner = await _make_user(pg_db_session, "st_turn")
        shared = await _entity(pg_db_session, owner, "Bonn", tier=2, etype="place", mention_count=1)
        svc = _svc(pg_db_session, monkeypatch)
        svc._chat_client = _Client(_EXTRACTION_JSON)

        await svc.extract_and_save("Ich bin in Bonn in Behandlung.", "Notiert.", user_id=owner.id)
        assert shared.description is None
        assert "treatment site" not in (shared.entity_types or [])
        assert shared.mention_count == 2

    async def test_conversation_turn_enriches_a_self_tier_entity(self, pg_db_session, monkeypatch):
        monkeypatch.setattr(pg_db_session, "commit", pg_db_session.flush)
        owner = await _make_user(pg_db_session, "st_turn_own")
        own = await _entity(pg_db_session, owner, "Bonn", tier=0, etype="place")
        svc = _svc(pg_db_session, monkeypatch)
        svc._chat_client = _Client(_EXTRACTION_JSON)

        await svc.extract_and_save("Ich bin in Bonn in Behandlung.", "Notiert.", user_id=owner.id)
        assert own.description == "Ort der Behandlung"

    async def test_note_links_pass_the_note_tier(self):
        from services.note_links import _resolve_note_entity

        kg = AsyncMock()
        await _resolve_note_entity(kg, "Einkauf", 2, 7)
        assert kg.resolve_entity.await_args.kwargs["source_tier"] == 2


class TestSourceOwnerGuard:
    """Content from a source never lands on an entity of another owner (#1752).

    Tier reach is per owner, so equal tier numbers of two owners say nothing.
    """

    async def test_entity_of_another_owner_is_not_enriched(self, pg_db_session, monkeypatch):
        account = await _make_user(pg_db_session, "so_account")
        source_owner = await _make_user(pg_db_session, "so_source")
        bonn = await _entity(pg_db_session, account, "Bonn", tier=0, etype="place", mention_count=1)
        svc = _svc(pg_db_session, monkeypatch)

        # Same tier number (0 = 0), which passes the tier gate, but another owner.
        got = await svc.resolve_entity(
            "Bonn", "place", account.id, description="Ort der Behandlung",
            extra_types=["treatment site"], source_tier=0, source_owner_id=source_owner.id,
        )
        assert got.id == bonn.id
        assert bonn.description is None
        assert "treatment site" not in (bonn.entity_types or [])
        assert bonn.mention_count == 2

        # Negative control: the entity's own owner is the source owner.
        await svc.resolve_entity(
            "Bonn", "place", account.id, description="Ort der Behandlung",
            extra_types=["treatment site"], source_tier=0, source_owner_id=account.id,
        )
        assert bonn.description == "Ort der Behandlung"
        assert "treatment site" in bonn.entity_types

    async def test_unowned_entity_is_not_enriched_for_a_named_owner(self, pg_db_session, monkeypatch):
        owner = await _make_user(pg_db_session, "so_unowned")
        unowned = KGEntity(user_id=None, name="Bonn", entity_type="place", circle_tier=0)
        pg_db_session.add(unowned)
        await pg_db_session.flush()
        svc = _svc(pg_db_session, monkeypatch)

        got = await svc.resolve_entity(
            "Bonn", "place", owner.id, description="Ort der Behandlung",
            source_tier=0, source_owner_id=owner.id,
        )
        assert got.id == unowned.id
        assert unowned.description is None

        # Negative control: no source owner given = not compared (as before).
        await svc.resolve_entity(
            "Bonn", "place", owner.id, description="Ort der Behandlung", source_tier=0,
        )
        assert unowned.description == "Ort der Behandlung"

    async def test_row_created_under_another_account_carries_no_content(self, pg_db_session, monkeypatch):
        account = await _make_user(pg_db_session, "so_create_account")
        source_owner = await _make_user(pg_db_session, "so_create_source")
        svc = _svc(pg_db_session, monkeypatch)

        foreign = await svc.resolve_entity(
            "Bundesstadt Bonn", "place", account.id, description="Ort der Behandlung",
            extra_types=["treatment site"], source_tier=0, source_owner_id=source_owner.id,
        )
        assert foreign.description is None
        assert foreign.entity_types == ["place"]
        assert svc._get_embedding.await_args.args[0] == svc._embed_input("Bundesstadt Bonn", None)

        # Negative control: created under the source owner's own account.
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(9))  # no similarity fold
        own = await svc.resolve_entity(
            "Rheinaue", "place", account.id, description="Park am Rhein",
            extra_types=["park"], source_tier=0, source_owner_id=account.id,
        )
        assert own.description == "Park am Rhein"
        assert own.entity_types == ["place", "park"]

    async def test_both_extraction_paths_name_the_source_owner(self, pg_db_session, monkeypatch):
        monkeypatch.setattr(pg_db_session, "commit", pg_db_session.flush)
        owner = await _make_user(pg_db_session, "so_paths")
        svc = _svc(pg_db_session, monkeypatch)
        svc._chat_client = _Client(_EXTRACTION_JSON)
        seen: list[int | None] = []
        real = svc.resolve_entity

        async def _spy(*args, **kwargs):
            seen.append(kwargs.get("source_owner_id"))
            return await real(*args, **kwargs)
        monkeypatch.setattr(svc, "resolve_entity", _spy)

        await svc.extract_from_text("Behandlung in Bonn.", user_id=owner.id, tier_cap=0)
        await svc.extract_and_save("Ich bin in Bonn in Behandlung.", "Notiert.", user_id=owner.id)
        assert seen == [owner.id, owner.id]

    async def test_gated_create_keeps_a_secondary_person_type(self, pg_db_session, monkeypatch):
        """ "person" is a safety marker (person guard, no embedding fold), not
        content: both create gates keep it and drop the other extras."""
        account = await _make_user(pg_db_session, "so_person_account")
        source_owner = await _make_user(pg_db_session, "so_person_source")
        svc = _svc(pg_db_session, monkeypatch)

        by_owner = await svc.resolve_entity(
            "Die Musterbergs", "organization", account.id, description="Familie am Rhein",
            extra_types=["band", "person"], source_tier=0, source_owner_id=source_owner.id,
        )
        assert by_owner.entity_types == ["organization", "person"]
        assert by_owner.description is None

        by_tier = await svc.resolve_entity(
            "Die Nachbarn", "organization", account.id, description="Familie nebenan",
            extra_types=["band", "person"], create_tier=2, source_tier=0,
        )
        assert by_tier.entity_types == ["organization", "person"]
        assert by_tier.description is None

        # Negative control: an ungated create keeps every type.
        svc = _svc(pg_db_session, monkeypatch, embed=_vec(9))
        free = await svc.resolve_entity(
            "Die Freunde", "organization", account.id, description="Freundeskreis",
            extra_types=["band", "person"], source_tier=0, source_owner_id=account.id,
        )
        assert free.entity_types == ["organization", "band", "person"]

