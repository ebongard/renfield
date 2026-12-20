"""Tests for DocumentProcessor.

Tests document processing, metadata extraction, chunk creation,
format support, and fallback text splitting.
"""
import sys
from unittest.mock import MagicMock

# Pre-mock modules not available in test environment
_missing_stubs = [
    "asyncpg", "whisper", "piper", "piper.voice", "speechbrain",
    "speechbrain.inference", "speechbrain.inference.speaker",
    "openwakeword", "openwakeword.model",
    "docling", "docling.document_converter", "docling.chunking",
    "docling.datamodel", "docling.datamodel.pipeline_options",
    "docling.datamodel.base_models",
]
import importlib as _importlib

for _mod in _missing_stubs:
    # Stub ONLY when genuinely unimportable — unconditional stubbing
    # poisons sys.modules for the rest of the session, breaking later
    # tests that transitively import these (real, installed) packages.
    if _mod in sys.modules:
        continue
    try:
        _importlib.import_module(_mod)
    except Exception:
        sys.modules[_mod] = MagicMock()

from unittest.mock import patch

import pytest

from services.document_processor import DocumentProcessor


def _make_mock_settings(rag_chunk_size=512, rag_chunk_overlap=50,
                         rag_force_ocr=False, rag_ocr_auto_detect=True,
                         rag_ocr_space_threshold=0.03):
    s = MagicMock()
    s.rag_chunk_size = rag_chunk_size
    s.rag_chunk_overlap = rag_chunk_overlap
    s.rag_force_ocr = rag_force_ocr
    s.rag_ocr_auto_detect = rag_ocr_auto_detect
    s.rag_ocr_space_threshold = rag_ocr_space_threshold
    return s


@pytest.fixture
def mock_settings():
    return _make_mock_settings()


@pytest.fixture
def processor():
    return DocumentProcessor()


# ============================================================================
# Initialization Tests
# ============================================================================

@pytest.mark.unit
class TestDocumentProcessorInit:

    def test_init_not_initialized(self, processor):
        assert processor._initialized is False
        assert processor._converter is None
        assert processor._chunker is None

    def test_ensure_initialized_sets_flag(self, processor):
        """After initialization, _initialized is True."""
        mock_converter_cls = MagicMock()
        mock_chunker_cls = MagicMock()

        with patch("services.document_processor.settings") as mock_s:
            mock_s.rag_chunk_size = 512
            with patch.dict(sys.modules, {
                "docling.document_converter": MagicMock(DocumentConverter=mock_converter_cls),
                "docling.chunking": MagicMock(HybridChunker=mock_chunker_cls),
            }):
                processor._ensure_initialized()

        assert processor._initialized is True
        assert processor._converter is not None
        assert processor._chunker is not None

    def test_ensure_initialized_only_once(self, processor):
        """Repeated calls do not re-initialize."""
        processor._initialized = True
        processor._converter = MagicMock()
        processor._chunker = MagicMock()

        original_converter = processor._converter
        processor._ensure_initialized()

        assert processor._converter is original_converter


# ============================================================================
# Format Support Tests
# ============================================================================

@pytest.mark.unit
class TestFormatSupport:

    def test_supported_formats_include_pdf(self, processor):
        assert "pdf" in processor.get_supported_formats()

    def test_supported_formats_include_docx(self, processor):
        assert "docx" in processor.get_supported_formats()

    def test_supported_formats_include_txt(self, processor):
        assert "txt" in processor.get_supported_formats()

    def test_supported_formats_include_md(self, processor):
        assert "md" in processor.get_supported_formats()

    def test_supported_formats_include_images(self, processor):
        formats = processor.get_supported_formats()
        assert "png" in formats
        assert "jpg" in formats
        assert "jpeg" in formats

    def test_is_supported_pdf(self, processor):
        assert processor.is_supported("document.pdf") is True

    def test_is_supported_docx(self, processor):
        assert processor.is_supported("report.docx") is True

    def test_is_supported_txt(self, processor):
        assert processor.is_supported("notes.txt") is True

    def test_is_supported_unsupported_format(self, processor):
        assert processor.is_supported("video.mp4") is False

    def test_is_supported_case_insensitive(self, processor):
        assert processor.is_supported("FILE.PDF") is True

    def test_is_supported_no_extension(self, processor):
        assert processor.is_supported("noextension") is False


# ============================================================================
# Metadata Extraction Tests
# ============================================================================

@pytest.mark.unit
class TestMetadataExtraction:

    def test_extract_metadata_basic_fields(self, processor, tmp_path):
        """Basic metadata includes filename, file_type, file_size, processed_at."""
        test_file = tmp_path / "test.pdf"
        test_file.write_bytes(b"fake pdf content")

        mock_doc = MagicMock()
        mock_doc.name = "Test Document"
        mock_doc.origin = None
        mock_doc.pages = None

        metadata = processor._extract_metadata(mock_doc, str(test_file))

        assert metadata["filename"] == "test.pdf"
        assert metadata["file_type"] == "pdf"
        assert metadata["file_size"] > 0
        assert "processed_at" in metadata
        assert metadata["title"] == "Test Document"

    def test_extract_metadata_uses_stem_when_no_doc_name(self, processor, tmp_path):
        """Falls back to filename stem when doc has no name."""
        test_file = tmp_path / "my_report.docx"
        test_file.write_bytes(b"content")

        mock_doc = MagicMock()
        mock_doc.name = None
        mock_doc.origin = None
        mock_doc.pages = None

        metadata = processor._extract_metadata(mock_doc, str(test_file))

        assert metadata["title"] == "my_report"

    def test_extract_metadata_with_author(self, processor, tmp_path):
        """Author is extracted from doc.origin."""
        test_file = tmp_path / "test.pdf"
        test_file.write_bytes(b"content")

        mock_doc = MagicMock()
        mock_doc.name = "Test"
        mock_doc.origin = MagicMock()
        mock_doc.origin.author = "John Doe"
        mock_doc.pages = None

        metadata = processor._extract_metadata(mock_doc, str(test_file))

        assert metadata["author"] == "John Doe"

    def test_extract_metadata_with_page_count(self, processor, tmp_path):
        """Page count extracted from doc.pages."""
        test_file = tmp_path / "test.pdf"
        test_file.write_bytes(b"content")

        mock_doc = MagicMock()
        mock_doc.name = "Test"
        mock_doc.origin = None
        mock_doc.pages = [MagicMock(), MagicMock(), MagicMock()]

        metadata = processor._extract_metadata(mock_doc, str(test_file))

        assert metadata["page_count"] == 3


# ============================================================================
# Chunk Creation Tests
# ============================================================================

@pytest.mark.unit
class TestChunkCreation:

    def test_create_chunks_returns_list(self, processor):
        """v2.10.4: _create_chunks now returns
        ``{"chunks": [...], "dropped_low_quality": int}``. Chunks list
        shape unchanged."""
        mock_chunk = MagicMock()
        mock_chunk.text = "Sample text content"
        mock_chunk.meta = MagicMock()
        mock_chunk.meta.headings = ["Chapter 1"]
        mock_chunk.meta.doc_items = []

        processor._chunker = MagicMock()
        processor._chunker.chunk.return_value = [mock_chunk]

        result = processor._create_chunks(MagicMock())

        assert result["dropped_low_quality"] == 0
        chunks = result["chunks"]
        assert len(chunks) == 1
        assert chunks[0]["text"] == "Sample text content"
        assert chunks[0]["chunk_index"] == 0
        assert "metadata" in chunks[0]

    def test_create_chunks_extracts_headings(self, processor):
        mock_chunk = MagicMock()
        mock_chunk.text = "Content"
        mock_chunk.meta.headings = ["Introduction", "Background"]
        mock_chunk.meta.doc_items = []

        processor._chunker = MagicMock()
        processor._chunker.chunk.return_value = [mock_chunk]

        result = processor._create_chunks(MagicMock())

        chunks = result["chunks"]
        assert chunks[0]["metadata"]["headings"] == ["Introduction", "Background"]

    def test_create_chunks_fallback_on_error(self, processor):
        """Falls back to simple_chunk when chunking fails."""
        mock_doc = MagicMock()
        mock_doc.export_to_text.return_value = "Hello world. This is a test."

        processor._chunker = MagicMock()
        processor._chunker.chunk.side_effect = Exception("chunking error")

        with patch("services.document_processor.settings") as mock_s:
            mock_s.rag_chunk_size = 512
            mock_s.rag_chunk_overlap = 50
            result = processor._create_chunks(mock_doc)

        chunks = result["chunks"]
        assert len(chunks) >= 1
        assert chunks[0]["text"] == "Hello world. This is a test."

    def test_get_headings_no_meta(self, processor):
        mock_chunk = MagicMock(spec=[])  # No attributes
        assert processor._get_headings(mock_chunk) == []

    def test_get_chunk_type_default_paragraph(self, processor):
        mock_chunk = MagicMock(spec=[])
        assert processor._get_chunk_type(mock_chunk) == "paragraph"

    def test_get_page_number_none_when_no_prov(self, processor):
        mock_chunk = MagicMock(spec=[])
        assert processor._get_page_number(mock_chunk) is None


# ============================================================================
# Simple Chunk Fallback Tests
# ============================================================================

@pytest.mark.unit
class TestSimpleChunk:

    def test_simple_chunk_splits_text(self, processor):
        """Simple chunking splits long text into pieces."""
        with patch("services.document_processor.settings") as mock_s:
            mock_s.rag_chunk_size = 10  # ~40 chars per chunk
            mock_s.rag_chunk_overlap = 2  # ~8 chars overlap

            text = "A" * 100  # 100 chars
            chunks = processor._simple_chunk(text)

        assert len(chunks) > 1
        for chunk in chunks:
            assert chunk["text"]
            assert "chunk_index" in chunk
            assert chunk["metadata"]["chunk_type"] == "paragraph"

    def test_simple_chunk_empty_text(self, processor):
        with patch("services.document_processor.settings") as mock_s:
            mock_s.rag_chunk_size = 512
            mock_s.rag_chunk_overlap = 50
            chunks = processor._simple_chunk("")

        assert chunks == []

    def test_simple_chunk_short_text(self, processor):
        """Short text results in a single chunk."""
        with patch("services.document_processor.settings") as mock_s:
            mock_s.rag_chunk_size = 512
            mock_s.rag_chunk_overlap = 50
            chunks = processor._simple_chunk("Short text.")

        assert len(chunks) == 1
        assert chunks[0]["text"] == "Short text."
        assert chunks[0]["chunk_index"] == 0

    def test_simple_chunk_breaks_at_sentence(self, processor):
        """Prefers to break at sentence boundaries."""
        with patch("services.document_processor.settings") as mock_s:
            mock_s.rag_chunk_size = 10  # ~40 chars
            mock_s.rag_chunk_overlap = 2

            text = "First sentence. Second sentence. Third sentence."
            chunks = processor._simple_chunk(text)

        # First chunk should end at a period
        assert chunks[0]["text"].endswith(".")


# ============================================================================
# Process Document Tests
# ============================================================================

@pytest.mark.unit
class TestProcessDocument:

    @pytest.mark.asyncio
    async def test_process_nonexistent_file(self, processor):
        """Non-existent file returns failed status."""
        processor._initialized = True
        processor._converter = MagicMock()
        processor._chunker = MagicMock()

        result = await processor.process_document("/nonexistent/file.pdf")

        assert result["status"] == "failed"
        # The error has to NAME the missing path -- that is the intent. The
        # wording moved from German to English on 2026-10-30 with the
        # source-language pass; the assertion follows the intent, not the
        # old wording.
        assert "not found" in result["error"]
        assert "/nonexistent/file.pdf" in result["error"]
        assert result["chunks"] == []

    @pytest.mark.asyncio
    async def test_process_document_conversion_failure(self, processor, tmp_path):
        """Failed conversion returns failed status."""
        test_file = tmp_path / "bad.pdf"
        test_file.write_bytes(b"not a real pdf")

        processor._initialized = True
        processor._converter = MagicMock()
        processor._converter.convert.return_value = None
        processor._chunker = MagicMock()

        # Mock _convert_document directly since it's called via executor
        processor._convert_document = MagicMock(return_value=None)

        result = await processor.process_document(str(test_file))

        assert result["status"] == "failed"

    @pytest.mark.asyncio
    async def test_process_document_exception(self, processor, tmp_path):
        """Exception during processing returns failed status."""
        test_file = tmp_path / "error.pdf"
        test_file.write_bytes(b"content")

        processor._ensure_initialized = MagicMock(side_effect=RuntimeError("Docling crash"))

        result = await processor.process_document(str(test_file))

        assert result["status"] == "failed"
        assert "Docling crash" in result["error"]


# ============================================================================
# OCR / Garbled Text Detection Tests
# ============================================================================

@pytest.mark.unit
class TestIsTextGarbled:
    """Tests for _is_text_garbled() static method."""

    def test_normal_text_not_garbled(self):
        """Normal text with ~20% spaces is not garbled."""
        text = "Das ist ein normaler Text mit genug Leerzeichen zwischen den Wörtern."
        assert DocumentProcessor._is_text_garbled(text) is False

    def test_garbled_text_no_spaces(self):
        """Text with almost no spaces (< 3%) is detected as garbled."""
        # Simulates: "Umschau,Marktplatz13,65183Wiesbaden" style
        garbled = "UmschauMarktplatz13WiesbadenKundennummer4020545AnsprechpartnerAngelaBockhop"
        assert DocumentProcessor._is_text_garbled(garbled) is True

    def test_short_text_not_garbled(self):
        """Short text (< 50 chars) is never considered garbled."""
        short = "Nospaces"
        assert DocumentProcessor._is_text_garbled(short) is False

    def test_empty_text_not_garbled(self):
        """Empty string returns False."""
        assert DocumentProcessor._is_text_garbled("") is False

    def test_threshold_boundary(self):
        """Text exactly at the 3% space threshold."""
        with patch("services.document_processor.settings") as mock_settings:
            mock_settings.rag_ocr_space_threshold = 0.03
            # 2 spaces in 100 chars = 2% < 3%: garbled
            text_2pct = "a" * 48 + " " + "b" * 49 + " " + "c" * 1
            # Only 2 spaces in 100 chars → space_ratio = 2% < 3%
            assert DocumentProcessor._is_text_garbled(text_2pct) is True

            # 4 spaces in 100 chars = 4% > 3%: not garbled
            text_4pct = "a" * 47 + " " + "b" * 47 + " " + "c" * 2 + " " + "d" * 1 + " "
            assert DocumentProcessor._is_text_garbled(text_4pct) is False


@pytest.mark.unit
class TestForceOcrPath:
    """Tests for the force_ocr parameter in process_document()."""

    @pytest.mark.asyncio
    async def test_force_ocr_uses_ocr_converter(self, tmp_path):
        """force_ocr=True routes to _convert_document_ocr()."""
        test_file = tmp_path / "test.pdf"
        test_file.write_bytes(b"pdf content")

        processor = DocumentProcessor()
        processor._initialized = True
        processor._ocr_converter = MagicMock()
        processor._converter = MagicMock()
        processor._chunker = MagicMock()

        mock_result = MagicMock()
        mock_result.document = MagicMock()
        mock_result.document.export_to_text.return_value = "Test text content"
        processor._convert_document_ocr = MagicMock(return_value=mock_result)
        processor._convert_document = MagicMock(return_value=mock_result)
        processor._create_chunks = MagicMock(return_value={"chunks": [], "dropped_low_quality": 0})
        processor._extract_metadata = MagicMock(return_value={})

        with patch("services.document_processor.settings") as mock_settings:
            # A whole-settings mock: the conversion bound (#1828) must be real numbers.
            mock_settings.rag_conversion_timeout_s = 60.0
            mock_settings.rag_conversion_subprocess_enabled = False
            mock_settings.rag_force_ocr = False
            mock_settings.rag_ocr_auto_detect = False
            mock_settings.rag_ocr_space_threshold = 0.03

            await processor.process_document(str(test_file), force_ocr=True)

        processor._convert_document_ocr.assert_called_once_with(str(test_file))
        processor._convert_document.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_ocr_uses_standard_converter(self, tmp_path):
        """force_ocr=False and rag_force_ocr=False uses standard converter."""
        test_file = tmp_path / "test.pdf"
        test_file.write_bytes(b"pdf content")

        processor = DocumentProcessor()
        processor._initialized = True
        processor._ocr_converter = MagicMock()
        processor._converter = MagicMock()
        processor._chunker = MagicMock()

        mock_result = MagicMock()
        mock_result.document = MagicMock()
        mock_result.document.export_to_text.return_value = "Normal text with spaces here."
        processor._convert_document_ocr = MagicMock(return_value=mock_result)
        processor._convert_document = MagicMock(return_value=mock_result)
        processor._create_chunks = MagicMock(return_value={"chunks": [], "dropped_low_quality": 0})
        processor._extract_metadata = MagicMock(return_value={})

        with patch("services.document_processor.settings") as mock_settings:
            # A whole-settings mock: the conversion bound (#1828) must be real numbers.
            mock_settings.rag_conversion_timeout_s = 60.0
            mock_settings.rag_conversion_subprocess_enabled = False
            mock_settings.rag_force_ocr = False
            mock_settings.rag_ocr_auto_detect = False
            mock_settings.rag_ocr_space_threshold = 0.03

            await processor.process_document(str(test_file), force_ocr=False)

        processor._convert_document.assert_called_once_with(str(test_file))
        processor._convert_document_ocr.assert_not_called()

    @pytest.mark.asyncio
    async def test_global_rag_force_ocr_setting(self, tmp_path):
        """rag_force_ocr=True in config triggers OCR even without force_ocr param."""
        test_file = tmp_path / "test.pdf"
        test_file.write_bytes(b"pdf content")

        processor = DocumentProcessor()
        processor._initialized = True
        processor._ocr_converter = MagicMock()
        processor._converter = MagicMock()
        processor._chunker = MagicMock()

        mock_result = MagicMock()
        mock_result.document = MagicMock()
        processor._convert_document_ocr = MagicMock(return_value=mock_result)
        processor._convert_document = MagicMock(return_value=mock_result)
        processor._create_chunks = MagicMock(return_value={"chunks": [], "dropped_low_quality": 0})
        processor._extract_metadata = MagicMock(return_value={})

        with patch("services.document_processor.settings") as mock_settings:
            # A whole-settings mock: the conversion bound (#1828) must be real numbers.
            mock_settings.rag_conversion_timeout_s = 60.0
            mock_settings.rag_conversion_subprocess_enabled = False
            mock_settings.rag_force_ocr = True
            mock_settings.rag_ocr_auto_detect = False
            mock_settings.rag_ocr_space_threshold = 0.03

            await processor.process_document(str(test_file), force_ocr=False)

        # Global config overrides force_ocr=False
        processor._convert_document_ocr.assert_called_once()
        processor._convert_document.assert_not_called()


# ---------------------------------------------------------------------------
# OCR engine switch (rag_ocr_engine) — force_full_page_ocr converter
# ---------------------------------------------------------------------------

def _build_ocr_opts(engine, *, cli_present=True, cli_langs_ok=True, tesserocr_present=True):
    """Invoke DocumentProcessor._build_full_page_ocr_options with mocked docling option
    classes and a mocked tesseract RUNTIME (CLI binary + deu/eng traineddata, and the
    tesserocr binding). Returns the ``(label, kwargs)`` sentinel produced by the selected
    option constructor. The fail-safe hinges on real availability — the option classes
    always construct, so mocking them alone must NOT be enough to select tesseract."""
    mod = sys.modules["docling.datamodel.pipeline_options"]

    def _mk(label):
        return lambda **kwargs: (label, kwargs)

    def _find_spec(name):
        return object() if (name == "tesserocr" and tesserocr_present) else None

    with patch.object(mod, "EasyOcrOptions", _mk("easyocr"), create=True), \
         patch.object(mod, "TesseractCliOcrOptions", _mk("tess_cli"), create=True), \
         patch.object(mod, "TesseractOcrOptions", _mk("tess_bind"), create=True), \
         patch("shutil.which", lambda name: "/usr/bin/tesseract" if cli_present else None), \
         patch("importlib.util.find_spec", _find_spec), \
         patch.object(DocumentProcessor, "_tesseract_cli_has_langs",
                      staticmethod(lambda: cli_langs_ok)), \
         patch("services.document_processor.settings") as s:
        s.rag_ocr_engine = engine
        return DocumentProcessor()._build_full_page_ocr_options()


@pytest.mark.unit
def test_ocr_engine_tesseract_prefers_cli():
    label, kwargs = _build_ocr_opts("tesseract", cli_present=True, cli_langs_ok=True)
    assert label == "tess_cli"
    assert kwargs == {"lang": ["deu", "eng"], "force_full_page_ocr": True}


@pytest.mark.unit
def test_ocr_engine_tesseract_falls_back_to_binding_without_cli():
    # No CLI, but the tesserocr binding is importable -> binding variant.
    label, kwargs = _build_ocr_opts("tesseract", cli_present=False, tesserocr_present=True)
    assert label == "tess_bind"
    assert kwargs == {"lang": ["deu", "eng"], "force_full_page_ocr": True}


@pytest.mark.unit
def test_ocr_engine_tesseract_cli_missing_langs_fails_safe():
    # CLI binary present but deu/eng traineddata missing AND no binding -> EasyOcr.
    label, _kwargs = _build_ocr_opts(
        "tesseract", cli_present=True, cli_langs_ok=False, tesserocr_present=False
    )
    assert label == "easyocr"


@pytest.mark.unit
def test_ocr_engine_tesseract_fails_safe_to_easyocr_when_runtime_absent():
    # tesseract selected but NO CLI and NO binding -> must fail safe to EasyOcr
    # (regression guard: the options classes construct even without the runtime).
    label, kwargs = _build_ocr_opts("tesseract", cli_present=False, tesserocr_present=False)
    assert label == "easyocr"
    assert kwargs["lang"] == ["de", "en"]
    assert kwargs["force_full_page_ocr"] is True


@pytest.mark.unit
def test_ocr_engine_easyocr_legacy():
    label, kwargs = _build_ocr_opts("easyocr")
    assert label == "easyocr"
    assert kwargs == {"lang": ["de", "en"], "force_full_page_ocr": True}


@pytest.mark.unit
@pytest.mark.parametrize("engine", ["easyocr", "tesseract"])
def test_ocr_options_construct_against_the_installed_docling(engine, monkeypatch):
    """The tests above replace the options classes with recorders, so they cannot
    see a keyword the installed docling refuses. This one builds the REAL class:
    docling's options models forbid unknown keys, and a removed field once made
    the EasyOcr fallback raise in production while every mocked test stayed green."""
    pytest.importorskip("docling.datamodel.pipeline_options")
    from services import document_processor as dp

    monkeypatch.setattr(dp.settings, "rag_ocr_engine", engine)
    processor = dp.DocumentProcessor()
    if engine == "easyocr":
        options = processor._build_full_page_ocr_options()
        assert type(options).__name__ == "EasyOcrOptions"
        assert list(options.lang) == ["de", "en"]
    else:
        # Whatever the runtime offers here, each Tesseract variant must construct.
        from docling.datamodel.pipeline_options import TesseractCliOcrOptions, TesseractOcrOptions

        for cls in (TesseractCliOcrOptions, TesseractOcrOptions):
            assert list(cls(lang=["deu", "eng"], force_full_page_ocr=True).lang) == ["deu", "eng"]
        assert processor._build_full_page_ocr_options() is not None


# ── VLM re-OCR fallback (rotated/poor scans that Tesseract garbles) ──────────

import pytest as _pytest

_VLM_GARBLE = (
    "Rechnung KIJ Betrag Bez:-ihl unq Maa KNr lUGB Datum i;5.Lei "
    "Nummer fff torC:a Summe Hqrq:nt Konto Aut:r Beleg Nmm:r Karte Nrq"
)
_VLM_CLEAN = (
    "Sehr geehrte Damen und Herren, anbei die Rechnung fuer den Monat Mai. "
    "Der Gesamtbetrag betraegt 149 Euro und ist in vierzehn Tagen zu zahlen."
)


def _stub_pages(dp, images, render_log=None):
    """Stub the per-page renderer: ``images`` are the rendered pages (empty list =
    page count unknown); ``render_log`` collects the rendered page indices."""
    dp._page_count = lambda fp: len(images)

    def _render(fp, idx):
        if render_log is not None:
            render_log.append(idx)
        return images[idx]

    dp._render_page_b64 = _render


class _FakeVision:
    def __init__(self, text):
        self._t = text

    async def extract_text_from_image(self, img):
        return self._t


@_pytest.mark.unit
@_pytest.mark.asyncio
async def test_vlm_fallback_noop_when_disabled(monkeypatch):
    from utils.config import settings

    monkeypatch.setattr(settings, "ocr_vlm_fallback_enabled", False)
    dp = DocumentProcessor()
    rendered = []
    _stub_pages(dp, ["img"], rendered)

    assert await dp._vlm_ocr_fallback("/x.pdf", _VLM_GARBLE) is None
    assert rendered == []  # never renders / calls the VLM when off


@_pytest.mark.unit
@_pytest.mark.asyncio
async def test_vlm_fallback_skips_when_ocr_already_good(monkeypatch):
    from utils.config import settings

    monkeypatch.setattr(settings, "ocr_vlm_fallback_enabled", True)
    dp = DocumentProcessor()
    rendered = []
    _stub_pages(dp, ["img"], rendered)
    dp._ollama_service = _FakeVision(_VLM_CLEAN)

    assert await dp._vlm_ocr_fallback("/x.pdf", _VLM_CLEAN) is None
    assert rendered == []  # OCR scored fine → no VLM


@_pytest.mark.unit
@_pytest.mark.asyncio
async def test_vlm_fallback_replaces_garbled_ocr_with_better_text(monkeypatch):
    from utils.config import settings

    monkeypatch.setattr(settings, "ocr_vlm_fallback_enabled", True)
    dp = DocumentProcessor()
    _stub_pages(dp, ["img"])
    dp._ollama_service = _FakeVision(_VLM_CLEAN)

    assert (await dp._vlm_ocr_fallback("/x.pdf", _VLM_GARBLE)).text == _VLM_CLEAN


@_pytest.mark.unit
@_pytest.mark.asyncio
async def test_extract_text_only_returns_the_vlm_text(monkeypatch, tmp_path):
    """extract_text_only (Paperless audit re-OCR, chat upload) is the second
    caller of the fallback. It must use the transcription's TEXT: slicing the
    VlmTranscription object raised, and the except turned an accepted VLM
    recovery into None (no text at all)."""
    from types import SimpleNamespace

    from utils.config import settings

    monkeypatch.setattr(settings, "ocr_vlm_fallback_enabled", True)
    monkeypatch.setattr(settings, "rag_force_ocr", False)
    monkeypatch.setattr(settings, "rag_ocr_auto_detect", False)
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    dp = DocumentProcessor()
    dp._ensure_initialized = lambda: None
    dp._convert_document = lambda fp: SimpleNamespace(
        document=SimpleNamespace(export_to_text=lambda: _VLM_GARBLE)
    )
    _stub_pages(dp, ["img"])
    dp._ollama_service = _FakeVision(_VLM_CLEAN)

    assert await dp.extract_text_only(str(pdf)) == _VLM_CLEAN


@_pytest.mark.unit
@_pytest.mark.asyncio
async def test_vlm_fallback_keeps_ocr_when_vlm_not_better(monkeypatch):
    """If the VLM output isn't strictly better, keep the OCR text (no regression)."""
    from utils.config import settings

    monkeypatch.setattr(settings, "ocr_vlm_fallback_enabled", True)
    dp = DocumentProcessor()
    _stub_pages(dp, ["img"])
    dp._ollama_service = _FakeVision(_VLM_GARBLE)  # VLM also garbage

    assert await dp._vlm_ocr_fallback("/x.pdf", _VLM_GARBLE) is None


class _FakeVisionGate:
    """Vision svc that also answers the LM gibberish gate; keyed by text prefix."""

    def __init__(self, vlm_out, gibberish_prefix):
        self._vlm = vlm_out
        self._pfx = gibberish_prefix

    async def extract_text_from_image(self, img):
        return self._vlm

    async def is_ocr_gibberish(self, text):
        return text.startswith(self._pfx)


@_pytest.mark.unit
@_pytest.mark.asyncio
async def test_vlm_fallback_gibberish_gate_triggers_on_pseudo_word_garble(monkeypatch):
    """Style-2 garble scores OK by char stats but the LM gate flags it → VLM used."""
    from utils.config import settings

    monkeypatch.setattr(settings, "ocr_vlm_fallback_enabled", True)
    monkeypatch.setattr(settings, "ocr_vlm_gibberish_gate_enabled", True)
    dp = DocumentProcessor()
    _stub_pages(dp, ["img"])
    # pronounceable pseudo-words: garble_ratio ~0 → score_ocr_quality would pass it
    style2 = "ZOGEOLONIGGY bunaorstaoyuy NMCVAUN MOUYBOS aul Tuo readable looking here"
    vlm_out = "Bezahlung MasterCard Betrag Gesamt Rechnung Nummer Datum Kunde Steuer"
    dp._ollama_service = _FakeVisionGate(vlm_out, gibberish_prefix="ZOGEO")

    assert (await dp._vlm_ocr_fallback("/x.pdf", style2)).text == vlm_out


@_pytest.mark.unit
@_pytest.mark.asyncio
async def test_vlm_fallback_gate_skips_readable_text(monkeypatch):
    """Gate on + char score OK + LM says readable → no render, no VLM."""
    from utils.config import settings

    monkeypatch.setattr(settings, "ocr_vlm_fallback_enabled", True)
    monkeypatch.setattr(settings, "ocr_vlm_gibberish_gate_enabled", True)
    dp = DocumentProcessor()
    rendered = []
    _stub_pages(dp, ["img"], rendered)
    dp._ollama_service = _FakeVisionGate("x", gibberish_prefix="ZZZ_NEVER")
    clean = "Bezahlung MasterCard Betrag Gesamt Rechnung Nummer Datum Kunde Steuer heute"

    assert await dp._vlm_ocr_fallback("/x.pdf", clean) is None
    assert rendered == []
