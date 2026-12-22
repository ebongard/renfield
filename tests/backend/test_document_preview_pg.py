"""`GET /api/knowledge/documents/{id}/preview` -- page 1 as a picture.

Whoever may read the document gets it, nobody else, and the file is not even
opened for a caller who may not. Real route, real Postgres, real files.
"""
from __future__ import annotations

import io

import pytest
from loguru import logger
from PIL import Image
from sqlalchemy import update

from models.database import Document, KnowledgeBase, Role, User
from services import document_preview
from services.auth_service import get_optional_user
from services.document_preview import render_page_jpeg
from services.kb_shares_service import share_kb
from services.rag_service import RAGService
from utils.config import settings

pytestmark = [pytest.mark.backend, pytest.mark.database]


def _pdf(path, pages=1, size=(595, 842)):
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument.new()
    for _ in range(pages):
        pdf.new_page(*size)
    pdf.save(str(path))
    pdf.close()
    return str(path)


def _size(data: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(data)) as image:
        assert image.format == "JPEG"
        return image.size


async def _user(db, name: str, permissions: list[str]) -> User:
    role = Role(name=f"role-{name}", permissions=permissions, is_system=False)
    db.add(role)
    await db.flush()
    user = User(username=name, password_hash="x", role_id=role.id)
    db.add(user)
    await db.commit()
    await db.refresh(user, attribute_names=["role"])
    return user


def _as(user: User | None):
    from main import app
    app.dependency_overrides[get_optional_user] = lambda: user


@pytest.fixture(autouse=True)
def _clear_user_override():
    yield
    from main import app
    app.dependency_overrides.pop(get_optional_user, None)


@pytest.fixture
async def stored(db_session, monkeypatch, tmp_path):
    """alice's private document with a real two-page file."""
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "document_preview_enabled", True)
    alice = await _user(db_session, "alice-pv", ["kb.own"])
    kb = KnowledgeBase(name="Alice privat", owner_id=alice.id, default_circle_tier=0)
    db_session.add(kb)
    await db_session.commit()
    await db_session.refresh(kb)
    doc = await RAGService(db_session).create_document_record(
        file_path=_pdf(tmp_path / "a.pdf", pages=2), knowledge_base_id=kb.id,
        filename="a.pdf", file_hash="h-pv",
    )
    return {"alice": alice, "kb": kb, "url": f"/api/knowledge/documents/{doc.id}/preview", "id": doc.id}


@pytest.fixture
def renders(monkeypatch):
    calls = []
    original = document_preview._render
    monkeypatch.setattr(document_preview, "_render", lambda *a: calls.append(a) or original(*a))
    return calls


async def test_the_owner_sees_page_one_and_it_is_not_stored(async_client, stored):
    _as(stored["alice"])
    resp = await async_client.get(stored["url"])
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/jpeg"
    assert resp.headers["cache-control"] == "no-store"
    width, height = _size(resp.content)
    assert width < height <= 1200


async def test_a_reader_through_a_share_sees_it(async_client, db_session, stored):
    bob = await _user(db_session, "bob-pv", ["kb.own"])
    await share_kb(db_session, stored["kb"].id, bob.id, "read", granted_by=stored["alice"].id)
    await db_session.commit()
    _as(bob)
    assert (await async_client.get(stored["url"])).status_code == 200


@pytest.mark.parametrize("permissions", [["kb.own"], ["kb.none"], []])
async def test_who_may_not_read_gets_nothing_and_the_file_stays_closed(
    async_client, db_session, stored, renders, permissions,
):
    _as(await _user(db_session, "mallory-pv", permissions))
    assert (await async_client.get(stored["url"])).status_code == 403
    _as(None)
    assert (await async_client.get(stored["url"])).status_code == 401
    assert renders == []


async def test_switched_off_there_is_no_route(async_client, stored, renders, monkeypatch):
    monkeypatch.setattr(settings, "document_preview_enabled", False)
    _as(stored["alice"])
    assert (await async_client.get(stored["url"])).status_code == 404
    assert renders == []


async def test_unknown_document_and_missing_file_are_404(async_client, db_session, stored):
    _as(stored["alice"])
    assert (await async_client.get("/api/knowledge/documents/99999999/preview")).status_code == 404
    await db_session.execute(
        update(Document).where(Document.id == stored["id"]).values(file_path="/nowhere/gone.pdf"))
    await db_session.commit()
    assert (await async_client.get(stored["url"])).status_code == 404


class TestRender:
    async def test_a_huge_page_stays_small(self, tmp_path):
        data = await render_page_jpeg(_pdf(tmp_path / "plan.pdf", size=(8000, 4000)))
        assert max(_size(data)) <= 1201  # pdfium rounds the edge up

    async def test_only_pages_that_exist(self, tmp_path):
        path = _pdf(tmp_path / "two.pdf", pages=2)
        assert await render_page_jpeg(path, 2)
        assert await render_page_jpeg(path, 3) is None
        assert await render_page_jpeg(path, 0) is None

    async def test_a_photo_is_shrunk_and_turned_upright(self, tmp_path):
        exif = Image.Exif()
        exif[0x0112] = 6  # rotate 90 degrees to view
        path = tmp_path / "photo.JPG"
        Image.new("RGB", (4000, 3000), "white").save(path, exif=exif)
        assert _size(await render_page_jpeg(str(path))) == (900, 1200)

    async def test_no_picture_and_no_file_name_in_the_log(self, tmp_path):
        lines: list[str] = []
        sink = logger.add(lambda m: lines.append(str(m)), level="DEBUG")
        broken = tmp_path / "erika-geheim.pdf"
        broken.write_bytes(b"not a pdf")
        text = tmp_path / "note.txt"
        text.write_text("x")
        try:
            assert await render_page_jpeg(str(broken)) is None
            assert await render_page_jpeg(str(text)) is None
            assert await render_page_jpeg(None) is None
        finally:
            logger.remove(sink)
        assert any("render failed" in line for line in lines)  # it did log
        assert "erika-geheim" not in "".join(lines)

    def test_one_thread_because_pdfium_is_not_thread_safe(self):
        assert document_preview._EXECUTOR._max_workers == 1


async def test_a_huge_picture_is_not_decoded(tmp_path, monkeypatch):
    path = tmp_path / "plan.png"
    Image.new("L", (400, 300)).save(path)
    assert await render_page_jpeg(str(path)) is not None
    monkeypatch.setattr(document_preview, "_MAX_IMAGE_PIXELS", 400 * 300 - 1)
    assert await render_page_jpeg(str(path)) is None
