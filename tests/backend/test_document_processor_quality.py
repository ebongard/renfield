"""Per-chunk OCR-quality gate at ingestion (v2.10.4).

Covers the chunker-layer filter, the per-chunk-rate re-OCR trigger,
the already-forced short-circuit, and the return-shape change of
``DocumentProcessor._create_chunks``. The ingester-layer filter
(``RAGService._ingest_flat`` / ``_ingest_parent_child``) is tested in
``test_rag_service_quality.py`` — keeping the chunker and ingester
concerns in separate files because they're separate subsystems.

Mocks docling everywhere (the chunker iterator + the converters); we
test our filter and trigger logic, not docling's chunking.
"""
from __future__ import annotations

import sys
from unittest.mock import MagicMock, patch

import pytest

# Same docling-stub dance as the existing test_document_processor.py.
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
    if _mod in sys.modules:
        continue
    try:
        _importlib.import_module(_mod)
    except Exception:
        sys.modules[_mod] = MagicMock()


from services.document_processor import DocumentProcessor
from services.schicht_a_windowing import TEXT_LAYER_MARKER

# ---- shared fixtures ------------------------------------------------------

def _mock_chunk(text: str, idx: int = 0):
    """Build a docling-shaped chunk mock with a `.text` attribute."""
    c = MagicMock()
    c.text = text
    c.meta = MagicMock()
    c.meta.headings = []
    return c


@pytest.fixture
def processor():
    p = DocumentProcessor()
    # Skip the lazy-init of docling — we set the chunker by hand.
    p._initialized = True
    p._chunker = MagicMock()
    return p


# Real garbage from the production document_chunks table (v2.10.3 sample).
GARBAGE_CHUNK = "- r . : ■ { - n ; ; : t » - , : :' r ' ● r : ; '\nydl .'-Ti'"
CLEAN_CHUNK = (
    "Greta mag Maracujas und Ananas. Sie isst diese Fruechte fast jeden "
    "Morgen zum Fruehstueck mit Joghurt."
)


# ============================================================ chunker filter
class TestCreateChunksFiltersGarbage:
    def test_returns_new_shape_with_drop_count(self, processor):
        processor._chunker.chunk.return_value = iter([
            _mock_chunk(CLEAN_CHUNK, 0),
        ])
        result = processor._create_chunks(MagicMock())
        assert isinstance(result, dict)
        assert "chunks" in result
        assert "dropped_low_quality" in result
        assert result["dropped_low_quality"] == 0
        assert len(result["chunks"]) == 1
        assert result["chunks"][0]["text"] == CLEAN_CHUNK

    def test_drops_garbage_chunks(self, processor):
        processor._chunker.chunk.return_value = iter([
            _mock_chunk(GARBAGE_CHUNK, 0),
            _mock_chunk(CLEAN_CHUNK, 1),
            _mock_chunk(GARBAGE_CHUNK, 2),
        ])
        result = processor._create_chunks(MagicMock())
        assert result["dropped_low_quality"] == 2
        assert len(result["chunks"]) == 1
        assert result["chunks"][0]["text"] == CLEAN_CHUNK

    def test_all_garbage_returns_empty_chunks(self, processor):
        processor._chunker.chunk.return_value = iter([
            _mock_chunk(GARBAGE_CHUNK, 0),
            _mock_chunk(GARBAGE_CHUNK, 1),
        ])
        result = processor._create_chunks(MagicMock())
        assert result["chunks"] == []
        assert result["dropped_low_quality"] == 2

    def test_empty_text_passes_through(self, processor):
        """Empty/short text is NOT flagged by is_low_quality_text
        (length floor). Such chunks survive _create_chunks and get
        dropped later by the ingester's blank-text check."""
        processor._chunker.chunk.return_value = iter([
            _mock_chunk("", 0),
            _mock_chunk("hi", 1),
        ])
        result = processor._create_chunks(MagicMock())
        assert result["dropped_low_quality"] == 0
        assert len(result["chunks"]) == 2

    def test_warning_log_on_drop(self, processor, caplog):
        import logging
        caplog.set_level(logging.WARNING)
        processor._chunker.chunk.return_value = iter([
            _mock_chunk(GARBAGE_CHUNK, 0),
        ])
        with patch("services.document_processor.logger") as mock_logger:
            processor._create_chunks(MagicMock())
            assert mock_logger.warning.called
            call_msg = mock_logger.warning.call_args.args[0]
            assert "OCR-quality drop" in call_msg
            assert "chunk_idx=0" in call_msg
            assert "preview=" in call_msg


# ===================================================== process_document path
@pytest.mark.asyncio
class TestProcessDocumentReOCRTrigger:
    """The per-chunk-rate trigger: when too many chunks fail the quality
    gate, re-convert with force_full_page_ocr. Mocks the docling
    converters; only tests our trigger + short-circuit logic."""

    async def _setup_processor(self, processor, *, first_chunks, second_chunks=None):
        """Wire both converters to succeed and have the chunker emit
        ``first_chunks`` on its 1st invocation, ``second_chunks`` on its
        2nd. Whether the code calls `_convert_document` or
        `_convert_document_ocr` first depends on whether force_ocr is
        on — both return a valid result object so the next stage runs."""
        result_doc = MagicMock()
        result_doc.document = MagicMock()
        result_doc.document.export_to_text = MagicMock(return_value="x" * 100)
        result_obj = MagicMock(document=result_doc.document)

        # Chunker side-effect: first call → first_chunks, later → second_chunks.
        chunk_calls = {"n": 0}

        def chunk_side_effect(d):
            chunk_calls["n"] += 1
            if chunk_calls["n"] == 1:
                return iter([_mock_chunk(t, i) for i, t in enumerate(first_chunks)])
            return iter([_mock_chunk(t, i) for i, t in enumerate(second_chunks or [])])

        processor._chunker.chunk.side_effect = chunk_side_effect

        # Both converters return a successful result object; the test
        # asserts on call_count to verify which path was taken.
        processor._convert_document = MagicMock(return_value=result_obj)
        processor._convert_document_ocr = MagicMock(return_value=result_obj)

        # _extract_metadata returns a placeholder.
        processor._extract_metadata = MagicMock(
            return_value={"title": "t", "file_type": "pdf"}
        )

    async def test_trigger_fires_when_drop_rate_high(
        self, processor, tmp_path, monkeypatch
    ):
        """First pass: 3/4 garbage (75%) → trigger fires → re-convert
        returns 4/4 clean → success."""
        f = tmp_path / "doc.pdf"
        f.write_bytes(b"%PDF-1.4")

        await self._setup_processor(
            processor,
            first_chunks=[GARBAGE_CHUNK, GARBAGE_CHUNK, GARBAGE_CHUNK, CLEAN_CHUNK],
            second_chunks=[CLEAN_CHUNK, CLEAN_CHUNK, CLEAN_CHUNK, CLEAN_CHUNK],
        )
        # Disable the legacy doc-level _is_text_garbled path so we
        # isolate the per-chunk trigger.
        monkeypatch.setattr(
            "services.document_processor.settings.rag_ocr_auto_detect", False
        )

        result = await processor.process_document(str(f), force_ocr=False)

        assert result["status"] == "completed"
        assert len(result["chunks"]) == 4
        processor._convert_document_ocr.assert_called_once()

    async def test_already_forced_short_circuits_to_failed(
        self, processor, tmp_path, monkeypatch
    ):
        """force_ocr=True input + bad result → fail fast with the
        distinct error_message. No second re-conversion."""
        f = tmp_path / "doc.pdf"
        f.write_bytes(b"%PDF-1.4")

        await self._setup_processor(
            processor,
            first_chunks=[GARBAGE_CHUNK, GARBAGE_CHUNK, GARBAGE_CHUNK, CLEAN_CHUNK],
        )
        monkeypatch.setattr(
            "services.document_processor.settings.rag_ocr_auto_detect", False
        )

        result = await processor.process_document(str(f), force_ocr=True)

        assert result["status"] == "failed"
        assert result["error"] == "ocr_quality_low_after_forced_ocr"
        # _convert_document_ocr was called ONCE (the initial conversion
        # because force_ocr=True picks the OCR path); the retry
        # short-circuit prevents a second call.
        assert processor._convert_document_ocr.call_count == 1
        # And the cheap _convert_document was never called.
        processor._convert_document.assert_not_called()

    async def test_second_pass_still_bad_marks_failed(
        self, processor, tmp_path, monkeypatch
    ):
        """First pass bad, retry with force_full_page_ocr, second pass
        STILL bad → status=failed with error_message='ocr_quality_low'."""
        f = tmp_path / "doc.pdf"
        f.write_bytes(b"%PDF-1.4")

        await self._setup_processor(
            processor,
            first_chunks=[GARBAGE_CHUNK, GARBAGE_CHUNK, GARBAGE_CHUNK, CLEAN_CHUNK],
            second_chunks=[GARBAGE_CHUNK, GARBAGE_CHUNK, GARBAGE_CHUNK, CLEAN_CHUNK],
        )
        monkeypatch.setattr(
            "services.document_processor.settings.rag_ocr_auto_detect", False
        )

        result = await processor.process_document(str(f), force_ocr=False)

        assert result["status"] == "failed"
        assert result["error"] == "ocr_quality_low"
        assert processor._convert_document_ocr.call_count == 1

    async def test_trigger_does_not_fire_below_threshold(
        self, processor, tmp_path, monkeypatch
    ):
        """1/4 garbage (25%) is below the 30% default → no retry."""
        f = tmp_path / "doc.pdf"
        f.write_bytes(b"%PDF-1.4")

        await self._setup_processor(
            processor,
            first_chunks=[
                CLEAN_CHUNK, CLEAN_CHUNK, CLEAN_CHUNK, GARBAGE_CHUNK,
            ],
        )
        monkeypatch.setattr(
            "services.document_processor.settings.rag_ocr_auto_detect", False
        )

        result = await processor.process_document(str(f), force_ocr=False)

        assert result["status"] == "completed"
        assert len(result["chunks"]) == 3  # 1 dropped
        processor._convert_document_ocr.assert_not_called()

    async def test_retry_converter_failure_marks_doc_failed(
        self, processor, tmp_path, monkeypatch
    ):
        """When the per-chunk-rate trigger fires and _convert_document_ocr
        returns None (the documented failure return), the function MUST
        return status='failed' with a distinct error_message — NOT fall
        through to the success path with the original bad chunks.

        Distinct from test_second_pass_still_bad_marks_failed: that one
        covers \"retry succeeded but produced still-bad chunks\". This one
        covers \"retry converter itself failed\". Different error_message
        because the operator-side remediation differs (engine swap vs.
        threshold tune)."""
        f = tmp_path / "doc.pdf"
        f.write_bytes(b"%PDF-1.4")

        # First call returns clean obj for the initial conversion;
        # second call (the retry) returns None to simulate converter
        # failure.
        result_doc = MagicMock()
        result_doc.document = MagicMock()
        result_doc.document.export_to_text = MagicMock(return_value="x" * 100)
        result_obj = MagicMock(document=result_doc.document)

        processor._chunker.chunk.return_value = iter(
            [_mock_chunk(t, i) for i, t in enumerate(
                [GARBAGE_CHUNK, GARBAGE_CHUNK, GARBAGE_CHUNK, CLEAN_CHUNK]
            )]
        )
        processor._convert_document = MagicMock(return_value=result_obj)
        processor._convert_document_ocr = MagicMock(return_value=None)  # the bug surface
        processor._extract_metadata = MagicMock(
            return_value={"title": "t", "file_type": "pdf"}
        )
        monkeypatch.setattr(
            "services.document_processor.settings.rag_ocr_auto_detect", False
        )

        result = await processor.process_document(str(f), force_ocr=False)

        assert result["status"] == "failed"
        assert result["error"] == "ocr_retry_conversion_failed"
        # Chunks should NOT be the original garbage — empty list per
        # the failure shape (we threw them out, not ingested).
        assert result["chunks"] == []
        # Sanity: the converter was called exactly once for retry.
        assert processor._convert_document_ocr.call_count == 1

    async def test_first_converter_failure_is_a_stable_code(
        self, processor, tmp_path, monkeypatch
    ):
        """The FIRST conversion returning None reports a stable code like its
        siblings (`ocr_quality_low`, `ocr_retry_conversion_failed`), not a
        sentence: the value reaches `error_message` and the Knowledge page.
        It used to be German prose while the neighbouring branch was English
        -- one public field in two languages."""
        f = tmp_path / "doc.pdf"
        f.write_bytes(b"%PDF-1.4")
        processor._convert_document = MagicMock(return_value=None)
        monkeypatch.setattr(
            "services.document_processor.settings.rag_force_ocr", False
        )

        result = await processor.process_document(str(f), force_ocr=False)

        assert result["status"] == "failed"
        assert result["error"] == "conversion_failed"
        assert result["chunks"] == []


# ============================== text-layer-chunk path (hybrid-PDF OOM/degrade fix)
@pytest.mark.asyncio
class TestProcessDocumentTextLayerChunkPath:
    """When the per-chunk trigger fires but a poppler text layer is USABLE, the
    Docling garbage is a font-decode failure (subsetted no-ToUnicode font), NOT a
    scan. We chunk from the text layer and SKIP force-OCR — recovering positioned
    tokens into the chunks AND avoiding the OOM-prone double conversion."""

    def _wire(self, processor, *, first_chunks, text_layer, tl_usable, second_chunks=None):
        result_obj = MagicMock()
        result_obj.document = MagicMock()
        result_obj.document.export_to_text = MagicMock(return_value="garbage docling export")
        calls = {"n": 0}

        def chunk_side_effect(d):
            calls["n"] += 1
            picked = first_chunks if calls["n"] == 1 else (second_chunks or [])
            return iter([_mock_chunk(t, i) for i, t in enumerate(picked)])

        processor._chunker.chunk.side_effect = chunk_side_effect
        processor._convert_document = MagicMock(return_value=result_obj)
        processor._convert_document_ocr = MagicMock(return_value=result_obj)
        processor._extract_metadata = MagicMock(
            return_value={"title": "t", "file_type": "pdf", "page_count": 1}
        )
        # Shadow the static/class methods on the instance to isolate the decision.
        processor.extract_text_layer = MagicMock(return_value=text_layer)
        processor.assess_text_layer_quality = MagicMock(
            return_value=(tl_usable, "usable" if tl_usable else "garbled")
        )

    async def test_usable_text_layer_chunks_from_poppler_and_skips_ocr(
        self, processor, tmp_path, monkeypatch
    ):
        """3/4 Docling garbage (trigger fires) + usable poppler text layer →
        chunk from the text layer, ocr_engine='poppler_text_layer', and the
        degrading force-OCR pass is NOT run. Recovered tokens land in the CHUNKS
        (not just field_text)."""
        f = tmp_path / "hybrid.pdf"
        f.write_bytes(b"%PDF-1.4")
        clean = (
            "Finanzverwaltung NRW Muenster. Ihre Steuernummer: 114/5876/5293. "
            "Datum: 17.04.2026. Frist zur Aktivierung: 23.07.2026. " * 4
        )
        self._wire(
            processor,
            first_chunks=[GARBAGE_CHUNK, GARBAGE_CHUNK, GARBAGE_CHUNK, CLEAN_CHUNK],
            text_layer=clean,
            tl_usable=True,
        )
        monkeypatch.setattr(
            "services.document_processor.settings.rag_ocr_auto_detect", False
        )

        result = await processor.process_document(str(f), force_ocr=False)

        assert result["status"] == "completed"
        assert result["ocr_engine"] == "poppler_text_layer"
        # The whole point: NO degrading force-OCR pass.
        processor._convert_document_ocr.assert_not_called()
        joined = " ".join(c["text"] for c in result["chunks"])
        assert "114/5876/5293" in joined          # recovered token now retrievable in CHUNKS
        assert "23.07.2026" in joined             # the dropped deadline date too
        assert "114/5876/5293" in result["field_text"]

    async def test_call_site_passes_high_drop_rate_on_text_layer_path(
        self, processor, tmp_path, monkeypatch
    ):
        """Second half of the coverage fix: when the text-layer short-circuit is
        taken but the text layer ITSELF is garbled (usable-but-garbled), the
        call-site `_final_drop_rate` fed into the VLM fallback is high (>0.7).
        Bypass the VLM to capture exactly what process_document passes."""
        f = tmp_path / "garbled_layer.pdf"
        f.write_bytes(b"%PDF-1.4")
        garbled_layer = "\n\n".join([GARBAGE_CHUNK] * 10)  # usable-but-garbled
        self._wire(
            processor,
            first_chunks=[GARBAGE_CHUNK, GARBAGE_CHUNK, GARBAGE_CHUNK, CLEAN_CHUNK],
            text_layer=garbled_layer,
            tl_usable=True,
        )
        monkeypatch.setattr(
            "services.document_processor.settings.rag_ocr_auto_detect", False
        )
        captured = {}

        async def _fake_vlm(file_path, ocr_text, drop_rate=None):
            captured["drop_rate"] = drop_rate
            return None  # don't alter the result

        processor._vlm_ocr_fallback = _fake_vlm

        await processor.process_document(str(f), force_ocr=False)

        assert captured.get("drop_rate") is not None
        assert captured["drop_rate"] > 0.7  # text-layer path fed a high rate to the VLM

    async def test_unusable_text_layer_still_force_ocrs(
        self, processor, tmp_path, monkeypatch
    ):
        """Trigger fires but NO usable text layer (genuine scan) → the existing
        force_full_page_ocr path runs unchanged."""
        f = tmp_path / "scan.pdf"
        f.write_bytes(b"%PDF-1.4")
        self._wire(
            processor,
            first_chunks=[GARBAGE_CHUNK, GARBAGE_CHUNK, GARBAGE_CHUNK, CLEAN_CHUNK],
            second_chunks=[CLEAN_CHUNK, CLEAN_CHUNK, CLEAN_CHUNK, CLEAN_CHUNK],
            text_layer="",          # scan → no text layer
            tl_usable=False,
        )
        monkeypatch.setattr(
            "services.document_processor.settings.rag_ocr_auto_detect", False
        )

        result = await processor.process_document(str(f), force_ocr=False)

        assert result["status"] == "completed"
        assert result["ocr_engine"] == "docling_full_page_ocr"
        processor._convert_document_ocr.assert_called_once()

    async def test_auto_detect_then_trigger_takes_poppler_path(
        self, processor, tmp_path, monkeypatch
    ):
        """Chained path the OOM leak lived on: the doc-level auto-detect re-OCR
        fires FIRST (binding ocr_result), THEN the per-chunk trigger fires on the
        re-OCR'd chunks. With a usable text layer it must still take the poppler
        path — no SECOND force-OCR — and ocr_result must be released before
        gc.collect() (regression guard for the lingering-reference leak)."""
        f = tmp_path / "hybrid.pdf"
        f.write_bytes(b"%PDF-1.4")
        # Word-rich enough to clear the per-chunk quality gate (number-heavy text
        # alone trips the low-wordlike-ratio filter — that's the gate working).
        clean = (
            "Finanzverwaltung NRW Muenster. Ihre Steuernummer lautet "
            "114/5876/5293. Die Frist zur Aktivierung endet am 23.07.2026. " * 4
        )
        # First chunking (of the auto-detect re-OCR'd doc) is 3/4 garbage → trigger.
        self._wire(
            processor,
            first_chunks=[GARBAGE_CHUNK, GARBAGE_CHUNK, GARBAGE_CHUNK, CLEAN_CHUNK],
            text_layer=clean,
            tl_usable=True,
        )
        # Force the doc-level auto-detect branch to fire (binds ocr_result).
        processor._is_text_garbled = MagicMock(return_value=True)
        monkeypatch.setattr(
            "services.document_processor.settings.rag_ocr_auto_detect", True
        )

        result = await processor.process_document(str(f), force_ocr=False)

        assert result["status"] == "completed"
        assert result["ocr_engine"] == "poppler_text_layer"
        # Auto-detect re-OCR'd ONCE; the poppler path must not force-OCR again.
        processor._convert_document_ocr.assert_called_once()
        joined = " ".join(c["text"] for c in result["chunks"])
        assert "114/5876/5293" in joined

    async def test_poppler_path_applies_quality_gate(
        self, processor, tmp_path, monkeypatch
    ):
        """The poppler-chunk path runs the SAME per-chunk quality gate as
        _create_chunks. A text layer the assessor called usable but whose
        _simple_chunk output is low-quality is dropped, and
        chunks_dropped_low_quality reflects it (NOT hardcoded 0) — so this path
        can't ingest spans every other path rejects, and keeps the audit signal."""
        f = tmp_path / "hybrid.pdf"
        f.write_bytes(b"%PDF-1.4")
        self._wire(
            processor,
            first_chunks=[GARBAGE_CHUNK, GARBAGE_CHUNK, GARBAGE_CHUNK, CLEAN_CHUNK],
            text_layer=GARBAGE_CHUNK,   # single low-quality segment
            tl_usable=True,
        )
        monkeypatch.setattr(
            "services.document_processor.settings.rag_ocr_auto_detect", False
        )

        result = await processor.process_document(str(f), force_ocr=False)

        assert result["status"] == "completed"
        assert result["ocr_engine"] == "poppler_text_layer"
        assert result["chunks"] == []                     # garbage span was gated out
        assert result["chunks_dropped_low_quality"] == 1  # honest count, not 0

    async def test_poppler_path_frees_memory_before_chunking(
        self, processor, tmp_path, monkeypatch
    ):
        """OOM regression guard: the trigger path must release the Docling
        conversion via gc.collect() before chunking from the text layer. Patches
        gc.collect and asserts it ran — reverting the free+collect lines (the
        actual memory fix) fails this test instead of silently passing."""
        f = tmp_path / "hybrid.pdf"
        f.write_bytes(b"%PDF-1.4")
        clean = "Steuernummer 114/5876/5293, Frist 23.07.2026. " * 6
        self._wire(
            processor,
            first_chunks=[GARBAGE_CHUNK, GARBAGE_CHUNK, GARBAGE_CHUNK, CLEAN_CHUNK],
            text_layer=clean,
            tl_usable=True,
        )
        collect_spy = MagicMock()
        monkeypatch.setattr("services.document_processor.gc.collect", collect_spy)
        monkeypatch.setattr(
            "services.document_processor.settings.rag_ocr_auto_detect", False
        )

        result = await processor.process_document(str(f), force_ocr=False)

        assert result["ocr_engine"] == "poppler_text_layer"
        collect_spy.assert_called()   # conversion freed before chunking from text


def test_ocr_converter_uses_configured_images_scale(monkeypatch):
    """Wiring guard: the force-OCR converter must apply
    settings.rag_ocr_images_scale, not a hardcoded constant. Captures the
    PdfPipelineOptions the OCR converter is built from and asserts images_scale
    came from settings — reverting line 66 to a literal fails this."""
    import types

    import services.document_processor as dp

    captured = types.SimpleNamespace(opts=None)

    class _Opts:
        def __init__(self):
            self.ocr_options = None
            self.images_scale = None
            captured.opts = self

    # docling may be REAL in the test container, so stub the validating/heavy
    # classes (_ensure_initialized imports them locally) and keep only the
    # line-66 wiring under test: PdfPipelineOptions().images_scale = settings.…
    pipeline_mod = sys.modules["docling.datamodel.pipeline_options"]
    conv_mod = sys.modules["docling.document_converter"]
    chunk_mod = sys.modules["docling.chunking"]
    monkeypatch.setattr(pipeline_mod, "PdfPipelineOptions", _Opts, raising=False)
    monkeypatch.setattr(
        pipeline_mod, "EasyOcrOptions", lambda **k: MagicMock(), raising=False
    )
    monkeypatch.setattr(conv_mod, "PdfFormatOption", MagicMock, raising=False)
    monkeypatch.setattr(conv_mod, "DocumentConverter", MagicMock, raising=False)
    monkeypatch.setattr(chunk_mod, "HybridChunker", MagicMock, raising=False)
    monkeypatch.setattr(dp.settings, "rag_ocr_images_scale", 1.25)

    p = dp.DocumentProcessor()
    p._ensure_initialized()

    assert captured.opts is not None
    assert captured.opts.images_scale == 1.25


def test_images_scale_config_default_within_bounds():
    """OOM knob: the force-OCR raster scale is configurable and defaults to a
    value that keeps the re-conversion within the 6Gi limit."""
    from utils.config import settings

    assert 0.5 <= settings.rag_ocr_images_scale <= 4.0
    assert settings.rag_ocr_images_scale == 1.5


# ---- VLM re-OCR coverage trigger (fix/vlm-ocr-coverage-trigger) ------------
#
# The VLM fallback historically triggered ONLY on the SURVIVING text's char
# score. A "usable-but-garbled" text layer (DATEV letter-spacing) drops most
# chunks, the few survivors score clean, and the VLM was skipped — the doc lost
# ~98% of its content with no recovery. The coverage trigger fires the VLM from
# the page image when the drop-rate is high regardless of the survivor score,
# and a coverage-aware acceptance keeps the fuller VLM transcription.


def _stub_pages(dp, images, render_log=None):
    """Stub the per-page renderer: ``images`` are the rendered pages (empty list =
    page count unknown); ``render_log`` collects the rendered page indices."""
    dp._page_count = lambda fp: len(images)

    def _render(fp, idx):
        if render_log is not None:
            render_log.append(idx)
        return images[idx]

    dp._render_page_b64 = _render


class _FakeOllama:
    def __init__(self, vlm_text, gibberish=False):
        self._vlm = vlm_text
        self._gib = gibberish
        self.extract_calls = 0

    async def extract_text_from_image(self, _img):
        self.extract_calls += 1
        return self._vlm

    async def is_ocr_gibberish(self, _text):
        return self._gib


def _fake_score(text):
    # Marker-based: "GARBAGE" → bad (1), else clean (5). Returns (score, meta).
    return (1, {}) if "GARBAGE" in (text or "") else (5, {})


def _vlm_settings(monkeypatch, *, coverage=0.7, score_thr=2, gibberish=False, enabled=True):
    for k, v in {
        "ocr_vlm_fallback_enabled": enabled,
        "ocr_vlm_fallback_score_threshold": score_thr,
        "ocr_vlm_coverage_drop_threshold": coverage,
        "ocr_vlm_gibberish_gate_enabled": gibberish,
        "ocr_vlm_fallback_max_pages": 3,
    }.items():
        monkeypatch.setattr(f"services.document_processor.settings.{k}", v)
    monkeypatch.setattr("utils.ocr_quality.score_ocr_quality", _fake_score)


class TestVlmCoverageTrigger:
    async def test_coverage_trigger_fires_and_accepts(self, processor, monkeypatch):
        """Survivors score clean, but drop_rate>threshold → VLM runs from the image;
        a FAITHFUL transcription (contains the survivor tokens) + materially longer
        is accepted."""
        _vlm_settings(monkeypatch)
        survivor = "Pflegeversicherung freiwillige Mitglieder Beitrag"
        # Faithful: repeats the survivor content (high token overlap) + recovers more.
        vlm_text = (survivor + " " + "wiederhergestellte Zeile Betrag Euro " * 8).strip()
        processor._ollama_service = _FakeOllama(vlm_text)
        _stub_pages(processor, ["img1"])

        out = await processor._vlm_ocr_fallback("x.pdf", survivor, drop_rate=0.98)

        assert out.text == vlm_text
        assert processor._ollama_service.extract_calls == 1

    async def test_coverage_rejects_hallucination_low_overlap(self, processor, monkeypatch):
        """The HIGH finding: a longer + readable but FABRICATED VLM transcription
        (no survivor-token overlap) must be rejected, not silently replace the
        correct sparse chunks."""
        _vlm_settings(monkeypatch)
        survivor = "Pflegeversicherung Beitrag Steuernummer Mitglied"
        # Fluent, longer, readable — but entirely different content (a hallucination).
        hallucination = "Vollkommen andere erfundene Rechnung Betrag Kaufvertrag " * 8
        processor._ollama_service = _FakeOllama(hallucination)
        _stub_pages(processor, ["img1"])

        out = await processor._vlm_ocr_fallback("x.pdf", survivor, drop_rate=0.98)

        assert out is None  # rejected on low survivor overlap
        assert processor._ollama_service.extract_calls == 1  # VLM DID run, then rejected

    async def test_coverage_much_more_boundary(self, processor, monkeypatch):
        """`much_more` is strict > 1.5×: a VLM text at exactly 1.5× (with full
        overlap) is rejected; just over 1.5× is accepted."""
        _vlm_settings(monkeypatch)
        survivor = "alpha bravo charlie delta"  # 25 chars
        _stub_pages(processor, ["img1"])

        # Exactly 1.5× (len 25 → boundary at 37.5; build 37 ≤ 37.5 → reject even
        # though every survivor token is present).
        at_boundary = (survivor + " echo foxtrot")[:37]
        processor._ollama_service = _FakeOllama(at_boundary)
        assert await processor._vlm_ocr_fallback("x.pdf", survivor, drop_rate=0.98) is None

        # Comfortably over 1.5× with full overlap → accepted.
        over = survivor + " echo foxtrot golf hotel india juliet kilo"
        processor._ollama_service = _FakeOllama(over)
        assert (await processor._vlm_ocr_fallback("x.pdf", survivor, drop_rate=0.98)).text == over

    async def test_no_trigger_when_drop_rate_low(self, processor, monkeypatch):
        """Low drop-rate + clean survivor score → VLM never runs."""
        _vlm_settings(monkeypatch)
        processor._ollama_service = _FakeOllama("should not be used")
        _stub_pages(processor, ["img1"])

        out = await processor._vlm_ocr_fallback("x.pdf", "clean survivor", drop_rate=0.10)

        assert out is None
        assert processor._ollama_service.extract_calls == 0

    async def test_coverage_rejects_when_vlm_not_longer(self, processor, monkeypatch):
        """Coverage triggers, but the VLM text isn't materially longer than the
        survivors → not a coverage gain → rejected."""
        _vlm_settings(monkeypatch)
        long_survivor = "clean survivor text " * 30  # ~600 chars
        processor._ollama_service = _FakeOllama("tiny clean")  # much shorter
        _stub_pages(processor, ["img1"])

        out = await processor._vlm_ocr_fallback("x.pdf", long_survivor, drop_rate=0.95)

        assert out is None  # VLM ran but its output wasn't a coverage improvement
        assert processor._ollama_service.extract_calls == 1  # proves the trigger fired

    async def test_coverage_threshold_zero_disables(self, processor, monkeypatch):
        """coverage_drop_threshold=0 → coverage trigger off; clean survivor → no VLM."""
        _vlm_settings(monkeypatch, coverage=0.0)
        processor._ollama_service = _FakeOllama("should not be used")
        _stub_pages(processor, ["img1"])

        out = await processor._vlm_ocr_fallback("x.pdf", "clean survivor", drop_rate=0.99)

        assert out is None
        assert processor._ollama_service.extract_calls == 0

    async def test_score_trigger_still_works(self, processor, monkeypatch):
        """Legacy path: a garbled survivor (bad score) still triggers + accepts on a
        strictly-better VLM score, independent of drop_rate."""
        _vlm_settings(monkeypatch)
        processor._ollama_service = _FakeOllama("clean recovered text")
        _stub_pages(processor, ["img1"])

        out = await processor._vlm_ocr_fallback("x.pdf", "GARBAGE r . : n ; :", drop_rate=None)

        assert out.text == "clean recovered text"

    async def test_disabled_returns_none(self, processor, monkeypatch):
        _vlm_settings(monkeypatch, enabled=False)
        processor._ollama_service = _FakeOllama("x")
        _stub_pages(processor, ["img1"])
        out = await processor._vlm_ocr_fallback("x.pdf", "clean", drop_rate=0.99)
        assert out is None

    # ---- observability of the previously-SILENT reject branches ---------------
    # A low-coverage doc that triggered the VLM but recovered nothing used to
    # return None with no log, indistinguishable from "never triggered". These
    # assert the reason is now logged (filename only, never doc content).

    async def test_no_images_rendered_logs_skip_reason(self, processor, monkeypatch):
        """Coverage triggers, but page rendering yields no images → the VLM cannot
        run; log the SKIP reason with the trigger context instead of a silent None.

        The module logs via loguru, not stdlib logging, so caplog can't see it —
        patch the module logger (the local convention, see test_warning_log_on_drop)."""
        _vlm_settings(monkeypatch)
        processor._ollama_service = _FakeOllama("unused")
        _stub_pages(processor, [])  # render produced nothing

        with patch("services.document_processor.logger") as mock_logger:
            out = await processor._vlm_ocr_fallback("garbled.pdf", "clean survivor", drop_rate=0.98)

        assert out is None
        assert processor._ollama_service.extract_calls == 0  # VLM never queried
        assert mock_logger.info.called
        msg = " ".join(str(c.args[0]) for c in mock_logger.info.call_args_list)
        assert "no page images rendered" in msg
        assert "garbled.pdf" not in msg  # the file name is content (#1565): its length only
        assert "coverage_bad=True" in msg

    async def test_empty_vlm_text_logs_reason(self, processor, monkeypatch):
        """Images render and the VLM runs, but returns empty text → log the reason
        (VLM produced nothing) instead of a silent None."""
        _vlm_settings(monkeypatch)
        processor._ollama_service = _FakeOllama("")  # VLM returns empty
        _stub_pages(processor, ["img1", "img2"])

        with patch("services.document_processor.logger") as mock_logger:
            out = await processor._vlm_ocr_fallback("garbled.pdf", "clean survivor", drop_rate=0.98)

        assert out is None
        assert processor._ollama_service.extract_calls == 2  # VLM DID run on both pages
        assert mock_logger.info.called
        msg = " ".join(str(c.args[0]) for c in mock_logger.info.call_args_list)
        assert "EMPTY text" in msg
        assert "garbled.pdf" not in msg  # the file name is content (#1565): its length only
        assert "2 page(s)" in msg


class TestTokenOverlap:
    """Direct unit tests for the anti-hallucination survivor-overlap helper."""

    def test_full_overlap(self):
        assert DocumentProcessor._token_overlap("alpha bravo charlie", "alpha bravo charlie delta") == 1.0

    def test_no_overlap(self):
        assert DocumentProcessor._token_overlap("alpha bravo", "xxxx yyyy zzzz") == 0.0

    def test_partial_overlap(self):
        # survivors {alpha,bravo,charlie,delta}; candidate has alpha,bravo → 0.5
        assert DocumentProcessor._token_overlap("alpha bravo charlie delta", "alpha bravo") == 0.5

    def test_empty_survivor_returns_one(self):
        # No survivor tokens to verify → don't block (1.0). Covers the early-return.
        assert DocumentProcessor._token_overlap("", "anything here") == 1.0
        assert DocumentProcessor._token_overlap("a b", "nothing") == 1.0  # <3-char tokens ignored


# ---- VLM fallback keeps page boundaries + never truncates (fix/vlm-fallback-pages)
#
# The VLM transcription used to be one flat string: every chunk of a VLM-replaced
# document carried page_number=None (no page provenance in citations), and the
# page cap rendered only the first N pages, so a longer document silently lost
# every page past the cap when its chunks were replaced.

_PAGE_TEXTS = [
    "Seite eins: Sehr geehrte Damen und Herren, anbei erhalten Sie die Unterlagen.",
    "Seite zwei: Die Zahlung ist innerhalb von vierzehn Tagen faellig geworden.",
    "Seite drei: Mit freundlichen Gruessen aus der Buchhaltung und alles Gute.",
]


class _PagedOllama:
    """Vision stub answering page by page, in call order."""

    def __init__(self, answers):
        self._answers = list(answers)
        self.extract_calls = 0

    async def extract_text_from_image(self, _img):
        self.extract_calls += 1
        return self._answers.pop(0)

    async def is_ocr_gibberish(self, _text):
        return False


def _write_blank_pdf(path, pages):
    """A real n-page PDF, so the page count and render run through pypdfium2."""
    pdfium = pytest.importorskip("pypdfium2")
    pdf = pdfium.PdfDocument.new()
    try:
        for _ in range(pages):
            pdf.new_page(200, 200)
        pdf.save(str(path))
    finally:
        pdf.close()


class TestVlmFallbackPages:
    async def test_three_page_fallback_chunks_carry_page_numbers(
        self, processor, tmp_path, monkeypatch
    ):
        """End to end through process_document on a real 3-page PDF: the
        VLM-replaced chunks carry page_number 1..3, like Docling's."""
        _vlm_settings(monkeypatch)
        monkeypatch.setattr(
            "services.document_processor.settings.rag_ocr_auto_detect", False
        )
        f = tmp_path / "three_pages.pdf"
        _write_blank_pdf(f, 3)
        TestProcessDocumentTextLayerChunkPath._wire(
            None, processor, first_chunks=[CLEAN_CHUNK, CLEAN_CHUNK],
            text_layer="", tl_usable=False,
        )
        # Docling's export is garbled → the score trigger fires.
        processor._convert_document.return_value.document.export_to_text = MagicMock(
            return_value="GARBAGE docling export"
        )
        processor._ollama_service = _PagedOllama(_PAGE_TEXTS)

        result = await processor.process_document(str(f), force_ocr=False)

        assert result["status"] == "completed"
        assert result["ocr_engine"] == "vlm_fallback"
        assert processor._ollama_service.extract_calls == 3
        assert [c["metadata"]["page_number"] for c in result["chunks"]] == [1, 2, 3]
        assert [c["chunk_index"] for c in result["chunks"]] == [0, 1, 2]
        assert result["chunks"][1]["text"] == _PAGE_TEXTS[1]

    async def test_blank_page_keeps_the_numbering_of_the_others(
        self, processor, monkeypatch
    ):
        """A blank middle page (VLM answers "") yields no chunk, and page 3 stays
        page 3 — numbering follows the PDF, not the count of non-empty answers."""
        _vlm_settings(monkeypatch)
        processor._ollama_service = _PagedOllama([_PAGE_TEXTS[0], "", _PAGE_TEXTS[2]])
        _stub_pages(processor, ["p1", "p2", "p3"])

        out = await processor._vlm_ocr_fallback("x.pdf", "GARBAGE r . :", drop_rate=None)

        assert [n for n, _ in out.pages] == [1, 3]
        chunks = processor._chunk_vlm_pages(out)
        assert [c["metadata"]["page_number"] for c in chunks] == [1, 3]

    async def test_long_page_splits_into_chunks_of_the_same_page(self, processor):
        from services.document_processor import VlmTranscription

        long_page = "Ein ganz normaler Satz mit genug Woertern. " * 200
        chunks = processor._chunk_vlm_pages(
            VlmTranscription(pages=((1, "Kurz."), (2, long_page)))
        )

        assert len(chunks) > 2
        assert chunks[0]["metadata"]["page_number"] == 1
        assert {c["metadata"]["page_number"] for c in chunks[1:]} == {2}
        assert [c["chunk_index"] for c in chunks] == list(range(len(chunks)))

    async def test_document_over_the_cap_is_not_truncated(self, processor, monkeypatch):
        """4 pages > cap 3: the VLM must NOT read pages 1..3 and replace the whole
        document with them — it keeps the complete OCR text and says so LOUDLY."""
        _vlm_settings(monkeypatch)  # cap = 3
        processor._ollama_service = _PagedOllama([*_PAGE_TEXTS, "vierte Seite"])
        rendered: list[int] = []
        _stub_pages(processor, ["p1", "p2", "p3", "p4"], rendered)

        with patch("services.document_processor.logger") as mock_logger:
            out = await processor._vlm_ocr_fallback("long.pdf", "GARBAGE r . :", drop_rate=None)

        assert out is None
        assert rendered == []
        assert processor._ollama_service.extract_calls == 0
        msg = " ".join(str(c.args[0]) for c in mock_logger.warning.call_args_list)
        assert "long.pdf" not in msg  # the file name is content (#1565): its length only
        assert "4 pages exceed OCR_VLM_FALLBACK_MAX_PAGES=3" in msg

    async def test_document_at_the_cap_is_read_completely(self, processor, monkeypatch):
        _vlm_settings(monkeypatch)  # cap = 3
        processor._ollama_service = _PagedOllama(_PAGE_TEXTS)
        _stub_pages(processor, ["p1", "p2", "p3"])

        out = await processor._vlm_ocr_fallback("x.pdf", "GARBAGE r . :", drop_rate=None)

        assert [n for n, _ in out.pages] == [1, 2, 3]

    async def test_failed_vision_call_on_one_page_discards_the_transcription(
        self, processor, monkeypatch
    ):
        """None = no answer (outage / open breaker). Accepting pages 1 and 3 would
        replace the document's chunks without page 2 — keep the OCR text instead."""
        _vlm_settings(monkeypatch)
        processor._ollama_service = _PagedOllama([_PAGE_TEXTS[0], None, _PAGE_TEXTS[2]])
        _stub_pages(processor, ["p1", "p2", "p3"])

        with patch("services.document_processor.logger") as mock_logger:
            out = await processor._vlm_ocr_fallback("x.pdf", "GARBAGE r . :", drop_rate=None)

        assert out is None
        assert processor._ollama_service.extract_calls == 2  # stopped at the failure
        msg = " ".join(str(c.args[0]) for c in mock_logger.warning.call_args_list)
        assert "page 2/3" in msg

    async def test_render_failure_on_a_later_page_discards_the_transcription(
        self, processor, monkeypatch
    ):
        _vlm_settings(monkeypatch)
        processor._ollama_service = _PagedOllama(_PAGE_TEXTS)
        _stub_pages(processor, ["p1", None, "p3"])

        out = await processor._vlm_ocr_fallback("x.pdf", "GARBAGE r . :", drop_rate=None)

        assert out is None
        assert processor._ollama_service.extract_calls == 1

    async def test_four_pages_over_the_cap_keep_their_ocr_chunks(
        self, processor, tmp_path, monkeypatch
    ):
        """End to end on a real 4-page PDF with cap 3: the document keeps its
        OCR chunks. Before the fix the VLM read pages 1..3 and those REPLACED
        every chunk — page 4 vanished from the knowledge base without a word."""
        _vlm_settings(monkeypatch)  # cap = 3
        monkeypatch.setattr(
            "services.document_processor.settings.rag_ocr_auto_detect", False
        )
        f = tmp_path / "four_pages.pdf"
        _write_blank_pdf(f, 4)
        TestProcessDocumentTextLayerChunkPath._wire(
            None, processor, first_chunks=[CLEAN_CHUNK, CLEAN_CHUNK],
            text_layer="", tl_usable=False,
        )
        processor._convert_document.return_value.document.export_to_text = MagicMock(
            return_value="GARBAGE docling export"
        )
        processor._ollama_service = _PagedOllama([*_PAGE_TEXTS, "vierte Seite"])

        result = await processor.process_document(str(f), force_ocr=False)

        assert result["status"] == "completed"
        assert result["ocr_engine"] != "vlm_fallback"
        assert [c["text"] for c in result["chunks"]] == [CLEAN_CHUNK, CLEAN_CHUNK]
        assert processor._ollama_service.extract_calls == 0


# ============================== field_pages: field_text page by page (Schicht A)
class _Item:
    def __init__(self, page, text=None, table=None):
        self.prov = [MagicMock(page_no=page)] if page is not None else []
        self.text = text
        self._table = table

    def export_to_markdown(self, doc=None):
        return self._table


class _Doc:
    def __init__(self, *items):
        self.items = items

    def iterate_items(self):
        return iter([(item, 0) for item in self.items])


class TestFieldPages:
    """The processor hands the extractor the text page by page (one window per
    page); ``field_text`` itself stays as it is."""

    def test_docling_items_grouped_by_their_page(self):
        doc = _Doc(_Item(1, "Kopf"), _Item(1, table="| a | 1 |"), _Item(2, "Seite zwei"),
                   _Item(None, "ohne Seite"), _Item(2, "  "))
        assert DocumentProcessor._docling_pages(doc) == {1: "Kopf\n\n| a | 1 |", 2: "Seite zwei"}

    def test_docling_without_items_api_is_no_page_info(self):
        assert DocumentProcessor._docling_pages(object()) == {}

    def test_main_pages_and_text_layer_form_feeds_side_by_side(self):
        pages = DocumentProcessor._field_pages(
            "Kopf\n\nSeite zwei", {1: "Kopf", 2: "Seite zwei"}, "layer eins\flayer zwei\f")
        assert pages == ["Kopf" + TEXT_LAYER_MARKER + "layer eins",
                         "Seite zwei" + TEXT_LAYER_MARKER + "layer zwei"]

    def test_text_layer_alone_is_split_at_its_form_feeds(self):
        assert DocumentProcessor._field_pages("", {}, "eins\f\fdrei\f") == ["eins", "drei"]

    def test_main_text_not_covered_by_its_pages_is_no_page_info(self):
        """An item without a page would go unread: rather the counted fallback."""
        assert DocumentProcessor._field_pages("Kopf\n\nohne Seite viel Text", {1: "Kopf"}, "") is None

    def test_multi_page_document_whose_layer_has_no_page_breaks_is_no_page_info(self):
        assert DocumentProcessor._field_pages("a\n\nb", {1: "a", 2: "b"}, "ganzer layer") is None

    def test_nothing_at_all_is_no_page_info(self):
        assert DocumentProcessor._field_pages("", {}, "") is None


@pytest.mark.asyncio
class TestFieldPagesEndToEnd:
    async def test_text_layer_path_returns_its_pages_and_field_text_unchanged(
        self, processor, tmp_path, monkeypatch
    ):
        f = tmp_path / "hybrid.pdf"
        f.write_bytes(b"%PDF-1.4")
        layer = ("Rechnung Seite eins " * 6) + "\f" + ("Zaehlerstand Seite zwei " * 6) + "\f"
        TestProcessDocumentTextLayerChunkPath._wire(
            None, processor,
            first_chunks=[GARBAGE_CHUNK, GARBAGE_CHUNK, GARBAGE_CHUNK, CLEAN_CHUNK],
            text_layer=layer, tl_usable=True,
        )
        monkeypatch.setattr("services.document_processor.settings.rag_ocr_auto_detect", False)

        result = await processor.process_document(str(f), force_ocr=False)

        assert result["status"] == "completed" and result["ocr_engine"] == "poppler_text_layer"
        assert result["field_text"] == layer
        assert result["field_pages"] == layer.split("\f")[:2]

    async def test_page_texts_are_built_off_the_event_loop(
        self, processor, tmp_path, monkeypatch
    ):
        """The page walk touches every item of the document; on the event loop it
        blocks every other request for that long (#1742 review)."""
        import threading

        from services.document_processor import DocumentProcessor

        f = tmp_path / "hybrid.pdf"
        f.write_bytes(b"%PDF-1.4")
        layer = ("Rechnung Seite eins " * 6) + "\f" + ("Zaehlerstand Seite zwei " * 6) + "\f"
        TestProcessDocumentTextLayerChunkPath._wire(
            None, processor,
            first_chunks=[GARBAGE_CHUNK, GARBAGE_CHUNK, GARBAGE_CHUNK, CLEAN_CHUNK],
            text_layer=layer, tl_usable=True,
        )
        monkeypatch.setattr("services.document_processor.settings.rag_ocr_auto_detect", False)
        loop_thread = threading.get_ident()
        threads: list[int] = []
        real = DocumentProcessor._field_pages

        def _spy(main_text, main_pages, text_layer):
            threads.append(threading.get_ident())
            return real(main_text, main_pages, text_layer)

        monkeypatch.setattr(DocumentProcessor, "_field_pages", staticmethod(_spy))

        result = await processor.process_document(str(f), force_ocr=False)

        assert result["field_pages"] == layer.split("\f")[:2]
        assert threads and all(t != loop_thread for t in threads)
