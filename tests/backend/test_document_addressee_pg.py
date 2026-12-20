"""An auto-ingested document belongs to its addressee (#1850).

Before: with auth on, the folder-ingest credential (also the scanner's) had no
owner, every document was filed ownerless, and the atom owner fell back to the
smallest ``users.id`` -- the admin account. Documents and their Schicht-A facts
were tier 0 and admin-only; the person a letter was addressed to saw nothing.

Now (``services.document_addressee``), after Schicht A:
- one matching addressee -> owner (document moved into her inbox via AtomService);
- several -> the first is the owner, the others get a grant;
- none, or ambiguous -> the admin account is the owner;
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
    owner (the provisional owner) and three ordinary people."""
    monkeypatch.setattr(settings, "auth_enabled", True)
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
        p = people
        doc = await _ingested_doc(db_session, p["scanner"].id, "fremd", ["Hans Unbekannt"])

        outcome = await da.apply_addressee_rule(db_session, doc.id)

        assert outcome.status == da.NO_MATCH
        assert outcome.owner_id == p["admin"].id
        assert (await _owner_and_kb(db_session, doc.id))[:2] == (p["admin"].id, p["admin"].id)
        assert await _sees_doc(db_session, p["admin2"].id, doc.id)
        assert await _visible_facts(db_session, p["admin2"].id, doc.id) == 2
        for who in ("paula", "erika", "scanner"):
            assert not await _sees_doc(db_session, p[who].id, doc.id), who

    async def test_no_recipient_fact_at_all_is_no_match(self, db_session, people):
        doc = await _ingested_doc(db_session, people["scanner"].id, "leer", [])
        outcome = await da.apply_addressee_rule(db_session, doc.id)
        assert outcome.status == da.NO_MATCH and outcome.owner_id == people["admin"].id


class TestAmbiguous:
    async def test_two_people_of_one_name_go_to_the_admin(self, db_session, people):
        p = people
        await _user(db_session, "lena1", p["plain_role"], "Lena", "Gleich")
        await _user(db_session, "lena2", p["plain_role"], "Lena", "Gleich")
        doc = await _ingested_doc(
            db_session, p["scanner"].id, "doppelt", ["Lena Gleich", "Erika Musterfrau"],
        )

        outcome = await da.apply_addressee_rule(db_session, doc.id)

        assert outcome.status == da.AMBIGUOUS
        assert outcome.owner_id == p["admin"].id
        assert outcome.grantees == []
        assert not await _sees_doc(db_session, p["erika"].id, doc.id)
        assert await _sees_doc(db_session, p["admin2"].id, doc.id)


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

        outcome = await da.apply_addressee_rule(db_session, dup.id)

        assert outcome.reason == "target_duplicate" and not outcome.moved
        assert (await _owner_and_kb(db_session, dup.id))[1] == p["scanner"].id
        assert await _sees_doc(db_session, p["admin2"].id, dup.id)
        addressee_owner = (await db_session.execute(text(
            "SELECT addressee_owner_id FROM documents WHERE id = :d"), {"d": dup.id})).scalar()
        assert addressee_owner is None, "a later run must try again"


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
        await _ingested_doc(db_session, p["scanner"].id, "b2", ["Hans Unbekannt"])
        await _ingested_doc(db_session, p["scanner"].id, "b3", ["Max Mustermann", "Erika Musterfrau"])
        await _ingested_doc(db_session, p["paula"].id, "b4", ["Erika Musterfrau"], source=None)

        # The ids before a run: a dry run ends the session's transaction.
        erika, admin, max_ = p["erika"].id, p["admin"].id, p["max"].id

        dry = await da.backfill_addressee_ownership(db_session, commit=False)
        assert dry.documents == 3
        assert dry.by_status == {da.MATCHED: 2, da.NO_MATCH: 1}
        assert dry.by_owner == {erika: 1, admin: 1, max_: 1}
        assert dry.moved == 3 and dry.grants == 1
        assert (await db_session.execute(text("SELECT count(*) FROM atom_permission_grants"))).scalar() == 0

        done = await da.backfill_addressee_ownership(db_session, commit=True)
        assert done.by_owner == dry.by_owner and done.moved == 3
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

    def test_registered_after_schicht_a_only_when_both_flags_are_on(self, monkeypatch):
        from services import document_ingest_hooks as h
        from utils import hooks

        monkeypatch.setattr(hooks, "_hooks", defaultdict(list))
        for flag, value in (
            ("knowledge_graph_enabled", False), ("schicht_a_extraction_enabled", True),
            ("ingest_addressee_ownership_enabled", True), ("folder_ingest_to_paperless", False),
            ("email_ingest_to_paperless", False), ("folder_ingest_simba_enabled", False),
        ):
            monkeypatch.setattr(h.settings, flag, value)
        h.register_document_ingest_hooks()
        names = [fn.__name__ for fn in hooks._hooks["post_document_ingest"]]
        assert names == ["schicht_a_post_document_ingest_hook", "addressee_post_document_ingest_hook"]

        monkeypatch.setattr(hooks, "_hooks", defaultdict(list))
        monkeypatch.setattr(h.settings, "ingest_addressee_ownership_enabled", False)
        h.register_document_ingest_hooks()
        names = [fn.__name__ for fn in hooks._hooks.get("post_document_ingest", [])]
        assert "addressee_post_document_ingest_hook" not in names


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
    assert names == ["schicht_a_post_document_ingest_hook"]
