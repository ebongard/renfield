"""One page of a stored document as a small JPEG.

Two readers: the split review (`api/routes/pdf_split.py`, any page) and the
document preview (`GET /api/knowledge/documents/{id}/preview`, page 1).

ONE executor with ONE thread for both: renders queue anyway (pdfium takes one
call at a time, `utils/pdfium_lock.py`), and waiting here keeps them off the
event loop's shared default executor.

Nothing here decides who may see the page. The caller does, BEFORE it asks.
"""
from __future__ import annotations

import asyncio
import io
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from loguru import logger

from utils.log_safety import error_text_without_content
from utils.pdfium_lock import one_pdfium_call_at_a_time

_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="doc-page")

IMAGE_EXTENSIONS = frozenset({"png", "jpg", "jpeg", "tif", "tiff", "bmp", "webp"})

# Points -> pixels for an ordinary page; the edge bound catches plans and
# posters, whose page box alone would ask for hundreds of megabytes.
_MAX_SCALE = 2.0

# A picture is decoded whole before it shrinks, at 3 bytes a pixel and twice
# over. A4 at 600 dpi has 35 million.
_MAX_IMAGE_PIXELS = 50_000_000


def _encode(image, quality: int) -> bytes:
    buf = io.BytesIO()
    image.convert("RGB").save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


@one_pdfium_call_at_a_time
def _render(file_path: str, page_number: int, max_edge: int, quality: int) -> bytes | None:
    """Blocking. None = no such page, no picture of this file type, unreadable."""
    ext = Path(file_path).suffix.lower().lstrip(".")
    try:
        if ext == "pdf":
            import pypdfium2 as pdfium

            pdf = pdfium.PdfDocument(file_path)
            try:
                if not 1 <= page_number <= len(pdf):
                    return None
                page = pdf[page_number - 1]
                scale = min(_MAX_SCALE, max_edge / max(*page.get_size(), 1.0))
                return _encode(page.render(scale=scale).to_pil(), quality)
            finally:
                pdf.close()
        if ext in IMAGE_EXTENSIONS and page_number == 1:
            from PIL import Image, ImageOps

            with Image.open(file_path) as image:
                image.draft("RGB", (max_edge, max_edge))  # a large JPEG decodes small
                if image.width * image.height > _MAX_IMAGE_PIXELS:
                    return None
                upright = ImageOps.exif_transpose(image).convert("RGB")
            upright.thumbnail((max_edge, max_edge))
            return _encode(upright, quality)
    except Exception as e:
        # No path: a file name is content.
        logger.warning(f"document page render failed (.{ext}): {error_text_without_content(e)}")
    return None


async def render_page_jpeg(
    file_path: str | None, page_number: int = 1, *, max_edge: int = 1200, quality: int = 80
) -> bytes | None:
    """The page as JPEG, its longer edge at most ``max_edge`` pixels; None when
    there is no picture of it. Never raises for a bad file."""
    if not file_path:
        return None
    return await asyncio.get_running_loop().run_in_executor(
        _EXECUTOR, _render, file_path, page_number, max_edge, quality
    )
