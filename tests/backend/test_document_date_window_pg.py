"""The document-date window of `internal.knowledge_search`, on real Postgres.

A period the user names is the DOCUMENT date (`documents.document_date`); only an
upload question means the upload day (`documents.created_at`, stored as naive UTC,
compared as the LOCAL day). An undated document stays in a document-date window:
the caller marks it, the SQL never drops it.

Each retrieval path that reads documents gets the window: the dense (pgvector) and
the BM25 chunk search, and the Schicht-A fact search. The circle filter beside it is
unchanged, and without a window the SQL is the same text as before.
"""
from __future__ import annotations

from datetime import date, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from models.database import (
    EMBEDDING_DIMENSION,
    Atom,
    Document,
    DocumentChunk,
    DocumentFact,
    KnowledgeBase,
)
from services.document_date_window import DocumentDateWindow
from services.document_fact_retrieval import DocumentFactRetrieval
from services.rag_retrieval import RAGRetrieval
from tests.backend.dbrows import ensure_role, ensure_user
from utils.config import settings

pytestmark = [pytest.mark.backend, pytest.mark.database]

TIER_SELF, TIER_PUBLIC = 0, 4
_WORD = "Zaunkoenigpolice"
_VEC = [1.0] + [0.0] * (EMBEDDING_DIMENSION - 1)

_seq = 0


def _next() -> int:
    global _seq
    _seq += 1
    return _seq


@pytest.fixture
async def people(db_session: AsyncSession, monkeypatch):
    """Owner (1) and a stranger (2) in no circle; auth on; household time zone."""
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "daypart_timezone", "Europe/Berlin")
    await ensure_role(db_session)
    owner = await ensure_user(db_session, 1, username="eigner")
    stranger = await ensure_user(db_session, 2, username="fremd")
    await db_session.commit()
    return owner, stranger


async def _doc(
    db: AsyncSession,
    owner_id: int,
    *,
    document_date: date | None,
    created_at: datetime | None = None,
    tier: int = TIER_SELF,
) -> int:
    """A completed document with one chunk (embedding + text) and one fact."""
    kb = KnowledgeBase(name=f"KB {_next()}", is_active=True, owner_id=owner_id)
    db.add(kb)
    await db.flush()
    atom_id = f"dw-{_next():08d}"
    db.add(Atom(atom_id=atom_id, atom_type="kb_document", source_table="documents",
                source_id=f"__pending__{atom_id}", owner_user_id=owner_id,
                policy={"tier": tier}))
    await db.flush()
    doc = Document(filename=f"d{_next()}.pdf", file_path=f"/x/{_next()}.pdf",
                   status="completed", knowledge_base_id=kb.id, circle_tier=tier,
                   atom_id=atom_id, document_date=document_date)
    if created_at is not None:
        doc.created_at = created_at
    db.add(doc)
    await db.flush()
    await db.execute(text("UPDATE atoms SET source_id = :s WHERE atom_id = :a"),
                     {"s": str(doc.id), "a": atom_id})
    chunk = DocumentChunk(document_id=doc.id, content=f"{_WORD} Gebaeude Sturm",
                          chunk_index=0, circle_tier=tier)
    db.add(chunk)
    await db.flush()
    await db.execute(text("UPDATE document_chunks SET embedding = CAST(:e AS vector) WHERE id = :i"),
                     {"e": str(_VEC), "i": chunk.id})
    fact_atom = f"dw-{_next():08d}"
    db.add(Atom(atom_id=fact_atom, atom_type="document_fact", source_table="document_facts",
                source_id=f"__pending__{fact_atom}", owner_user_id=owner_id,
                policy={"tier": tier}))
    await db.flush()
    fact = DocumentFact(document_id=doc.id, category="identifier", kind="Policennummer",
                        value=f"{_WORD} P-{_next()}", circle_tier=tier, atom_id=fact_atom)
    db.add(fact)
    await db.flush()
    await db.execute(text("UPDATE atoms SET source_id = :s WHERE atom_id = :a"),
                     {"s": str(fact.id), "a": fact_atom})
    return doc.id


async def _bm25(db, asker_id, window) -> set[int]:
    hits = await RAGRetrieval(db)._search_bm25(_WORD, 50, None, asker_id, None, window)
    return {h["document"]["id"] for h in hits}


async def _dense(db, asker_id, window) -> set[int]:
    hits = await RAGRetrieval(db)._search_dense(_VEC, 50, None, None, asker_id, None, window)
    return {h["document"]["id"] for h in hits}


async def _facts(db, asker_id, window) -> set[int]:
    hits = await DocumentFactRetrieval(db).search(_WORD, asker_id=asker_id, top_k=50, window=window)
    return {h["document_id"] for h in hits}


_PATHS = [_bm25, _dense, _facts]
_YEAR_2025 = DocumentDateWindow(date_from=date(2025, 1, 1), date_to=date(2025, 12, 31))


@pytest.mark.parametrize("search", _PATHS, ids=lambda f: f.__name__)
async def test_document_date_window_keeps_the_year_and_the_undated(db_session, people, search):
    owner, _ = people
    d2024 = await _doc(db_session, owner.id, document_date=date(2024, 6, 1))
    d2025 = await _doc(db_session, owner.id, document_date=date(2025, 6, 1))
    undated = await _doc(db_session, owner.id, document_date=None)
    await db_session.commit()

    assert {d2024, d2025, undated} <= await search(db_session, owner.id, None)
    found = await search(db_session, owner.id, _YEAR_2025)
    assert d2025 in found
    assert undated in found, "an undated document must not drop out of a period search"
    assert d2024 not in found


@pytest.mark.parametrize("search", _PATHS, ids=lambda f: f.__name__)
async def test_bounds_are_inclusive_and_one_sided(db_session, people, search):
    owner, _ = people
    first = await _doc(db_session, owner.id, document_date=date(2025, 1, 1))
    last = await _doc(db_session, owner.id, document_date=date(2025, 12, 31))
    later = await _doc(db_session, owner.id, document_date=date(2026, 2, 1))
    await db_session.commit()

    assert {first, last} <= await search(db_session, owner.id, _YEAR_2025)
    assert later not in await search(db_session, owner.id, _YEAR_2025)
    from_only = await search(db_session, owner.id, DocumentDateWindow(date_from=date(2025, 12, 31)))
    assert {last, later} <= from_only and first not in from_only
    to_only = await search(db_session, owner.id, DocumentDateWindow(date_to=date(2025, 1, 1)))
    assert first in to_only and not {last, later} & to_only


@pytest.mark.parametrize("search", _PATHS, ids=lambda f: f.__name__)
async def test_upload_window_is_the_local_day(db_session, people, search):
    """Uploaded 2026-12-21 23:30 UTC = 2026-12-22 00:30 in Berlin: the local day is the 22nd."""
    owner, _ = people
    late = await _doc(db_session, owner.id, document_date=date(2019, 3, 3),
                      created_at=datetime(2026, 12, 21, 23, 30))
    await db_session.commit()

    assert late in await search(db_session, owner.id, DocumentDateWindow(added_after=date(2026, 12, 22)))
    assert late not in await search(db_session, owner.id, DocumentDateWindow(added_before=date(2026, 12, 21)))
    # The upload window ignores the document's own date, and vice versa.
    assert late not in await search(db_session, owner.id, _YEAR_2025)


@pytest.mark.parametrize("search", _PATHS, ids=lambda f: f.__name__)
async def test_the_circle_filter_still_applies_inside_the_window(db_session, people, search):
    owner, stranger = people
    private = await _doc(db_session, owner.id, document_date=date(2025, 6, 1), tier=TIER_SELF)
    public = await _doc(db_session, owner.id, document_date=date(2025, 7, 1), tier=TIER_PUBLIC)
    await db_session.commit()

    seen = await search(db_session, stranger.id, _YEAR_2025)
    assert public in seen
    assert private not in seen, "the window opened a private document to a stranger"


@pytest.mark.parametrize("search", _PATHS, ids=lambda f: f.__name__)
async def test_an_undated_private_document_stays_private_inside_the_window(db_session, people, search):
    """The window keeps undated documents (``IS NULL OR``): that branch must not pass a stranger."""
    owner, stranger = people
    undated_private = await _doc(db_session, owner.id, document_date=None, tier=TIER_SELF)
    undated_public = await _doc(db_session, owner.id, document_date=None, tier=TIER_PUBLIC)
    await db_session.commit()

    seen = await search(db_session, stranger.id, _YEAR_2025)
    assert undated_public in seen
    assert undated_private not in seen


async def test_a_fact_due_inside_the_window_is_found_on_an_earlier_document(db_session, people):
    """"What is due in 2025?": the invoice is dated December 2024, its due date lies in 2025."""
    owner, stranger = people
    due_in = await _doc(db_session, owner.id, document_date=date(2024, 12, 20))
    due_out = await _doc(db_session, owner.id, document_date=date(2024, 12, 21))
    no_due = await _doc(db_session, owner.id, document_date=date(2024, 12, 22))
    await db_session.execute(text("UPDATE document_facts SET obligation_date = :d WHERE document_id = :i"),
                             {"d": date(2025, 1, 15), "i": due_in})
    await db_session.execute(text("UPDATE document_facts SET obligation_date = :d WHERE document_id = :i"),
                             {"d": date(2026, 1, 15), "i": due_out})
    await db_session.commit()

    assert await _facts(db_session, owner.id, _YEAR_2025) == {due_in}
    # The passages of that document are still outside: the window there is the document date.
    assert due_in not in await _bm25(db_session, owner.id, _YEAR_2025)
    # ... and a due date opens nothing to someone who may not see the fact.
    assert await _facts(db_session, stranger.id, _YEAR_2025) == set()
    assert {due_in, due_out, no_due} <= await _facts(db_session, owner.id, None)


async def test_without_a_window_the_sql_text_is_unchanged(db_session, people, monkeypatch):
    """No window and an empty window run the same SQL, and it names neither column."""
    owner, _ = people
    await _doc(db_session, owner.id, document_date=date(2025, 6, 1))
    await db_session.commit()

    seen: list[str] = []
    real_execute = db_session.execute

    async def spy(statement, *args, **kwargs):
        seen.append(str(statement))
        return await real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(db_session, "execute", spy)
    for window in (None, DocumentDateWindow()):
        await RAGRetrieval(db_session)._search_bm25(_WORD, 5, None, owner.id, None, window)
        await RAGRetrieval(db_session)._search_dense(_VEC, 5, None, None, owner.id, None, window)
        await DocumentFactRetrieval(db_session).search(_WORD, asker_id=owner.id, top_k=5, window=window)
    assert len(seen) == 6
    assert seen[:3] == seen[3:]
    for sql in seen:
        assert "dw_" not in sql and "document_date" not in sql and "created_at" not in sql
