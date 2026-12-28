"""A Docling conversion has a hard upper bound (#1828).

Before: every conversion was an unbounded ``await loop.run_in_executor(...)``,
so one pathological PDF stalled the single-consumer document worker for good.
Now each one ends within ``rag_conversion_timeout_s`` and the document fails
with the stable code ``conversion_timeout`` -- RETURNED, never raised: the
worker reads a raised ``TimeoutError`` as transient and would re-deliver the
same document forever.

Every process_document test runs under an outer ``asyncio.wait_for``: on the
old code the conversion simply never returns, and the test must fail rather
than hang (negative control).
"""
from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from unittest.mock import MagicMock

import pytest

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

pytestmark = pytest.mark.unit

#: Well above every timeout used here, well below "hangs forever".
OUTER_S = 15.0
SHORT_S = 0.3


@pytest.fixture
def processor():
    p = DocumentProcessor()
    p._initialized = True
    p._chunker = MagicMock()
    return p


@pytest.fixture
def release():
    """Unblocks every hanging conversion thread when the test ends."""
    event = threading.Event()
    yield event
    event.set()


async def _bounded(coro, release: threading.Event):
    """Await under the outer guard, then free the abandoned thread at once:
    the loop's teardown joins the default executor and would otherwise wait
    for it (as ``asyncio.run`` does at a worker's exit)."""
    try:
        return await asyncio.wait_for(coro, OUTER_S)
    finally:
        release.set()


@pytest.fixture
def short_timeout(monkeypatch):
    # raising=False: the setting does not exist on the old code, and the test
    # must then fail on the HANG, not on the monkeypatch.
    monkeypatch.setattr(
        "services.document_processor.settings.rag_conversion_timeout_s", SHORT_S, raising=False
    )
    monkeypatch.setattr(
        "services.document_processor.settings.rag_conversion_subprocess_enabled", False, raising=False
    )
    monkeypatch.setattr("services.document_processor.settings.rag_force_ocr", False)


def _hanging(release: threading.Event):
    def convert(file_path):
        release.wait(OUTER_S * 2)
        return None
    return MagicMock(side_effect=convert)


def _ok_result(text: str = "Ein ganz normaler Satz mit genug Leerzeichen dazwischen."):
    result = MagicMock()
    result.document.export_to_text = MagicMock(return_value=text)
    return result


@pytest.mark.asyncio
class TestThreadModeTimeout:
    async def test_standard_conversion_that_never_returns_fails_the_document(
        self, processor, tmp_path, short_timeout, release
    ):
        f = tmp_path / "doc.pdf"
        f.write_bytes(b"%PDF-1.4")
        processor._convert_document = _hanging(release)

        started = time.monotonic()
        result = await _bounded(processor.process_document(str(f)), release)

        assert result["status"] == "failed"
        assert result["error"] == "conversion_timeout"
        assert result["chunks"] == []
        assert time.monotonic() - started < OUTER_S / 2

    async def test_forced_ocr_conversion_is_bounded_too(
        self, processor, tmp_path, short_timeout, release
    ):
        f = tmp_path / "scan.pdf"
        f.write_bytes(b"%PDF-1.4")
        processor._convert_document_ocr = _hanging(release)

        result = await _bounded(processor.process_document(str(f), force_ocr=True), release)

        assert result["error"] == "conversion_timeout"

    async def test_auto_detect_reconversion_is_bounded_too(
        self, processor, tmp_path, short_timeout, release, monkeypatch
    ):
        """The garbled-text re-conversion with full-page OCR: the first pass
        returns, the second never does."""
        monkeypatch.setattr("services.document_processor.settings.rag_ocr_auto_detect", True)
        f = tmp_path / "garbled.pdf"
        f.write_bytes(b"%PDF-1.4")
        processor._convert_document = MagicMock(return_value=_ok_result("Garbled"))
        processor._is_text_garbled = MagicMock(return_value=True)
        processor._convert_document_ocr = _hanging(release)

        result = await _bounded(processor.process_document(str(f)), release)

        assert result["error"] == "conversion_timeout"
        processor._convert_document_ocr.assert_called_once_with(str(f))

    async def test_quality_retry_conversion_is_bounded_too(
        self, processor, tmp_path, short_timeout, release, monkeypatch
    ):
        """The per-chunk-quality re-OCR (no usable text layer): the first pass
        returns garbage chunks, the retry never returns."""
        monkeypatch.setattr("services.document_processor.settings.rag_ocr_auto_detect", False)
        f = tmp_path / "scan.pdf"
        f.write_bytes(b"%PDF-1.4")
        processor._convert_document = MagicMock(return_value=_ok_result())
        processor._create_chunks = MagicMock(
            return_value={"chunks": [{"text": "x", "metadata": {}}], "dropped_low_quality": 9}
        )
        processor._extract_metadata = MagicMock(return_value={"title": "t", "page_count": 1})
        processor.extract_text_layer = MagicMock(return_value="")
        processor._convert_document_ocr = _hanging(release)

        result = await _bounded(processor.process_document(str(f)), release)

        assert result["error"] == "conversion_timeout"

    async def test_extract_text_only_returns_none_on_a_timeout(
        self, processor, tmp_path, short_timeout, release
    ):
        f = tmp_path / "doc.pdf"
        f.write_bytes(b"%PDF-1.4")
        processor._convert_document = _hanging(release)

        text = await _bounded(processor.extract_text_only(str(f)), release)

        assert text is None

    async def test_a_conversion_within_the_bound_is_untouched(
        self, processor, tmp_path, short_timeout
    ):
        """Positive control: the bound changes nothing for a normal document."""
        f = tmp_path / "doc.pdf"
        f.write_bytes(b"%PDF-1.4")
        processor._convert_document = MagicMock(return_value=_ok_result())

        text = await asyncio.wait_for(processor.extract_text_only(str(f)), OUTER_S)

        assert text and text.startswith("Ein ganz normaler Satz")


def test_the_default_bound_fits_a_200_page_scan():
    """The default must not kill a legitimate long scan: 12.9 s/page was the
    slowest pipeline measured at the worker's 2 CPUs (config comment)."""
    from utils.config import Settings

    default = Settings.model_fields["rag_conversion_timeout_s"].default
    assert default >= 200 * 12.9 * 1.5


@pytest.mark.asyncio
async def test_subprocess_mode_routes_every_conversion_through_the_child(
    processor, tmp_path, monkeypatch
):
    """With the flag on, process_document converts in the child (the kind
    names the converter) and never in a thread."""
    import services.document_processor as dp

    monkeypatch.setattr(dp.settings, "rag_conversion_subprocess_enabled", True)
    monkeypatch.setattr(dp.settings, "rag_force_ocr", False)
    calls = []

    class FakeProcess:
        async def convert(self, kind, file_path, timeout_s):
            calls.append((kind, file_path, timeout_s))
            return None

    monkeypatch.setattr(dp, "ConversionProcess", FakeProcess)
    processor._convert_document = MagicMock()
    f = tmp_path / "doc.pdf"
    f.write_bytes(b"%PDF-1.4")

    result = await processor.process_document(str(f), force_ocr=True)

    assert result["error"] == "conversion_failed"
    assert calls == [("full_page_ocr", str(f), dp.settings.rag_conversion_timeout_s)]
    processor._convert_document.assert_not_called()


@pytest.mark.asyncio
class TestConversionProcess:
    """The kill-able way, with a stub child (no Docling in the child)."""

    async def test_a_result_comes_back_from_the_child(self):
        from services.docling_conversion import ConversionProcess
        from tests.backend import docling_child_stubs as stubs

        proc = ConversionProcess(initializer=stubs.init, target=stubs.echo)
        try:
            out = await proc.convert("standard", "/x.pdf", timeout_s=OUTER_S * 4)
        finally:
            proc.kill()
        assert out["kind"] == "standard" and out["file_path"] == "/x.pdf"
        assert out["pid"] != os.getpid()

    async def test_a_timeout_kills_the_child_and_the_next_call_gets_a_new_one(self, tmp_path):
        from services.docling_conversion import ConversionProcess, ConversionTimeout
        from tests.backend import docling_child_stubs as stubs

        pid_file = tmp_path / "pid"
        proc = ConversionProcess(initializer=stubs.init, target=stubs.hang)
        try:
            # Generous: the first call includes spawning the interpreter.
            with pytest.raises(ConversionTimeout):
                await proc.convert("standard", str(pid_file), timeout_s=8.0)
            pid = int(pid_file.read_text())
            deadline = time.monotonic() + 10
            while _alive(pid) and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            assert not _alive(pid), "the hanging child was not killed"

            proc._target = stubs.echo
            out = await proc.convert("standard", "/y.pdf", timeout_s=OUTER_S * 4)
            assert out["pid"] not in (pid, os.getpid())
        finally:
            proc.kill()

    async def test_a_child_that_dies_fails_one_conversion_not_the_caller(self):
        from services.docling_conversion import ConversionProcess
        from tests.backend import docling_child_stubs as stubs

        proc = ConversionProcess(initializer=stubs.init, target=stubs.die)
        try:
            assert await proc.convert("standard", "/z.pdf", timeout_s=OUTER_S * 4) is None
            proc._target = stubs.echo
            out = await proc.convert("standard", "/z.pdf", timeout_s=OUTER_S * 4)
            assert out["file_path"] == "/z.pdf"
        finally:
            proc.kill()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A killed child the pool has not reaped yet is a zombie: dead, not running.
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(")")[-1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):  # gone, also between open and read
        return False


@pytest.mark.asyncio
async def test_extract_text_only_reconverts_garbled_text_through_the_bound(
    processor, tmp_path, short_timeout, monkeypatch
):
    """The auto-detect re-conversion of extract_text_only goes through the same
    bounded seam and its export runs off the loop."""
    monkeypatch.setattr("services.document_processor.settings.rag_ocr_auto_detect", True)
    f = tmp_path / "doc.pdf"
    f.write_bytes(b"%PDF-1.4")
    processor._convert_document = MagicMock(return_value=_ok_result("Garbled"))
    processor._is_text_garbled = MagicMock(return_value=True)
    processor._convert_document_ocr = MagicMock(return_value=_ok_result("Lesbarer Text nach OCR."))

    text = await asyncio.wait_for(processor.extract_text_only(str(f)), OUTER_S)

    assert text == "Lesbarer Text nach OCR."


def test_the_child_entry_points_build_converters_and_return_the_document(monkeypatch):
    """`_child_init` / `_child_convert` run in the spawned child in production;
    here in-process, with the converters and the log sink stubbed."""
    import services.docling_conversion as dc
    import utils.log_safety

    sink = MagicMock()
    monkeypatch.setattr(utils.log_safety, "install_log_sink", sink)
    monkeypatch.setattr(DocumentProcessor, "_build_converters", lambda self: None)
    monkeypatch.setattr(dc, "_child_processor", None)

    dc._child_init()

    sink.assert_called_once()
    child = dc._child_processor
    assert isinstance(child, DocumentProcessor)
    std, ocr = _ok_result("std"), _ok_result("ocr")
    child._convert_document = MagicMock(return_value=std)
    child._convert_document_ocr = MagicMock(return_value=ocr)
    assert dc._child_convert(dc.STANDARD, "/a.pdf") is std.document
    assert dc._child_convert(dc.FULL_PAGE_OCR, "/a.pdf") is ocr.document
    child._convert_document = MagicMock(return_value=None)
    assert dc._child_convert(dc.STANDARD, "/a.pdf") is None


def test_kill_is_safe_without_a_pool_and_with_a_process_that_is_gone():
    from services.docling_conversion import ConversionProcess

    proc = ConversionProcess()
    proc.kill()                      # nothing started: a no-op
    gone = MagicMock()
    gone.kill.side_effect = ProcessLookupError
    pool = MagicMock()
    pool._processes = {1: gone}
    proc._pool = pool
    proc.kill()
    pool.shutdown.assert_called_once_with(wait=False, cancel_futures=True)
    assert proc._pool is None
