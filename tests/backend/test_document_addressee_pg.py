"""An auto-ingested document belongs to its addressee (#1850).

Before: with auth on, the folder-ingest credential (also the scanner's) had no
owner, every document was filed ownerless, and the atom owner fell back to the
smallest ``users.id`` -- the admin account. Documents and their Schicht-A facts
were tier 0 and admin-only; the person a letter was addressed to saw nothing.

Now (``services.document_addressee``), after Schicht A:
- one matching addressee -> owner (document moved into her inbox via AtomService);
- several -> the first is the owner, the others get a grant;
- none, or ambiguous -> an explicitly configured ingest owner keeps it; the
  provisional owner of an ownerless credential hands it to the admin account
  (ambiguous also opens a review);
- every admin always reaches document and facts through a ROLE-FOLLOWING grant,
  so a user who loses ``admin`` loses the access;
- a credential without an owner is refused while auth is on (``no_owner``).

Real Postgres throughout (the filters are Postgres SQL). Invented names only.
"""
from __future__ import annotations

import json
from collections import defaultdict
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import (
    FOLDER_INGEST_SOURCE,
    Atom,
    Document,
    DocumentFact,
    KnowledgeBase,
    Role,
    User,
)
from services import document_addressee as da
from services.ingest_common import get_or_create_owned_kb
from services.rag_service import RAGService
from utils.config import settings

pytestmark = [pytest.mark.backend, pytest.mark.database]

ADMIN_PERMS = ["admin", "kb.all"]
PLAIN_PERMS = ["kb.own", "kb.shared"]


async def _role(db: AsyncSession, name: str, perms: list[str]) -> Role:
    role = Role(name=name, permissions=perms, is_system=False)
    db.add(role)
    await db.flush()
    return role


async def _user(db: AsyncSession, username: str, role: Role, first=None, last=None, **kw) -> User:
    user = User(
        username=username, password_hash="x", role_id=role.id,
        first_name=first, last_name=last, **kw,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


@pytest.fixture
async def people(db_session: AsyncSession, monkeypatch):
    """The admin account (lowest id), a second admin, the scanner credential's
    explicitly configured owner and three ordinary people. A document of the
    admin account in its inbox stands for the provisional owner of an ownerless
    credential."""
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "folder_ingest_target_user", "scanner-dienst")
    monkeypatch.setattr(settings, "email_ingest_mailboxes_json", "")
    admin_role = await _role(db_session, "rolle-admin", ADMIN_PERMS)
    plain_role = await _role(db_session, "rolle-mitglied", PLAIN_PERMS)
    p = {
        "admin": await _user(db_session, "verwaltung", admin_role),
        "admin2": await _user(db_session, "ada", admin_role, "Ada", "Verwalterin"),
        "scanner": await _user(db_session, "scanner-dienst", plain_role),
        "erika": await _user(db_session, "erika", plain_role, "Erika", "Musterfrau"),
        "max": await _user(db_session, "max", plain_role, "Max", "Mustermann"),
        "paula": await _user(db_session, "paula", plain_role, "Paula", "Beispiel"),
    }
    p["plain_role"] = plain_role
    return p


async def _ingested_doc(
    db: AsyncSession, owner_id: int, label: str, recipients: list[str], *,
    source: str | None = FOLDER_INGEST_SOURCE, tier: int = 0,
) -> Document:
    """A completed watch-folder document of the provisional owner, one chunk,
    the recipient facts in order plus an issuer fact."""
    kb = await get_or_create_owned_kb(db, "Eingang", owner_id, description="Eingang")
    doc = await RAGService(db).create_document_record(
        file_path=f"/tmp/{label}.pdf", knowledge_base_id=kb.id, filename=f"{label}.pdf",
        file_hash=f"h-{label}", owner_user_id_override=owner_id, circle_tier_override=tier,
        source=source,
    )
    await db.execute(
        text("INSERT INTO document_chunks (document_id, content, chunk_index, circle_tier) "
             "VALUES (:d, :c, 0, :t)"),
        {"d": doc.id, "c": f"Inhalt {label}", "t": tier},
    )
    doc.status = "completed"
    await db.commit()
    for value in recipients:
        await _fact(db, doc, "empfaenger", value)
    await _fact(db, doc, "aussteller", "Stadtwerke Beispielstadt")
    return doc


async def _admin_doc(db: AsyncSession, people, label: str, recipients: list[str]) -> Document:
    """A document of an OWNERLESS credential: provisionally the admin account's."""
    return await _ingested_doc(db, people["admin"].id, label, recipients)


async def _fact(db: AsyncSession, doc: Document, kind: str, value: str, *,
                tier: int | None = None) -> DocumentFact:
    from services.atom_service import AtomService

    owner = (await db.execute(
        select(Atom.owner_user_id).where(Atom.atom_id == doc.atom_id))).scalar_one()
    fact_tier = doc.circle_tier if tier is None else tier
    svc = AtomService(db)
    atom_id = await svc.create_with_source(atom_type="document_fact", owner_user_id=owner, tier=fact_tier)
    fact = DocumentFact(
        document_id=doc.id, category="universal", kind=kind, value=value,
        atom_id=atom_id, circle_tier=fact_tier, tier_overridden=tier is not None,
    )
    db.add(fact)
    await db.flush()
    await svc.finalize_source_id(atom_id, fact.id)
    await db.commit()
    return fact


async def _sees_doc(db: AsyncSession, asker: int, doc_id: int) -> bool:
    from services.circle_sql import document_chunks_circles_filter, documents_circles_filter

    clause, params = document_chunks_circles_filter(asker)
    chunk = (await db.execute(text(
        "SELECT 1 FROM document_chunks dc JOIN documents d ON d.id = dc.document_id "
        "LEFT JOIN knowledge_bases kb ON kb.id = d.knowledge_base_id "
        f"WHERE d.id = :doc AND ({clause})"), {**params, "doc": doc_id})).first() is not None
    clause, params = documents_circles_filter(asker)
    document = (await db.execute(text(
        "SELECT 1 FROM documents d LEFT JOIN knowledge_bases kb ON kb.id = d.knowledge_base_id "
        f"WHERE d.id = :doc AND ({clause})"), {**params, "doc": doc_id})).first() is not None
    assert chunk == document, "chunks and document must follow one rule"
    return document


async def _visible_facts(db: AsyncSession, asker: int, doc_id: int) -> int:
    from services.circle_sql import document_facts_circles_filter

    clause, params = document_facts_circles_filter(asker)
    return (await db.execute(text(
        "SELECT count(*) FROM document_facts df JOIN documents d ON d.id = df.document_id "
        "LEFT JOIN knowledge_bases kb ON kb.id = d.knowledge_base_id "
        f"WHERE d.id = :doc AND ({clause})"), {**params, "doc": doc_id})).scalar_one()


async def _resolver_sees(db: AsyncSession, asker: int, atom_id: str) -> bool:
    from services.circle_resolver import CircleResolver, atom_from_orm

    atom = (await db.execute(select(Atom).where(Atom.atom_id == atom_id))).scalar_one()
    return await CircleResolver(db).can_access_atom(asker, atom_from_orm(atom))


async def _owner_and_kb(db: AsyncSession, doc_id: int) -> tuple[int, int | None, int]:
    """(atom owner, KB owner, KB id) read from the database."""
    row = (await db.execute(text(
        "SELECT a.owner_user_id, kb.owner_id, d.knowledge_base_id FROM documents d "
        "JOIN atoms a ON a.atom_id = d.atom_id "
        "LEFT JOIN knowledge_bases kb ON kb.id = d.knowledge_base_id WHERE d.id = :d"
    ), {"d": doc_id})).one()
    return row[0], row[1], row[2]


async def _fact_owners(db: AsyncSession, doc_id: int) -> set[int]:
    return set((await db.execute(text(
        "SELECT DISTINCT a.owner_user_id FROM document_facts f JOIN atoms a ON a.atom_id = f.atom_id "
        "WHERE f.document_id = :d"), {"d": doc_id})).scalars())


async def _addressee_grants(db: AsyncSession, atom_id: str) -> set[int]:
    return set((await db.execute(text(
        "SELECT granted_to_user_id FROM atom_explicit_grants WHERE atom_id = :a AND origin = 'addressee'"
    ), {"a": atom_id})).scalars())


# --------------------------------------------------------------------- matching
class TestNormalisedExactMatching:
    def test_salutations_case_and_punctuation_fold(self):
        assert da.normalize_name("Frau Dr. ERIKA  Musterfrau") == "erika musterfrau"
        assert da.normalize_name("Musterfrau, Erika") == "musterfrau erika"

    def test_a_user_needs_both_names(self):
        assert da.person_keys("Erika", "Musterfrau") == {"erika musterfrau", "musterfrau erika"}
        assert da.person_keys("Erika", None) == set()
        assert da.person_keys(None, "Musterfrau") == set()

    def test_the_address_after_the_name_is_cut(self):
        assert "erika musterfrau" in da.recipient_candidates("Erika Musterfrau, Musterweg 1")
        assert "erika musterfrau" in da.recipient_candidates("Erika Musterfrau\nMusterweg 1")
        assert da.recipient_candidates("") == set()

    def test_no_fuzzy_guess(self):
        index = {"erika musterfrau": {1}}
        hits = set().union(*(index.get(c, set()) for c in da.recipient_candidates("Erika Musterfra")))
        assert hits == set()

    def test_match_status(self):
        assert da.AddresseeMatch((), True).status == da.AMBIGUOUS
        assert da.AddresseeMatch((3,)).status == da.MATCHED
        assert da.AddresseeMatch().status == da.NO_MATCH


# ---------------------------------------------------------------- the four cases
class TestUniqueMatch:
    async def test_owner_moves_to_the_addressee_and_admins_keep_access(self, db_session, people):
        p = people
        doc = await _ingested_doc(db_session, p["scanner"].id, "strom", ["Frau Erika Musterfrau"])

        outcome = await da.apply_addressee_rule(db_session, doc.id)

        assert outcome.status == da.MATCHED and outcome.moved
        assert outcome.owner_id == p["erika"].id
        atom_owner, kb_owner, kb_id = await _owner_and_kb(db_session, doc.id)
        assert atom_owner == kb_owner == p["erika"].id
        kb = await db_session.get(KnowledgeBase, kb_id)
        assert kb.name == "Eingang"
        assert await _fact_owners(db_session, doc.id) == {p["erika"].id}

        for who in ("erika", "admin", "admin2"):
            assert await _sees_doc(db_session, p[who].id, doc.id), who
            assert await _visible_facts(db_session, p[who].id, doc.id) == 2, who
            assert await _resolver_sees(db_session, p[who].id, doc.atom_id), who
        for who in ("paula", "max", "scanner"):
            assert not await _sees_doc(db_session, p[who].id, doc.id), who
            assert await _visible_facts(db_session, p[who].id, doc.id) == 0, who
            assert not await _resolver_sees(db_session, p[who].id, doc.atom_id), who
        fact_atom = (await db_session.execute(text(
            "SELECT atom_id FROM document_facts WHERE document_id = :d LIMIT 1"), {"d": doc.id})).scalar()
        assert await _resolver_sees(db_session, p["admin2"].id, fact_atom)
        assert not await _resolver_sees(db_session, p["paula"].id, fact_atom)


class TestSeveralAddressees:
    async def test_first_is_owner_the_others_get_a_grant(self, db_session, people):
        p = people
        doc = await _ingested_doc(
            db_session, p["scanner"].id, "steuer", ["Musterfrau, Erika", "Herrn Max Mustermann"],
        )

        outcome = await da.apply_addressee_rule(db_session, doc.id)

        assert outcome.owner_id == p["erika"].id
        assert outcome.grantees == [p["max"].id]
        assert await _addressee_grants(db_session, doc.atom_id) == {p["max"].id}
        for who in ("erika", "max", "admin", "admin2"):
            assert await _sees_doc(db_session, p[who].id, doc.id), who
            assert await _visible_facts(db_session, p[who].id, doc.id) == 3, who
        assert not await _sees_doc(db_session, p["paula"].id, doc.id)
        assert await _visible_facts(db_session, p["paula"].id, doc.id) == 0


class TestNoMatch:
    async def test_the_admin_account_owns_it_and_every_admin_reaches_it(self, db_session, people):
        """An ownerless credential: provisionally the admin account's, and it stays."""
        p = people
        doc = await _admin_doc(db_session, p, "fremd", ["Hans Unbekannt"])

        outcome = await da.apply_addressee_rule(db_session, doc.id)

        assert outcome.status == da.NO_MATCH
        assert outcome.owner_id == p["admin"].id
        assert (await _owner_and_kb(db_session, doc.id))[:2] == (p["admin"].id, p["admin"].id)
        assert await _sees_doc(db_session, p["admin2"].id, doc.id)
        assert await _visible_facts(db_session, p["admin2"].id, doc.id) == 2
        for who in ("paula", "erika", "scanner"):
            assert not await _sees_doc(db_session, p[who].id, doc.id), who

    async def test_no_recipient_fact_at_all_is_no_match(self, db_session, people):
        doc = await _admin_doc(db_session, people, "leer", [])
        outcome = await da.apply_addressee_rule(db_session, doc.id)
        assert outcome.status == da.NO_MATCH and outcome.owner_id == people["admin"].id


class TestAmbiguous:
    async def test_two_people_of_one_name_go_to_the_admin(self, db_session, people):
        p = people
        await _user(db_session, "lena1", p["plain_role"], "Lena", "Gleich")
        await _user(db_session, "lena2", p["plain_role"], "Lena", "Gleich")
        doc = await _admin_doc(db_session, p, "doppelt", ["Lena Gleich", "Erika Musterfrau"])

        outcome = await da.apply_addressee_rule(db_session, doc.id)

        assert outcome.status == da.AMBIGUOUS
        assert outcome.owner_id == p["admin"].id
        assert outcome.grantees == []
        assert not await _sees_doc(db_session, p["erika"].id, doc.id)
        assert await _sees_doc(db_session, p["admin2"].id, doc.id)
        # ... and an admin is asked who it is.
        assert outcome.review_opened
        review = (await db_session.execute(text(
            "SELECT reason, candidate_user_ids, status FROM document_addressee_reviews "
            "WHERE document_id = :d"), {"d": doc.id})).one()
        assert review.reason == "recipient_names_several" and review.status == "pending"
        assert len(review.candidate_user_ids) == 2


# ---------------------------------------------------------- the grant follows the role
class TestAdminGrantFollowsTheRole:
    async def test_a_user_losing_admin_loses_access(self, db_session, people):
        p = people
        doc = await _ingested_doc(db_session, p["scanner"].id, "rolle", ["Erika Musterfrau"])
        await da.apply_addressee_rule(db_session, doc.id)
        assert await _sees_doc(db_session, p["admin2"].id, doc.id)

        await db_session.execute(
            text("UPDATE users SET role_id = :r WHERE id = :u"),
            {"r": p["plain_role"].id, "u": p["admin2"].id},
        )
        await db_session.commit()

        assert not await _sees_doc(db_session, p["admin2"].id, doc.id)
        assert await _visible_facts(db_session, p["admin2"].id, doc.id) == 0
        assert not await _resolver_sees(db_session, p["admin2"].id, doc.atom_id)

    async def test_a_user_gaining_admin_gains_access(self, db_session, people):
        p = people
        doc = await _ingested_doc(db_session, p["scanner"].id, "befoerdert", ["Erika Musterfrau"])
        await da.apply_addressee_rule(db_session, doc.id)
        assert not await _sees_doc(db_session, p["paula"].id, doc.id)
        await db_session.execute(
            text("UPDATE users SET role_id = :r WHERE id = :u"),
            {"r": p["admin"].role_id, "u": p["paula"].id},
        )
        await db_session.commit()
        assert await _sees_doc(db_session, p["paula"].id, doc.id)

    async def test_a_deactivated_admin_does_not_reach_it(self, db_session, people):
        p = people
        doc = await _ingested_doc(db_session, p["scanner"].id, "inaktiv", ["Erika Musterfrau"])
        await da.apply_addressee_rule(db_session, doc.id)
        await db_session.execute(text("UPDATE users SET is_active = false WHERE id = :u"),
                                 {"u": p["admin2"].id})
        await db_session.commit()
        assert not await _sees_doc(db_session, p["admin2"].id, doc.id)


# ------------------------------------------------------------- idempotent, sticky
class TestRerunAndOverrides:
    async def test_a_rerun_changes_nothing(self, db_session, people):
        p = people
        doc = await _ingested_doc(
            db_session, p["scanner"].id, "zweimal", ["Erika Musterfrau", "Max Mustermann"],
        )
        await da.apply_addressee_rule(db_session, doc.id)
        before = (await db_session.execute(text(
            "SELECT (SELECT count(*) FROM atom_explicit_grants), "
            "(SELECT count(*) FROM atom_permission_grants), (SELECT count(*) FROM knowledge_bases), "
            "(SELECT addressee_owner_id FROM documents WHERE id = :d)"), {"d": doc.id})).one()

        again = await da.apply_addressee_rule(db_session, doc.id)

        assert again.status == da.MATCHED and not again.moved and not again.kept_manual
        after = (await db_session.execute(text(
            "SELECT (SELECT count(*) FROM atom_explicit_grants), "
            "(SELECT count(*) FROM atom_permission_grants), (SELECT count(*) FROM knowledge_bases), "
            "(SELECT addressee_owner_id FROM documents WHERE id = :d)"), {"d": doc.id})).one()
        assert tuple(after) == tuple(before)
        assert before[3] == p["erika"].id

    async def test_a_per_fact_override_stays_sticky(self, db_session, people):
        p = people
        doc = await _ingested_doc(db_session, p["scanner"].id, "override", ["Erika Musterfrau"])
        public = await _fact(db_session, doc, "iban_aussteller", "DE00 0000", tier=4)

        await da.apply_addressee_rule(db_session, doc.id)

        row = (await db_session.execute(text(
            "SELECT f.circle_tier, f.tier_overridden, a.owner_user_id, (a.policy->>'tier')::int "
            "FROM document_facts f JOIN atoms a ON a.atom_id = f.atom_id WHERE f.id = :f"
        ), {"f": public.id})).one()
        assert tuple(row) == (4, True, p["erika"].id, 4)
        # A non-overridden fact keeps following the document.
        tiers = set((await db_session.execute(text(
            "SELECT circle_tier FROM document_facts WHERE document_id = :d AND NOT tier_overridden"
        ), {"d": doc.id})).scalars())
        assert tiers == {0}
        # The public fact is visible to anybody, the document is not.
        assert await _visible_facts(db_session, p["paula"].id, doc.id) == 1

    async def test_a_document_moved_by_hand_keeps_its_owner_and_the_grant(self, db_session, people):
        p = people
        doc = await _ingested_doc(
            db_session, p["scanner"].id, "handarbeit", ["Erika Musterfrau", "Max Mustermann"],
        )
        await da.apply_addressee_rule(db_session, doc.id)
        paulas = await get_or_create_owned_kb(db_session, "Archiv", p["paula"].id, description="x")
        await RAGService(db_session).move_documents([doc.id], paulas.id)

        again = await da.apply_addressee_rule(db_session, doc.id)

        assert again.kept_manual and not again.moved
        assert again.owner_id == p["paula"].id
        assert (await _owner_and_kb(db_session, doc.id))[1] == p["paula"].id
        # The co-addressee grant belongs to the document: the move kept it.
        assert p["max"].id in await _addressee_grants(db_session, doc.atom_id)
        assert await _sees_doc(db_session, p["max"].id, doc.id)
        assert await _sees_doc(db_session, p["admin2"].id, doc.id)

    async def test_a_share_revoke_keeps_the_co_addressee_grant(self, db_session, people):
        from services import kb_shares_service as ks

        p = people
        doc = await _ingested_doc(
            db_session, p["scanner"].id, "widerruf", ["Erika Musterfrau", "Max Mustermann"],
        )
        await da.apply_addressee_rule(db_session, doc.id)
        kb_id = (await _owner_and_kb(db_session, doc.id))[2]
        max_id, erika_id = p["max"].id, p["erika"].id
        # The legacy-grant audit does not take it for an un-migrated KB share.
        legacy = await ks.uncovered_legacy_pairs(db_session)
        assert legacy.clean == [] and legacy.suspicious == []
        await ks.share_kb(db_session, kb_id, max_id, "read", granted_by=erika_id)

        await ks.revoke_kb_share(db_session, kb_id, max_id)

        assert await _addressee_grants(db_session, doc.atom_id) == {max_id}
        assert await _sees_doc(db_session, max_id, doc.id)

    async def test_a_grantee_no_longer_named_loses_the_grant(self, db_session, people):
        p = people
        doc = await _ingested_doc(
            db_session, p["scanner"].id, "korrigiert", ["Erika Musterfrau", "Max Mustermann"],
        )
        await da.apply_addressee_rule(db_session, doc.id)
        await db_session.execute(text(
            "DELETE FROM document_facts WHERE document_id = :d AND value = 'Max Mustermann'"
        ), {"d": doc.id})
        await db_session.commit()
        await da.apply_addressee_rule(db_session, doc.id)
        assert await _addressee_grants(db_session, doc.atom_id) == set()
        assert not await _sees_doc(db_session, p["max"].id, doc.id)

    async def test_the_addressee_already_holding_the_file_keeps_it_where_it_is(self, db_session, people):
        p = people
        await _ingested_doc(db_session, p["erika"].id, "kopie", [])
        dup = await _ingested_doc(db_session, p["scanner"].id, "kopie-b", ["Erika Musterfrau"])
        await db_session.execute(text("UPDATE documents SET file_hash = 'h-kopie' WHERE id = :d"),
                                 {"d": dup.id})
        await db_session.commit()

        scanner, erika = p["scanner"].id, p["erika"].id
        dry = await da.apply_addressee_rule(db_session, dup.id, dry_run=True)
        assert dry.reason == "target_duplicate" and not dry.moved and dry.grantees == [erika]

        outcome = await da.apply_addressee_rule(db_session, dup.id)

        assert outcome.reason == "target_duplicate" and not outcome.moved
        assert (await _owner_and_kb(db_session, dup.id))[1] == scanner
        assert await _sees_doc(db_session, p["admin2"].id, dup.id)
        # The addressee reaches THIS document too, through a grant.
        assert await _addressee_grants(db_session, dup.atom_id) == {erika}
        assert await _sees_doc(db_session, erika, dup.id)
        held = (await db_session.execute(text(
            "SELECT addressee_owner_id, addressee_hold FROM documents WHERE id = :d"), {"d": dup.id})).one()
        assert tuple(held) == (scanner, "target_duplicate")

        # A later run does not try the move again (no new inbox, nothing moves).
        kbs = (await db_session.execute(text("SELECT count(*) FROM knowledge_bases"))).scalar()
        again = await da.apply_addressee_rule(db_session, dup.id)
        assert again.reason == "target_duplicate" and not again.moved and not again.kept_manual
        assert (await db_session.execute(text("SELECT count(*) FROM knowledge_bases"))).scalar() == kbs
        assert await _addressee_grants(db_session, dup.atom_id) == {erika}


# ----------------------------------------------------------------- scope + dry run
class TestScope:
    async def test_a_hand_upload_is_left_alone(self, db_session, people):
        doc = await _ingested_doc(db_session, people["paula"].id, "upload", ["Erika Musterfrau"],
                                  source=None)
        outcome = await da.apply_addressee_rule(db_session, doc.id)
        assert outcome.status == da.SKIPPED and outcome.reason == "not_auto_ingested"
        assert (await _owner_and_kb(db_session, doc.id))[0] == people["paula"].id

    async def test_a_mailed_document_is_in_scope(self, db_session, people):
        doc = await _ingested_doc(db_session, people["scanner"].id, "post", ["Erika Musterfrau"],
                                  source=None)
        await db_session.execute(text(
            "INSERT INTO email_ingest_log (mailbox_id, message_id, attachment_sha256, status, "
            "document_id, created_at) VALUES ('box', '<m@example.invalid>', 'ab', 'ingested', :d, now())"
        ), {"d": doc.id})
        await db_session.commit()
        outcome = await da.apply_addressee_rule(db_session, doc.id)
        assert outcome.owner_id == people["erika"].id

    async def test_skips(self, db_session, people):
        assert (await da.apply_addressee_rule(db_session, 987654)).reason == "no_document"
        doc = await _ingested_doc(db_session, people["scanner"].id, "laufend", ["Erika Musterfrau"])
        await db_session.execute(text("UPDATE documents SET status = 'processing' WHERE id = :d"),
                                 {"d": doc.id})
        await db_session.commit()
        assert (await da.apply_addressee_rule(db_session, doc.id)).reason == "not_completed"

    async def test_dry_run_writes_nothing(self, db_session, people):
        doc = await _ingested_doc(db_session, people["scanner"].id, "probe", ["Erika Musterfrau"])
        outcome = await da.apply_addressee_rule(db_session, doc.id, dry_run=True)
        assert outcome.owner_id == people["erika"].id and outcome.moved
        assert (await _owner_and_kb(db_session, doc.id))[0] == people["scanner"].id
        assert (await db_session.execute(text("SELECT count(*) FROM atom_permission_grants"))).scalar() == 0


class TestBackfill:
    async def test_counts_then_commit_then_converges(self, db_session, people):
        p = people
        await _ingested_doc(db_session, p["scanner"].id, "b1", ["Erika Musterfrau"])
        await _admin_doc(db_session, p, "b2", ["Hans Unbekannt"])
        await _ingested_doc(db_session, p["scanner"].id, "b3", ["Max Mustermann", "Erika Musterfrau"])
        await _ingested_doc(db_session, p["paula"].id, "b4", ["Erika Musterfrau"], source=None)

        # The ids before a run: a dry run ends the session's transaction.
        erika, admin, max_ = p["erika"].id, p["admin"].id, p["max"].id

        dry = await da.backfill_addressee_ownership(db_session, commit=False)
        assert dry.documents == 3
        assert dry.by_status == {da.MATCHED: 2, da.NO_MATCH: 1}
        assert dry.by_owner == {erika: 1, admin: 1, max_: 1}
        assert dry.moved == 2 and dry.grants == 1
        assert (await db_session.execute(text("SELECT count(*) FROM atom_permission_grants"))).scalar() == 0

        done = await da.backfill_addressee_ownership(db_session, commit=True)
        assert done.by_owner == dry.by_owner and done.moved == 2
        assert (await db_session.execute(text("SELECT count(*) FROM atom_permission_grants"))).scalar() == 3

        again = await da.backfill_addressee_ownership(db_session, commit=True, limit=10)
        assert again.moved == 0 and again.kept_manual == 0

    async def test_a_failing_document_is_counted_and_skipped(self, db_session, people, monkeypatch):
        await _ingested_doc(db_session, people["scanner"].id, "kaputt", ["Erika Musterfrau"])
        monkeypatch.setattr(da, "apply_addressee_rule", AsyncMock(side_effect=RuntimeError("x")))
        totals = await da.backfill_addressee_ownership(db_session, commit=True)
        assert totals.failed == 1 and totals.documents == 0


# --------------------------------------------------------------------- the hook
class TestHook:
    async def test_flag_off_changes_nothing(self, db_session, people, own_session_to_test_db, monkeypatch):
        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", False)
        doc = await _ingested_doc(db_session, people["scanner"].id, "dunkel", ["Erika Musterfrau"])
        await da.addressee_post_document_ingest_hook(chunks=[], document_id=doc.id)
        assert (await _owner_and_kb(db_session, doc.id))[0] == people["scanner"].id

    async def test_flag_on_applies_the_rule(self, db_session, people, own_session_to_test_db, monkeypatch):
        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", True)
        erika = people["erika"].id
        doc = await _ingested_doc(db_session, people["scanner"].id, "hell", ["Erika Musterfrau"])
        doc_id = doc.id
        await da.addressee_post_document_ingest_hook(chunks=[], document_id=doc_id)
        await db_session.rollback()  # the hook wrote on its own session
        assert (await _owner_and_kb(db_session, doc_id))[0] == erika

    async def test_a_failure_is_swallowed(self, db_session, people, own_session_to_test_db, monkeypatch):
        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", True)
        monkeypatch.setattr(da, "apply_addressee_rule", AsyncMock(side_effect=RuntimeError("x")))
        await da.addressee_post_document_ingest_hook(chunks=[], document_id=1)

    def test_everything_derived_runs_after_the_rule_and_flag_off_keeps_the_old_order(self, monkeypatch):
        """The order IS the guarantee that the graph and the contact points are
        derived under the owner the rule decided: run_hooks runs the hooks
        sequentially in registration order."""
        from services import document_ingest_hooks as h
        from utils import hooks

        monkeypatch.setattr(hooks, "_hooks", defaultdict(list))
        for flag, value in (
            ("knowledge_graph_enabled", True), ("schicht_a_extraction_enabled", True),
            ("ingest_addressee_ownership_enabled", True), ("folder_ingest_to_paperless", True),
            ("email_ingest_to_paperless", False), ("folder_ingest_simba_enabled", False),
        ):
            monkeypatch.setattr(h.settings, flag, value)
        h.register_document_ingest_hooks()
        names = [fn.__name__ for fn in hooks._hooks["post_document_ingest"]]
        assert names == [
            "schicht_a_post_document_ingest_hook", "addressee_post_document_ingest_hook",
            "kg_post_document_ingest_hook", "contact_points_post_document_ingest_hook",
            "paperless_filing_post_ingest_hook",
        ]

        monkeypatch.setattr(hooks, "_hooks", defaultdict(list))
        monkeypatch.setattr(h.settings, "ingest_addressee_ownership_enabled", False)
        h.register_document_ingest_hooks()
        names = [fn.__name__ for fn in hooks._hooks.get("post_document_ingest", [])]
        assert names == [
            "kg_post_document_ingest_hook", "schicht_a_post_document_ingest_hook",
            "paperless_filing_post_ingest_hook",
        ]


# ------------------------------------------------ fail closed: credential without owner
class TestNoOwnerWithAuthOnIsRefused:
    async def test_resolver(self, db_session, people, monkeypatch):
        from services.ingest_common import NO_OWNER, NoOwnerError, UnknownOwnerError, resolve_ingest_owner

        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", False)
        with pytest.raises(NoOwnerError) as err:
            await resolve_ingest_owner(db_session, "  ")
        assert err.value.detail == NO_OWNER == "no_owner"
        assert isinstance(err.value, UnknownOwnerError)
        assert await resolve_ingest_owner(db_session, "erika") == people["erika"].id
        monkeypatch.setattr(settings, "auth_enabled", False)
        assert await resolve_ingest_owner(db_session, "") is None

    async def test_flag_on_no_admin_account_is_refused(self, db_session, people, monkeypatch):
        from services.ingest_common import NoOwnerError, resolve_ingest_owner

        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", True)
        plain = people["plain_role"].id
        assert await resolve_ingest_owner(db_session, "") == people["admin"].id
        await db_session.execute(
            text("UPDATE users SET role_id = :r WHERE id IN (:a, :b)"),
            {"r": plain, "a": people["admin"].id, "b": people["admin2"].id},
        )
        await db_session.commit()
        with pytest.raises(NoOwnerError):
            await resolve_ingest_owner(db_session, "")
        # An explicitly configured owner still wins.
        assert await resolve_ingest_owner(db_session, "erika") == people["erika"].id

    async def test_flag_on_mailbox_without_owner_files_under_the_admin_account(
        self, db_session, people, monkeypatch,
    ):
        import services.email_ingest as svc
        from services.folder_ingest import IngestResult, IngestStatus

        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", True)
        monkeypatch.setattr(svc.settings, "email_ingest_mailboxes_json", json.dumps([
            {"id": "box-c", "owner": "", "tier": 0, "kb": "Eingang"},
        ]))
        spy = AsyncMock(return_value=IngestResult(IngestStatus.INGESTED, document_id=None, detail="enqueued"))
        monkeypatch.setattr(svc, "ingest_document", spy)
        result = await svc.ingest_email_document(
            b"%PDF-1.4 mail", db=db_session, mailbox_id="box-c",
            message_id="<m-3@example.invalid>", filename="brief.pdf",
        )
        assert result.status is svc.IngestStatus.INGESTED
        kwargs = spy.await_args.kwargs
        assert kwargs["owner_user_id"] == people["admin"].id
        assert kwargs["grant_admins"] is True

    async def test_flag_on_folder_push_without_owner_is_provisionally_the_admins_then_rehomed(
        self, db_session, people, own_session_to_test_db, monkeypatch,
    ):
        from api.routes import folder_ingest as route
        from services import folder_ingest as bridge

        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", True)
        enqueued = []

        class _Queue:
            def __init__(self, **_kw):
                pass

            async def enqueue(self, task):
                enqueued.append(task)

        monkeypatch.setattr(bridge, "DocumentTaskQueue", _Queue)
        monkeypatch.setattr(bridge, "get_redis", lambda: None)
        ids = {k: people[k].id for k in ("admin", "admin2", "erika", "paula")}

        resp = await self._push(db_session, route, monkeypatch, b"%PDF-1.4 provisional")

        assert resp.json()["status"] == "ingested", resp.json()
        doc_id = resp.json()["document_id"]
        assert enqueued and enqueued[0]["user_id"] == ids["admin"]
        atom_owner, kb_owner, _ = await _owner_and_kb(db_session, doc_id)
        assert atom_owner == kb_owner == ids["admin"]
        # The provisional window: every admin already reaches it, nobody else.
        await db_session.execute(text(
            "INSERT INTO document_chunks (document_id, content, chunk_index, circle_tier) "
            "VALUES (:d, 'x', 0, 0)"), {"d": doc_id})
        await db_session.commit()
        assert await _sees_doc(db_session, ids["admin2"], doc_id)
        assert not await _sees_doc(db_session, ids["paula"], doc_id)

        # The worker completes it, Schicht A stores the recipient, the hook re-homes.
        doc = await db_session.get(Document, doc_id)
        doc.status = "completed"
        await db_session.commit()
        await _fact(db_session, doc, "empfaenger", "Erika Musterfrau")
        await da.addressee_post_document_ingest_hook(chunks=[], document_id=doc_id)
        await db_session.rollback()
        assert (await _owner_and_kb(db_session, doc_id))[:2] == (ids["erika"], ids["erika"])
        assert await _sees_doc(db_session, ids["admin2"], doc_id)

    async def _push(self, db_session, route, monkeypatch, payload: bytes):
        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient
        from slowapi.errors import RateLimitExceeded

        from services import ingest_credentials as ic
        from services.api_rate_limiter import limiter, rate_limit_exceeded_handler
        from services.database import get_db

        monkeypatch.setattr(ic.settings, "ingest_credentials_enabled", True, raising=False)
        monkeypatch.setattr(route.settings, "folder_ingest_enabled", True, raising=False)
        monkeypatch.setattr(route.settings, "folder_ingest_target_user", "", raising=False)
        monkeypatch.setattr(route.settings, "folder_ingest_to_paperless", False, raising=False)
        monkeypatch.setattr(route, "_worker_is_alive", AsyncMock(return_value=True))
        app = FastAPI()
        app.state.limiter = limiter
        app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)
        app.include_router(route.router, prefix="/api/folder-ingest")

        async def _db():
            yield db_session

        app.dependency_overrides[get_db] = _db
        token = await ic.mint_credential(
            db_session, client_id="scanner", label="Scanner", route=ic.ROUTE_FOLDER,
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            return await client.post(
                "/api/folder-ingest/document", headers={"Authorization": f"Bearer {token}"},
                files={"file": ("scan.pdf", payload, "application/pdf")},
                data={"metadata": json.dumps({"filename": "scan.pdf"})},
            )

    async def test_folder_push_without_owner_creates_nothing(self, db_session, people, monkeypatch):
        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient
        from slowapi.errors import RateLimitExceeded

        from api.routes import folder_ingest as route
        from services import ingest_credentials as ic
        from services.api_rate_limiter import limiter, rate_limit_exceeded_handler
        from services.database import get_db

        monkeypatch.setattr(ic.settings, "ingest_credentials_enabled", True, raising=False)
        monkeypatch.setattr(route.settings, "folder_ingest_enabled", True, raising=False)
        monkeypatch.setattr(route.settings, "folder_ingest_target_user", "", raising=False)
        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", False)  # the rule is off
        monkeypatch.setattr(route, "_worker_is_alive", AsyncMock(return_value=True))
        app = FastAPI()
        app.state.limiter = limiter
        app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)
        app.include_router(route.router, prefix="/api/folder-ingest")

        async def _db():
            yield db_session

        app.dependency_overrides[get_db] = _db
        token = await ic.mint_credential(
            db_session, client_id="scanner", label="Scanner", route=ic.ROUTE_FOLDER,
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            resp = await client.post(
                "/api/folder-ingest/document", headers={"Authorization": f"Bearer {token}"},
                files={"file": ("scan.pdf", b"%PDF-1.4 no owner", "application/pdf")},
                data={"metadata": json.dumps({"filename": "scan.pdf"})},
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "failed" and resp.json()["detail"] == "no_owner"
        for model in (KnowledgeBase, Document, Atom):
            assert (await db_session.execute(select(func.count()).select_from(model))).scalar_one() == 0

    async def test_mailbox_without_owner_is_refused(self, db_session, people, monkeypatch):
        import services.email_ingest as svc

        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", False)  # the rule is off
        monkeypatch.setattr(svc.settings, "email_ingest_mailboxes_json", json.dumps([
            {"id": "box-b", "owner": "", "tier": 0, "kb": "Eingang"},
        ]))
        spy = AsyncMock()
        monkeypatch.setattr(svc, "ingest_document", spy)
        result = await svc.ingest_email_document(
            b"%PDF-1.4 mail", db=db_session, mailbox_id="box-b",
            message_id="<m-2@example.invalid>", filename="brief.pdf",
        )
        assert result.status is svc.IngestStatus.FAILED and result.detail == "no_owner"
        spy.assert_not_awaited()


# ------------------------------------------------------------ the CLI + registration
def _load_script():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "bin" / "backfill_document_addressee_ownership.py"
    spec = importlib.util.spec_from_file_location("_backfill_addressee_under_test", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class TestBackfillScript:
    async def test_dry_run_prints_counts_only(self, db_session, people, own_session_to_test_db,
                                              caplog, monkeypatch):
        script = _load_script()
        monkeypatch.setattr(script, "AsyncSessionLocal", own_session_to_test_db)
        await _ingested_doc(db_session, people["scanner"].id, "cli", ["Erika Musterfrau"])
        caplog.set_level("INFO", logger="backfill_document_addressee_ownership")

        assert await script._run(commit=False, limit=None) == 0

        out = caplog.text
        assert "DRY-RUN" in out and "'matched': 1" in out
        assert "Erika" not in out and "Musterfrau" not in out, "a name reached the output"
        assert (await db_session.execute(text("SELECT count(*) FROM atom_permission_grants"))).scalar() == 0

    def test_main_requires_a_mode_and_passes_it_on(self, monkeypatch):
        script = _load_script()
        seen = {}

        async def _fake(*, commit, limit):
            seen.update(commit=commit, limit=limit)
            return 0

        monkeypatch.setattr(script, "_run", _fake)
        monkeypatch.setattr("sys.argv", ["x", "--commit", "--limit", "5"])
        assert script.main() == 0
        assert seen == {"commit": True, "limit": 5}
        monkeypatch.setattr("sys.argv", ["x"])
        with pytest.raises(SystemExit):
            script.main()


def test_a_broken_import_does_not_stop_the_other_hooks(monkeypatch):
    import sys

    from services import document_ingest_hooks as h
    from utils import hooks

    monkeypatch.setattr(hooks, "_hooks", defaultdict(list))
    monkeypatch.setitem(sys.modules, "services.document_addressee", None)
    for flag, value in (
        ("knowledge_graph_enabled", False), ("schicht_a_extraction_enabled", True),
        ("ingest_addressee_ownership_enabled", True), ("folder_ingest_to_paperless", False),
        ("email_ingest_to_paperless", False), ("folder_ingest_simba_enabled", False),
    ):
        monkeypatch.setattr(h.settings, flag, value)
    h.register_document_ingest_hooks()
    names = [fn.__name__ for fn in hooks._hooks["post_document_ingest"]]
    assert names == ["schicht_a_post_document_ingest_hook", "contact_points_post_document_ingest_hook"]


# ------------------------------------------------------------------ aliases
async def _set_aliases(db: AsyncSession, user: User, aliases: list[str]) -> None:
    await db.execute(text("UPDATE users SET addressee_aliases = CAST(:a AS jsonb) WHERE id = :u"),
                     {"a": json.dumps(aliases), "u": user.id})
    await db.commit()


async def _review(db: AsyncSession, doc_id: int):
    return (await db.execute(text(
        "SELECT id, reason, candidate_user_ids, status, resolved_user_id, resolved_by "
        "FROM document_addressee_reviews WHERE document_id = :d"), {"d": doc_id})).first()


class TestAliases:
    def test_an_alias_needs_two_words(self):
        assert da.alias_key("Familie  Musterfrau") == "familie musterfrau"
        assert da.alias_key("Musterfrau") == ""
        assert da.alias_key("  ") == "" and da.alias_key(None) == ""

    def test_one_line_naming_two_people_yields_both(self):
        candidates = da.recipient_candidates("Erika Musterfrau und Max Mustermann, Musterweg 1")
        assert {"erika musterfrau", "max mustermann"} <= candidates
        assert {"erika musterfrau", "max mustermann"} <= da.recipient_candidates("Erika Musterfrau & Max Mustermann")

    async def test_an_alias_reaches_the_person(self, db_session, people):
        p = people
        await _set_aliases(db_session, p["erika"], ["Familie Musterfrau", "Erika Beispiel-Muster"])
        doc = await _ingested_doc(db_session, p["scanner"].id, "familie", ["Familie Musterfrau"])
        outcome = await da.apply_addressee_rule(db_session, doc.id)
        assert outcome.status == da.MATCHED and outcome.owner_id == p["erika"].id
        doc2 = await _ingested_doc(db_session, p["scanner"].id, "heirat", ["Frau Erika Beispiel-Muster"])
        assert (await da.apply_addressee_rule(db_session, doc2.id)).owner_id == p["erika"].id

    async def test_familie_is_never_inferred_from_the_surname(self, db_session, people):
        doc = await _admin_doc(db_session, people, "kein-alias", ["Familie Musterfrau"])
        outcome = await da.apply_addressee_rule(db_session, doc.id)
        assert outcome.status == da.NO_MATCH and outcome.owner_id == people["admin"].id

    async def test_a_weak_alias_in_the_database_is_ignored(self, db_session, people):
        await _set_aliases(db_session, people["erika"], ["Musterfrau", 7])
        index = await da.load_person_index(db_session)
        assert "musterfrau" not in index.aliases and index.aliases == {}

    async def test_an_alias_two_people_claim_is_ambiguous(self, db_session, people):
        p = people
        await _set_aliases(db_session, p["erika"], ["Familie Muster"])
        await _set_aliases(db_session, p["max"], ["Familie Muster"])
        erika, maxi, admin = p["erika"].id, p["max"].id, p["admin"].id
        doc = await _admin_doc(db_session, p, "geteilt", ["Familie Muster"])

        outcome = await da.apply_addressee_rule(db_session, doc.id)

        assert outcome.status == da.AMBIGUOUS and outcome.owner_id == admin
        review = await _review(db_session, doc.id)
        assert review.reason == "alias_claimed_by_several"
        assert sorted(review.candidate_user_ids) == sorted([erika, maxi])

    async def test_an_alias_equal_to_another_persons_name_is_ambiguous(self, db_session, people):
        p = people
        await _set_aliases(db_session, p["max"], ["Erika Musterfrau"])
        doc = await _ingested_doc(db_session, p["scanner"].id, "verwechselt", ["Erika Musterfrau"])
        outcome = await da.apply_addressee_rule(db_session, doc.id)
        assert outcome.status == da.AMBIGUOUS
        assert (await _review(db_session, doc.id)).reason == "alias_claimed_by_several"

    async def test_a_line_naming_two_people_is_ambiguous(self, db_session, people):
        p = people
        doc = await _admin_doc(db_session, p, "beide", ["Erika Musterfrau und Max Mustermann"])
        outcome = await da.apply_addressee_rule(db_session, doc.id)
        assert outcome.status == da.AMBIGUOUS and outcome.owner_id == p["admin"].id
        assert (await _review(db_session, doc.id)).reason == "recipient_names_several"


class TestAliasEditing:
    def test_the_request_validates_and_dedupes(self):
        from pydantic import ValidationError

        from api.routes.users import UpdateUserRequest

        req = UpdateUserRequest(addressee_aliases=[" Familie Muster ", "", "familie  muster", "Erika B-M"])
        assert req.addressee_aliases == ["Familie Muster", "Erika B-M"]
        assert UpdateUserRequest().addressee_aliases is None
        with pytest.raises(ValidationError, match="alias_needs_two_words"):
            UpdateUserRequest(addressee_aliases=["Muster"])
        with pytest.raises(ValidationError, match="alias_too_long"):
            UpdateUserRequest(addressee_aliases=["Erika " + "x" * 100])
        with pytest.raises(ValidationError):
            UpdateUserRequest(addressee_aliases=[f"Name {i}x" for i in range(21)])

    async def test_an_admin_stores_and_clears_them(self, db_session, people):
        from api.routes.users import UpdateUserRequest, update_user

        p = people
        admin = await db_session.get(User, p["admin"].id)
        resp = await update_user(
            p["erika"].id, UpdateUserRequest(addressee_aliases=["Familie Musterfrau"]),
            db=db_session, current_user=admin,
        )
        assert resp.addressee_aliases == ["Familie Musterfrau"]
        stored = (await db_session.execute(text(
            "SELECT addressee_aliases FROM users WHERE id = :u"), {"u": p["erika"].id})).scalar()
        assert stored == ["Familie Musterfrau"]
        # Not sent = unchanged; [] = cleared.
        resp = await update_user(p["erika"].id, UpdateUserRequest(first_name="Erika"),
                                 db=db_session, current_user=admin)
        assert resp.addressee_aliases == ["Familie Musterfrau"]
        resp = await update_user(p["erika"].id, UpdateUserRequest(addressee_aliases=[]),
                                 db=db_session, current_user=admin)
        assert resp.addressee_aliases == []


# ------------------------------------------------------------------ reviews
@pytest.fixture
def quiet_derivation(monkeypatch):
    """No KG run and no contact points: a resolution's re-derivation is a no-op
    unless a test switches one on."""
    monkeypatch.setattr(settings, "knowledge_graph_enabled", False)
    monkeypatch.setattr(settings, "contact_points_enabled", False)


async def _ambiguous_doc(db: AsyncSession, people, label: str, owner_id: int | None = None):
    lena1 = await _user(db, f"{label}-1", people["plain_role"], "Lena", "Gleich")
    lena2 = await _user(db, f"{label}-2", people["plain_role"], "Lena", "Gleich")
    doc = await _ingested_doc(db, owner_id or people["admin"].id, label, ["Lena Gleich"])
    await da.apply_addressee_rule(db, doc.id)
    review = await _review(db, doc.id)
    return doc, review.id, lena1.id, lena2.id


class TestReview:
    async def test_resolving_rehomes_and_a_rerun_follows_the_decision(
        self, db_session, people, own_session_to_test_db, quiet_derivation,
    ):
        p = people
        admin, admin2 = p["admin"].id, p["admin2"].id
        doc, rid, lena1, lena2 = await _ambiguous_doc(db_session, p, "wer")
        doc_id = doc.id
        assert (await _owner_and_kb(db_session, doc_id))[0] == admin

        outcome = await da.resolve_review(db_session, rid, user_id=lena2, resolved_by=admin)

        assert outcome.moved and outcome.owner_id == lena2 and outcome.status == da.MATCHED
        assert outcome.rederived
        assert (await _owner_and_kb(db_session, doc_id))[:2] == (lena2, lena2)
        assert await _sees_doc(db_session, lena2, doc_id)
        assert await _sees_doc(db_session, admin2, doc_id)
        assert not await _sees_doc(db_session, lena1, doc_id)
        review = await _review(db_session, doc_id)
        assert (review.status, review.resolved_user_id, review.resolved_by) == ("resolved", lena2, admin)

        again = await da.apply_addressee_rule(db_session, doc_id)
        assert again.status == da.MATCHED and not again.moved and again.owner_id == lena2
        assert not again.review_opened

        with pytest.raises(da.ReviewError) as err:
            await da.resolve_review(db_session, rid, user_id=lena1, resolved_by=admin)
        assert err.value.code == "not_pending"

    async def test_refusals(self, db_session, people, quiet_derivation):
        p = people
        doc, rid, _l1, _l2 = await _ambiguous_doc(db_session, p, "nein")
        doc_id, erika = doc.id, p["erika"].id
        device = await _user(db_session, "geraet", p["plain_role"], "Kueche", "Geraet", is_device_account=True)
        device_id = device.id
        with pytest.raises(da.ReviewError) as err:
            await da.resolve_review(db_session, 987654, user_id=erika, resolved_by=None)
        assert err.value.code == "not_found"
        with pytest.raises(da.ReviewError) as err:
            await da.resolve_review(db_session, rid, user_id=device_id, resolved_by=None)
        assert err.value.code == "unknown_user"
        assert (await _review(db_session, doc_id)).status == "pending"

    async def test_the_list_names_document_and_candidates(self, db_session, people, quiet_derivation):
        p = people
        doc, rid, lena1, lena2 = await _ambiguous_doc(db_session, p, "liste")
        rows = await da.list_pending_reviews(db_session)
        assert len(rows) == 1
        row = rows[0]
        assert (row["id"], row["document_id"], row["reason"]) == (rid, doc.id, "recipient_names_several")
        assert row["document_name"] == "liste.pdf"
        assert sorted(c["id"] for c in row["candidates"]) == sorted([lena1, lena2])
        assert {c["name"] for c in row["candidates"]} == {"Lena Gleich"}

    async def test_a_document_placed_by_hand_gets_no_review(self, db_session, people):
        p = people
        await _user(db_session, "hand-1", p["plain_role"], "Lena", "Gleich")
        await _user(db_session, "hand-2", p["plain_role"], "Lena", "Gleich")
        doc = await _ingested_doc(db_session, p["scanner"].id, "von-hand", ["Erika Musterfrau"])
        await da.apply_addressee_rule(db_session, doc.id)
        paulas = await get_or_create_owned_kb(db_session, "Archiv", p["paula"].id, description="x")
        await RAGService(db_session).move_documents([doc.id], paulas.id)
        await db_session.execute(text(
            "UPDATE document_facts SET value = 'Lena Gleich' WHERE document_id = :d AND value = 'Erika Musterfrau'"
        ), {"d": doc.id})
        await db_session.commit()

        again = await da.apply_addressee_rule(db_session, doc.id)

        assert again.status == da.AMBIGUOUS and again.kept_manual and not again.review_opened
        assert await _review(db_session, doc.id) is None

    async def test_a_rerun_does_not_open_a_second_review(self, db_session, people):
        doc, _rid, _l1, _l2 = await _ambiguous_doc(db_session, people, "einmal")
        again = await da.apply_addressee_rule(db_session, doc.id)
        assert again.status == da.AMBIGUOUS and not again.review_opened
        assert (await db_session.execute(text(
            "SELECT count(*) FROM document_addressee_reviews"))).scalar() == 1


class TestReviewRoutes:
    async def _client(self, db_session, user_id: int | None):
        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient

        from api.routes import addressee_reviews as route
        from services.auth_service import get_optional_user
        from services.database import get_db

        app = FastAPI()
        app.include_router(route.router, prefix="/api")

        async def _db():
            yield db_session

        async def _user():
            # Loaded per request, like the real dependency: a request that
            # rolls back must not leave the next one an expired object.
            return None if user_id is None else await self._user_with_role(db_session, user_id)

        app.dependency_overrides[get_db] = _db
        app.dependency_overrides[get_optional_user] = _user
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")

    async def _user_with_role(self, db_session, user_id: int) -> User:
        from sqlalchemy.orm import selectinload

        return (await db_session.execute(
            select(User).options(selectinload(User.role)).where(User.id == user_id))).scalar_one()

    async def test_admin_lists_and_resolves(self, db_session, people, own_session_to_test_db,
                                            quiet_derivation, monkeypatch):
        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", True)
        doc, rid, lena1, lena2 = await _ambiguous_doc(db_session, people, "route")
        doc_id = doc.id
        async with await self._client(db_session, people["admin2"].id) as client:
            listed = await client.get("/api/addressee-reviews")
            assert listed.status_code == 200
            assert [r["id"] for r in listed.json()["reviews"]] == [rid]
            bad = await client.post(f"/api/addressee-reviews/{rid}/resolve", json={"user_id": 987654})
            assert bad.status_code == 422 and bad.json()["detail"] == "unknown_user"
            done = await client.post(f"/api/addressee-reviews/{rid}/resolve", json={"user_id": lena1})
            assert done.status_code == 200
            assert done.json() == {"document_id": doc_id, "owner_id": lena1, "moved": True, "reason": None}
            twice = await client.post(f"/api/addressee-reviews/{rid}/resolve", json={"user_id": lena2})
            assert twice.status_code == 409
            missing = await client.post("/api/addressee-reviews/987654/resolve", json={"user_id": lena2})
            assert missing.status_code == 404
            assert (await client.get("/api/addressee-reviews")).json()["reviews"] == []

    async def test_a_non_admin_sees_nothing_and_cannot_resolve(self, db_session, people, monkeypatch):
        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", True)
        _doc, rid, lena1, _l2 = await _ambiguous_doc(db_session, people, "fremd-route")
        doc_id = _doc.id
        async with await self._client(db_session, people["paula"].id) as client:
            assert (await client.get("/api/addressee-reviews")).json() == {"reviews": []}
            resp = await client.post(f"/api/addressee-reviews/{rid}/resolve", json={"user_id": lena1})
            assert resp.status_code == 404
        async with await self._client(db_session, None) as client:
            assert (await client.get("/api/addressee-reviews")).status_code == 401
            resp = await client.post(f"/api/addressee-reviews/{rid}/resolve", json={"user_id": lena1})
            assert resp.status_code == 401
        assert (await _review(db_session, doc_id)).status == "pending"

    async def test_flag_off_is_404_and_auth_off_may_review(self, db_session, people, monkeypatch):
        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", False)
        async with await self._client(db_session, None) as client:
            assert (await client.get("/api/addressee-reviews")).status_code == 404
            assert (await client.post("/api/addressee-reviews/1/resolve", json={"user_id": 1})).status_code == 404
        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", True)
        monkeypatch.setattr(settings, "auth_enabled", False)
        await _ambiguous_doc(db_session, people, "ohne-auth")
        async with await self._client(db_session, None) as client:
            assert len((await client.get("/api/addressee-reviews")).json()["reviews"]) == 1

    def test_the_feature_flag_is_exposed(self):
        from api.routes.config import FeatureFlags

        assert "ingest_addressee_ownership_enabled" in FeatureFlags.model_fields


# ------------------------------------------- derived data follows the owner
LETTERHEAD = (
    "Stadtwerke Beispielstadt\nHauptstrasse 1\n12345 Beispielstadt\n"
    "Telefon: 030 1234567\nTelefax 030 1234568\n"
)


async def _org(db: AsyncSession, owner_id: int) -> int:
    return (await db.execute(text(
        "INSERT INTO kg_entities (user_id, name, entity_type, is_active, circle_tier, mention_count) "
        "VALUES (:u, 'Stadtwerke Beispielstadt', 'organization', true, 0, 1) RETURNING id"
    ), {"u": owner_id})).scalar()


class TestDerivedDataFollows:
    async def test_the_kg_waits_for_a_pending_review(self, db_session, people, own_session_to_test_db,
                                                     monkeypatch):
        from services import knowledge_graph_service as kgs

        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", True)
        doc, _rid, _l1, _l2 = await _ambiguous_doc(db_session, people, "warten")
        doc_id, admin = doc.id, people["admin"].id
        extract = AsyncMock()
        monkeypatch.setattr(kgs.KnowledgeGraphService, "extract_from_chunks", extract)
        monkeypatch.setattr(kgs, "_reconcile_document_edges", AsyncMock())

        await kgs.kg_post_document_ingest_hook(["Inhalt"], document_id=doc_id)
        extract.assert_not_awaited()

        # Flag off: the historical behaviour, extraction under the document's owner.
        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", False)
        await kgs.kg_post_document_ingest_hook(["Inhalt"], document_id=doc_id)
        assert extract.await_args.kwargs["user_id"] == admin

    async def test_a_resolution_derives_the_graph_under_the_new_owner(
        self, db_session, people, own_session_to_test_db, monkeypatch,
    ):
        from services import knowledge_graph_service as kgs

        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", True)
        monkeypatch.setattr(settings, "knowledge_graph_enabled", True)
        monkeypatch.setattr(settings, "contact_points_enabled", False)
        doc, rid, _l1, lena2 = await _ambiguous_doc(db_session, people, "ableiten")
        doc_id = doc.id
        extract = AsyncMock()
        monkeypatch.setattr(kgs.KnowledgeGraphService, "extract_from_chunks", extract)
        monkeypatch.setattr(kgs, "_reconcile_document_edges", AsyncMock())

        outcome = await da.resolve_review(db_session, rid, user_id=lena2, resolved_by=None)

        assert outcome.rederived
        extract.assert_awaited_once()
        assert extract.await_args.args[0] == ["Inhalt ableiten"]
        assert extract.await_args.kwargs["user_id"] == lena2
        assert extract.await_args.kwargs["source_ref"] == f"doc:{doc_id}"

    async def test_the_documents_contact_points_follow_it(
        self, db_session, people, own_session_to_test_db, monkeypatch,
    ):
        from services import knowledge_graph_service as kgs
        from services.document_contact_points import sync_document_contact_points

        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", True)
        monkeypatch.setattr(settings, "knowledge_graph_enabled", True)
        monkeypatch.setattr(settings, "contact_points_enabled", True)
        monkeypatch.setattr(settings, "contact_points_from_documents_enabled", True)
        monkeypatch.setattr(settings, "contact_points_default_region", "DE")
        monkeypatch.setattr(kgs.KnowledgeGraphService, "extract_from_chunks", AsyncMock())
        monkeypatch.setattr(kgs, "_reconcile_document_edges", AsyncMock())
        admin = people["admin"].id
        doc, rid, _l1, lena2 = await _ambiguous_doc(db_session, people, "nummern")
        doc_id = doc.id
        await db_session.execute(text("UPDATE document_chunks SET content = :c WHERE document_id = :d"),
                                 {"c": LETTERHEAD, "d": doc_id})
        admin_org, lena_org = await _org(db_session, admin), await _org(db_session, lena2)
        await db_session.commit()
        # Derived while the admin account held it.
        stored = await sync_document_contact_points(db_session, doc_id, LETTERHEAD)
        assert stored.stored == 2

        await da.resolve_review(db_session, rid, user_id=lena2, resolved_by=admin)

        await db_session.rollback()
        rows = (await db_session.execute(text(
            "SELECT entity_id, user_id FROM kg_entity_contact_points WHERE document_id = :d "
            "AND valid_to IS NULL"), {"d": doc_id})).all()
        assert {(r.entity_id, r.user_id) for r in rows} == {(lena_org, lena2)}
        assert len(rows) == 2
        assert not (await db_session.execute(text(
            "SELECT 1 FROM kg_entity_contact_points WHERE entity_id = :e"), {"e": admin_org})).first()

    async def test_the_backfill_rederives_what_it_moved(self, db_session, people, monkeypatch):
        await _ingested_doc(db_session, people["scanner"].id, "nach1", ["Erika Musterfrau"])
        await _ingested_doc(db_session, people["erika"].id, "bleibt", ["Erika Musterfrau"])
        rederive = AsyncMock(return_value=True)
        monkeypatch.setattr(da, "rederive_document", rederive)

        dry = await da.backfill_addressee_ownership(db_session, commit=False)
        assert dry.rederived == 0
        rederive.assert_not_awaited()

        done = await da.backfill_addressee_ownership(db_session, commit=True)
        assert done.moved == 1 and done.rederived == 1
        assert rederive.await_count == 1

    async def test_a_failed_rederivation_is_logged_and_the_move_stands(
        self, db_session, people, own_session_to_test_db, monkeypatch,
    ):
        import services.rag_service as rag

        monkeypatch.setattr(rag, "stored_kg_chunks", AsyncMock(side_effect=RuntimeError("boom")))
        doc = await _ingested_doc(db_session, people["scanner"].id, "kippt", ["Erika Musterfrau"])
        erika, doc_id = people["erika"].id, doc.id
        outcome = await da.apply_addressee_rule(db_session, doc_id, rederive=True)
        assert outcome.moved and not outcome.rederived
        assert (await _owner_and_kb(db_session, doc_id))[0] == erika

    async def test_the_contact_point_hook(self, monkeypatch):
        import services.document_contact_points as dcp

        spy = AsyncMock()
        monkeypatch.setattr(dcp, "contact_points_post_extraction", spy)
        await dcp.contact_points_post_document_ingest_hook(document_id=None, field_text="x")
        await dcp.contact_points_post_document_ingest_hook(document_id=4, field_text="  ")
        spy.assert_not_awaited()
        await dcp.contact_points_post_document_ingest_hook(document_id=4, field_text=LETTERHEAD)
        spy.assert_awaited_once_with(4, LETTERHEAD)

    @pytest.mark.parametrize("rule_on", [True, False])
    async def test_schicht_a_leaves_the_contact_points_to_their_own_hook(
        self, db_session, people, own_session_to_test_db, monkeypatch, rule_on,
    ):
        import services.document_contact_points as dcp
        import services.schicht_a_extractor as sa

        monkeypatch.setattr(settings, "schicht_a_extraction_enabled", True)
        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", rule_on)
        monkeypatch.setattr(sa.SchichtAExtractor, "extract", AsyncMock(return_value=sa.SchichtAResult(facts=[
            sa.ExtractedFact(category="universal", kind="empfaenger", value="Erika Musterfrau", source="llm"),
        ])))
        monkeypatch.setattr(sa, "generate_document_title", AsyncMock(return_value=None))
        spy = AsyncMock()
        monkeypatch.setattr(dcp, "contact_points_post_extraction", spy)
        doc = await _ingested_doc(db_session, people["scanner"].id, f"sa-{rule_on}", [])
        await sa.schicht_a_post_document_ingest_hook(
            [], document_id=doc.id, user_id=people["scanner"].id, field_text=LETTERHEAD,
        )
        assert spy.await_count == (0 if rule_on else 1)


# ------------------------------------------------------- PR #1851 review findings
class TestExplicitOwnerKeepsUnmatched:
    """Owner decision 2026-12-20: an explicitly configured credential or mailbox
    owner keeps what the rule finds no (unambiguous) addressee for."""

    async def test_no_match_stays_with_the_configured_owner_and_admins_reach_it(self, db_session, people):
        p = people
        doc = await _ingested_doc(db_session, p["scanner"].id, "bleibt", ["Hans Unbekannt"])

        outcome = await da.apply_addressee_rule(db_session, doc.id)

        assert outcome.status == da.NO_MATCH and not outcome.moved
        assert outcome.owner_id == p["scanner"].id
        assert (await _owner_and_kb(db_session, doc.id))[:2] == (p["scanner"].id, p["scanner"].id)
        assert await _sees_doc(db_session, p["admin2"].id, doc.id)
        assert await _sees_doc(db_session, p["admin"].id, doc.id)
        assert not await _sees_doc(db_session, p["paula"].id, doc.id)

    async def test_ambiguous_stays_with_the_configured_owner_with_a_review(self, db_session, people):
        p = people
        await _user(db_session, "gleich-1", p["plain_role"], "Lena", "Gleich")
        await _user(db_session, "gleich-2", p["plain_role"], "Lena", "Gleich")
        doc = await _ingested_doc(db_session, p["scanner"].id, "zweifel", ["Lena Gleich"])

        outcome = await da.apply_addressee_rule(db_session, doc.id)

        assert outcome.status == da.AMBIGUOUS and not outcome.moved
        assert outcome.owner_id == p["scanner"].id and outcome.review_opened
        assert (await _owner_and_kb(db_session, doc.id))[0] == p["scanner"].id
        assert (await _review(db_session, doc.id)).status == "pending"
        assert await _sees_doc(db_session, p["admin2"].id, doc.id)

    async def test_a_mailbox_owner_counts_as_configured(self, db_session, people, monkeypatch):
        p = people
        monkeypatch.setattr(settings, "email_ingest_mailboxes_json", json.dumps([
            {"id": "box-p", "owner": "paula", "tier": 0, "kb": "Post"},
        ]))
        doc = await _ingested_doc(db_session, p["paula"].id, "postfach", ["Hans Unbekannt"])
        inboxes = await da.load_ingest_inboxes(db_session)
        assert p["paula"].id in inboxes.explicit_owner_ids and "Post" in inboxes.names
        outcome = await da.apply_addressee_rule(db_session, doc.id, inboxes=inboxes)
        assert outcome.owner_id == p["paula"].id and not outcome.moved

    async def test_a_credential_owner_counts_as_configured(self, db_session, people):
        from services import ingest_credentials as ic

        await ic.mint_credential(db_session, client_id="paulas-scanner", label="P", route=ic.ROUTE_FOLDER)
        await db_session.execute(text(
            "UPDATE ingest_credentials SET owner = 'paula', kb_name = 'Scans' WHERE client_id = 'paulas-scanner'"))
        await db_session.commit()
        inboxes = await da.load_ingest_inboxes(db_session)
        assert people["paula"].id in inboxes.explicit_owner_ids
        assert {"Scans", "Eingang"} <= inboxes.names


class TestLegacyHandMoves:
    """A document the rule never placed (addressee_owner_id NULL) moves only
    while it still sits in an ingest inbox."""

    async def test_a_legacy_document_moved_by_hand_stays_on_commit_and_on_the_hook(
        self, db_session, people, own_session_to_test_db, monkeypatch,
    ):
        p = people
        doc = await _admin_doc(db_session, p, "alt-hand", ["Erika Musterfrau"])
        paulas = await get_or_create_owned_kb(db_session, "Steuern", p["paula"].id, description="x")
        await RAGService(db_session).move_documents([doc.id], paulas.id)
        doc_id, paula = doc.id, p["paula"].id

        dry = await da.backfill_addressee_ownership(db_session, commit=False)
        assert dry.kept_manual == 1 and dry.moved == 0 and dry.grants == 0

        done = await da.backfill_addressee_ownership(db_session, commit=True)
        assert done.kept_manual == 1 and done.moved == 0
        assert (await _owner_and_kb(db_session, doc_id))[:2] == (paula, paula)

        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", True)
        await da.addressee_post_document_ingest_hook(chunks=[], document_id=doc_id)
        await db_session.rollback()
        assert (await _owner_and_kb(db_session, doc_id))[:2] == (paula, paula)
        assert (await db_session.execute(text(
            "SELECT addressee_owner_id FROM documents WHERE id = :d"), {"d": doc_id})).scalar() is None
        assert (await db_session.execute(text("SELECT count(*) FROM atom_permission_grants"))).scalar() == 0

    async def test_a_legacy_document_in_an_inbox_moves(self, db_session, people):
        p = people
        provisional = await _admin_doc(db_session, p, "alt-eingang", ["Erika Musterfrau"])
        configured = await _ingested_doc(db_session, p["scanner"].id, "alt-scanner", ["Max Mustermann"])
        assert (await da.apply_addressee_rule(db_session, provisional.id)).owner_id == p["erika"].id
        assert (await da.apply_addressee_rule(db_session, configured.id)).owner_id == p["max"].id

    async def _in_ownerless_kb(self, db_session, people, label: str, kb_name: str) -> int:
        doc = await _admin_doc(db_session, people, label, ["Erika Musterfrau"])
        shared = await get_or_create_owned_kb(db_session, kb_name, None, description="x")
        await db_session.execute(text("UPDATE documents SET knowledge_base_id = :k WHERE id = :d"),
                                 {"k": shared.id, "d": doc.id})
        await db_session.commit()
        return doc.id

    async def test_a_legacy_document_in_the_ownerless_inbox_moves(self, db_session, people):
        """The household's pre-#1850 scanner inbox: ownerless, named
        FOLDER_INGEST_KB_NAME (or a credential's kb_name)."""
        doc_id = await self._in_ownerless_kb(db_session, people, "alt-niemand", "Eingang")
        outcome = await da.apply_addressee_rule(db_session, doc_id)
        assert outcome.moved and outcome.owner_id == people["erika"].id

    async def test_a_legacy_document_in_a_credentials_ownerless_inbox_moves(self, db_session, people):
        from services import ingest_credentials as ic

        await ic.mint_credential(db_session, client_id="keller", label="K", route=ic.ROUTE_FOLDER)
        await db_session.execute(text("UPDATE ingest_credentials SET kb_name = 'Keller-Scans'"))
        await db_session.commit()
        doc_id = await self._in_ownerless_kb(db_session, people, "alt-keller", "Keller-Scans")
        outcome = await da.apply_addressee_rule(db_session, doc_id)
        assert outcome.moved and outcome.owner_id == people["erika"].id

    async def test_a_legacy_document_in_another_ownerless_kb_stays(self, db_session, people):
        doc_id = await self._in_ownerless_kb(db_session, people, "alt-gemeinsam", "Gemeinsame Ablage")
        before = await _owner_and_kb(db_session, doc_id)
        outcome = await da.apply_addressee_rule(db_session, doc_id)
        assert outcome.kept_manual and not outcome.moved
        assert await _owner_and_kb(db_session, doc_id) == before


class TestMoveDropsShareGrants:
    async def test_a_share_derived_grant_goes_a_co_addressee_grant_stays(self, db_session, people):
        p = people
        doc = await _admin_doc(db_session, p, "geteilt", ["Erika Musterfrau", "Max Mustermann"])
        await db_session.execute(text(
            "INSERT INTO atom_explicit_grants (atom_id, granted_to_user_id, permission_level, granted_by) "
            "VALUES (:a, :u, 'read', :b)"), {"a": doc.atom_id, "u": p["paula"].id, "b": p["admin"].id})
        await db_session.commit()
        assert await _sees_doc(db_session, p["paula"].id, doc.id)

        outcome = await da.apply_addressee_rule(db_session, doc.id)

        assert outcome.moved and outcome.owner_id == p["erika"].id
        rows = dict((await db_session.execute(text(
            "SELECT granted_to_user_id, origin FROM atom_explicit_grants WHERE atom_id = :a"),
            {"a": doc.atom_id})).all())
        assert rows == {p["max"].id: "addressee"}
        assert not await _sees_doc(db_session, p["paula"].id, doc.id)


class TestAdminAccountIsAPerson:
    async def test_a_device_account_with_the_admin_role_is_never_the_admin_account(self, db_session, people):
        p = people
        await db_session.execute(text("UPDATE users SET is_device_account = true WHERE id = :u"),
                                 {"u": p["admin"].id})
        await db_session.commit()
        assert await da.admin_account_id(db_session) == p["admin2"].id


class TestResolutionAlwaysRederives:
    async def test_a_resolution_that_moves_nothing_still_derives(self, db_session, people, monkeypatch):
        p = people
        await _user(db_session, "bleib-1", p["plain_role"], "Lena", "Gleich")
        await _user(db_session, "bleib-2", p["plain_role"], "Lena", "Gleich")
        doc = await _ingested_doc(db_session, p["scanner"].id, "bleib", ["Lena Gleich"])
        await da.apply_addressee_rule(db_session, doc.id)
        rid, doc_id, scanner = (await _review(db_session, doc.id)).id, doc.id, p["scanner"].id
        derive = AsyncMock(return_value=True)
        monkeypatch.setattr(da, "rederive_document", derive)

        # The decision: it is the configured owner's after all -- nothing moves.
        outcome = await da.resolve_review(db_session, rid, user_id=scanner, resolved_by=p["admin"].id)

        assert not outcome.moved and outcome.owner_id == scanner
        assert outcome.rederived
        derive.assert_awaited_once_with(doc_id)

    async def test_a_held_resolution_still_derives(self, db_session, people, monkeypatch):
        p = people
        lena = await _user(db_session, "halt-1", p["plain_role"], "Lena", "Gleich")
        await _user(db_session, "halt-2", p["plain_role"], "Lena", "Gleich")
        await _ingested_doc(db_session, lena.id, "halt-kopie", [])
        doc = await _admin_doc(db_session, p, "halt", ["Lena Gleich"])
        await db_session.execute(text("UPDATE documents SET file_hash = 'h-halt-kopie' WHERE id = :d"),
                                 {"d": doc.id})
        await db_session.commit()
        await da.apply_addressee_rule(db_session, doc.id)
        rid, doc_id, lena_id = (await _review(db_session, doc.id)).id, doc.id, lena.id
        derive = AsyncMock(return_value=True)
        monkeypatch.setattr(da, "rederive_document", derive)

        outcome = await da.resolve_review(db_session, rid, user_id=lena_id, resolved_by=None)

        assert outcome.reason == "target_duplicate" and not outcome.moved
        derive.assert_awaited_once_with(doc_id)


class _Queue:
    def __init__(self, **_kw):
        pass

    async def enqueue(self, task):
        pass


class TestRedeliveryAfterTheMove:
    """The rule moved the document out of the inbox it came to; a re-delivery
    of the same bytes is the document that already holds them."""

    async def _moved(self, db_session, people, monkeypatch):
        from services import folder_ingest as bridge

        monkeypatch.setattr(bridge, "DocumentTaskQueue", _Queue)
        monkeypatch.setattr(bridge, "get_redis", lambda: None)
        monkeypatch.setattr(bridge.settings, "upload_dir", "/tmp/addressee-uploads")
        doc = await _admin_doc(db_session, people, "wieder", ["Erika Musterfrau"])
        await db_session.execute(text(
            "UPDATE documents SET file_hash = :h, paperless_state = 'done' WHERE id = :d"),
            {"h": __import__("hashlib").sha256(b"%PDF-1.4 wieder").hexdigest(), "d": doc.id})
        await db_session.commit()
        await da.apply_addressee_rule(db_session, doc.id)
        assert (await _owner_and_kb(db_session, doc.id))[0] == people["erika"].id
        return doc.id, bridge

    async def _count(self, db_session):
        return (await db_session.execute(text("SELECT count(*) FROM documents"))).scalar()

    async def test_a_folder_repush_is_the_moved_document(self, db_session, people, monkeypatch):
        doc_id, bridge = await self._moved(db_session, people, monkeypatch)
        admin_kb = (await get_or_create_owned_kb(db_session, "Eingang", people["admin"].id, description="x")).id
        before = await self._count(db_session)

        result = await bridge.ingest_document(
            b"%PDF-1.4 wieder", bridge.IngestMeta(filename="wieder.pdf"), db=db_session,
            kb_id=admin_kb, owner_user_id=people["admin"].id, file_to_paperless=True,
            source=FOLDER_INGEST_SOURCE, grant_admins=True, dedupe_across_inboxes=True,
        )

        assert result.status is bridge.IngestStatus.DUPLICATE and result.document_id == doc_id
        assert await self._count(db_session) == before
        assert (await db_session.execute(text(
            "SELECT paperless_state FROM documents WHERE id = :d"), {"d": doc_id})).scalar() == "done"

    async def test_flag_off_keeps_the_per_inbox_dedup(self, db_session, people, monkeypatch):
        _doc_id, bridge = await self._moved(db_session, people, monkeypatch)
        admin_kb = (await get_or_create_owned_kb(db_session, "Eingang", people["admin"].id, description="x")).id
        before = await self._count(db_session)
        result = await bridge.ingest_document(
            b"%PDF-1.4 wieder", bridge.IngestMeta(filename="wieder.pdf"), db=db_session,
            kb_id=admin_kb, owner_user_id=people["admin"].id, source=FOLDER_INGEST_SOURCE,
        )
        assert result.status is bridge.IngestStatus.INGESTED
        assert await self._count(db_session) == before + 1

    async def test_a_hand_upload_of_the_same_bytes_is_no_duplicate(self, db_session, people, monkeypatch):
        from services import folder_ingest as bridge

        await _ingested_doc(db_session, people["paula"].id, "eigen", [], source=None)
        assert await bridge.auto_ingested_duplicate(db_session, "h-eigen", people["paula"].id) is None
        # Auth on and no deliverer: nobody to reach it for.
        assert await bridge.auto_ingested_duplicate(db_session, "h-eigen", None) is None

    async def test_an_email_redelivery_is_the_moved_document(self, db_session, people, monkeypatch):
        import services.email_ingest as svc

        doc_id, _bridge = await self._moved(db_session, people, monkeypatch)
        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", True)
        monkeypatch.setattr(svc.settings, "email_ingest_mailboxes_json", json.dumps([
            {"id": "box-w", "owner": "", "tier": 0, "kb": "Eingang"},
        ]))
        before = await self._count(db_session)

        result = await svc.ingest_email_document(
            b"%PDF-1.4 wieder", db=db_session, mailbox_id="box-w",
            message_id="<w@example.invalid>", filename="wieder.pdf",
        )

        assert result.status is svc.IngestStatus.DUPLICATE and result.document_id == doc_id
        assert await self._count(db_session) == before


class TestMailedDocumentIsMarked:
    async def test_a_mailed_document_is_in_scope_before_its_ledger_row(self, db_session, people, monkeypatch):
        import services.email_ingest as svc
        from services import folder_ingest as bridge

        monkeypatch.setattr(bridge, "DocumentTaskQueue", _Queue)
        monkeypatch.setattr(bridge, "get_redis", lambda: None)
        monkeypatch.setattr(bridge.settings, "upload_dir", "/tmp/addressee-uploads")
        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", True)
        monkeypatch.setattr(svc.settings, "email_ingest_mailboxes_json", json.dumps([
            {"id": "box-m", "owner": "", "tier": 0, "kb": "Eingang"},
        ]))
        # The ledger write never happens (the worker raced it, or it failed).
        monkeypatch.setattr(svc, "_record_ledger", AsyncMock())

        result = await svc.ingest_email_document(
            b"%PDF-1.4 markiert", db=db_session, mailbox_id="box-m",
            message_id="<mk@example.invalid>", filename="markiert.pdf",
        )

        assert result.status is svc.IngestStatus.INGESTED
        doc = await db_session.get(Document, result.document_id)
        assert doc.source == "email_ingest"
        assert (await db_session.execute(text("SELECT count(*) FROM email_ingest_log"))).scalar() == 0
        doc.status = "completed"
        await db_session.commit()
        await _fact(db_session, doc, "empfaenger", "Erika Musterfrau")
        outcome = await da.apply_addressee_rule(db_session, doc.id)
        assert outcome.status == da.MATCHED and outcome.owner_id == people["erika"].id


class TestDeliveringOwnerIsTheFallback:
    """The explicit-owner fallback reads who DELIVERED the document
    (documents.ingest_owner_id), not who holds it now."""

    async def _delivered(self, db_session, people, who: str, label: str) -> int:
        p = people
        doc = await _ingested_doc(db_session, p[who].id, label, ["Erika Musterfrau"])
        await db_session.execute(text("UPDATE documents SET ingest_owner_id = :u WHERE id = :d"),
                                 {"u": p[who].id, "d": doc.id})
        await db_session.commit()
        assert (await da.apply_addressee_rule(db_session, doc.id)).owner_id == p["erika"].id
        await db_session.execute(text(
            "UPDATE document_facts SET value = 'Hans Unbekannt' WHERE document_id = :d "
            "AND value = 'Erika Musterfrau'"), {"d": doc.id})
        await db_session.commit()
        return doc.id

    async def test_no_longer_matching_returns_to_the_configured_deliverer(self, db_session, people):
        doc_id = await self._delivered(db_session, people, "scanner", "zurueck")
        outcome = await da.apply_addressee_rule(db_session, doc_id)
        assert outcome.status == da.NO_MATCH and outcome.moved
        assert outcome.owner_id == people["scanner"].id
        assert (await _owner_and_kb(db_session, doc_id))[:2] == (people["scanner"].id, people["scanner"].id)

    async def test_an_ownerless_delivery_returns_to_the_admin_account(self, db_session, people):
        doc_id = await self._delivered(db_session, people, "admin", "zurueck-admin")
        outcome = await da.apply_addressee_rule(db_session, doc_id)
        assert outcome.owner_id == people["admin"].id

    async def test_a_deliverer_no_longer_configured_hands_it_to_the_admin_account(
        self, db_session, people, monkeypatch,
    ):
        doc_id = await self._delivered(db_session, people, "scanner", "zurueck-alt")
        monkeypatch.setattr(settings, "folder_ingest_target_user", "")
        outcome = await da.apply_addressee_rule(db_session, doc_id)
        assert outcome.owner_id == people["admin"].id


class TestRedeliveryReachesItsOwnOwner:
    """Cross-inbox dedup answers DUPLICATE only when the delivering owner
    already reaches the found document; otherwise the delivery is its own."""

    async def _mail(self, db_session, monkeypatch, box: str, payload: bytes, n: int):
        import services.email_ingest as svc
        from services import folder_ingest as bridge

        monkeypatch.setattr(bridge, "DocumentTaskQueue", _Queue)
        monkeypatch.setattr(bridge, "get_redis", lambda: None)
        monkeypatch.setattr(bridge.settings, "upload_dir", "/tmp/addressee-uploads")
        monkeypatch.setattr(settings, "ingest_addressee_ownership_enabled", True)
        monkeypatch.setattr(svc.settings, "email_ingest_mailboxes_json", json.dumps([
            {"id": "box-a", "owner": "paula", "tier": 0, "kb": "Post"},
            {"id": "box-b", "owner": "max", "tier": 0, "kb": "Post"},
            {"id": "box-e", "owner": "erika", "tier": 0, "kb": "Post"},
        ]))
        return await svc.ingest_email_document(
            payload, db=db_session, mailbox_id=box, message_id=f"<{box}-{n}@example.invalid>",
            filename="rechnung.pdf",
        )

    async def _complete(self, db_session, doc_id: int, recipients: list[str]) -> None:
        doc = await db_session.get(Document, doc_id)
        doc.status = "completed"
        await db_session.commit()
        for value in recipients:
            await _fact(db_session, doc, "empfaenger", value)
        await da.apply_addressee_rule(db_session, doc_id)

    async def test_two_owners_each_get_their_copy(self, db_session, people, monkeypatch):
        first = await self._mail(db_session, monkeypatch, "box-a", b"%PDF-1.4 beide", 1)
        await self._complete(db_session, first.document_id, ["Hans Unbekannt"])

        second = await self._mail(db_session, monkeypatch, "box-b", b"%PDF-1.4 beide", 2)

        assert second.status.value == "ingested" and second.document_id != first.document_id
        assert (await _owner_and_kb(db_session, second.document_id))[0] == people["max"].id
        again = await self._mail(db_session, monkeypatch, "box-a", b"%PDF-1.4 beide", 3)
        assert again.status.value == "duplicate" and again.document_id == first.document_id

    async def test_a_hand_sorted_copy_keeps_its_owner_and_does_not_swallow_another(
        self, db_session, people, monkeypatch,
    ):
        first = await self._mail(db_session, monkeypatch, "box-a", b"%PDF-1.4 privat", 1)
        await self._complete(db_session, first.document_id, ["Hans Unbekannt"])
        private = await get_or_create_owned_kb(db_session, "Privat", people["paula"].id, description="x")
        await RAGService(db_session).move_documents([first.document_id], private.id)

        own = await self._mail(db_session, monkeypatch, "box-a", b"%PDF-1.4 privat", 2)
        assert own.status.value == "duplicate" and own.document_id == first.document_id

        other = await self._mail(db_session, monkeypatch, "box-b", b"%PDF-1.4 privat", 3)
        assert other.status.value == "ingested" and other.document_id != first.document_id

    async def test_a_co_addressee_already_reaches_it(self, db_session, people, monkeypatch):
        first = await self._mail(db_session, monkeypatch, "box-a", b"%PDF-1.4 mit", 1)
        await self._complete(db_session, first.document_id, ["Erika Musterfrau", "Max Mustermann"])
        assert (await _owner_and_kb(db_session, first.document_id))[0] == people["erika"].id

        for n, box in enumerate(("box-b", "box-e"), start=2):
            result = await self._mail(db_session, monkeypatch, box, b"%PDF-1.4 mit", n)
            assert result.status.value == "duplicate" and result.document_id == first.document_id, box

    async def test_the_delivering_owner_is_recorded(self, db_session, people, monkeypatch):
        result = await self._mail(db_session, monkeypatch, "box-b", b"%PDF-1.4 wer", 1)
        assert (await db_session.get(Document, result.document_id)).ingest_owner_id == people["max"].id


class TestRedeliveryThirdReview:
    async def test_an_explicit_owner_re_delivering_after_a_match_is_a_duplicate(
        self, db_session, people, monkeypatch,
    ):
        """The deliverer already delivered these bytes (ingest_owner_id): no
        oracle, and no permanent target_duplicate copy left with them."""
        mail = TestRedeliveryReachesItsOwnOwner()
        first = await mail._mail(db_session, monkeypatch, "box-a", b"%PDF-1.4 an-erika", 1)
        await mail._complete(db_session, first.document_id, ["Erika Musterfrau"])
        assert (await _owner_and_kb(db_session, first.document_id))[0] == people["erika"].id
        before = (await db_session.execute(text("SELECT count(*) FROM documents"))).scalar()

        again = await mail._mail(db_session, monkeypatch, "box-a", b"%PDF-1.4 an-erika", 2)

        assert again.status.value == "duplicate" and again.document_id == first.document_id
        assert (await db_session.execute(text("SELECT count(*) FROM documents"))).scalar() == before

    async def test_auth_off_dedups_by_hash_across_inboxes(self, db_session, people, monkeypatch):
        """Auth off is one trust domain: a re-delivery after a move is the moved
        document, whoever holds it."""
        from services import folder_ingest as bridge

        doc = await _ingested_doc(db_session, people["paula"].id, "einraum", [])
        monkeypatch.setattr(settings, "auth_enabled", False)
        assert await bridge.auto_ingested_duplicate(db_session, "h-einraum", None) == doc.id
        assert await bridge.auto_ingested_duplicate(db_session, "h-einraum", people["max"].id) == doc.id
        # A hand upload is still no auto-ingested duplicate.
        await _ingested_doc(db_session, people["paula"].id, "einraum-hand", [], source=None)
        assert await bridge.auto_ingested_duplicate(db_session, "h-einraum-hand", None) is None
