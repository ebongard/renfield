"""Text-layer chunks carry page numbers; the document pipeline logs no content.

* When the per-chunk quality trigger chunks from the poppler text layer, the
  chunks used to carry ``page_number=None`` -- pdftotext's form feeds (one per
  page end) were ignored, so every citation from such a document lost its page.
* #1835: ``document_processor.py`` and ``folder_ingest.py`` logged raw file
  paths, raw exception text (which quotes the path) and chunk previews.
"""
from __future__ import annotations

import ast
import pathlib
import sys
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

_BACKEND = pathlib.Path(__file__).resolve().parents[2] / "src" / "backend"
GARBAGE = "- r . : ■ { - n ; ; : t » - , : :' r ' ● r : ; '\nydl .'-Ti'"
CLEAN = "Greta mag Maracujas und Ananas. Sie isst diese Fruechte fast jeden Morgen."
PAGE_1 = "Finanzamt Muenster. Ihre Steuernummer lautet 114/5876/5293 fuer das Jahr. " * 2
PAGE_2 = "Die Frist zur Aktivierung endet am 23.07.2026, bitte beachten Sie das. " * 2


@pytest.fixture
def processor():
    p = DocumentProcessor()
    p._initialized = True
    p._chunker = MagicMock()
    return p


def _chunk(text):
    c = MagicMock()
    c.text = text
    c.meta = MagicMock()
    c.meta.headings = []
    return c


@pytest.mark.asyncio
async def test_text_layer_chunks_carry_the_page_they_came_from(processor, tmp_path, monkeypatch):
    monkeypatch.setattr("services.document_processor.settings.rag_ocr_auto_detect", False)
    monkeypatch.setattr("services.document_processor.settings.rag_force_ocr", False)
    result_obj = MagicMock()
    result_obj.document.export_to_text = MagicMock(return_value="garbage")
    processor._convert_document = MagicMock(return_value=result_obj)
    processor._chunker.chunk.return_value = iter([_chunk(GARBAGE)] * 3 + [_chunk(CLEAN)])
    processor._extract_metadata = MagicMock(return_value={"title": "t", "page_count": 2})
    processor.extract_text_layer = MagicMock(return_value=f"{PAGE_1}\f{PAGE_2}\f")
    processor.assess_text_layer_quality = MagicMock(return_value=(True, "usable"))
    f = tmp_path / "hybrid.pdf"
    f.write_bytes(b"%PDF-1.4")

    result = await processor.process_document(str(f))

    assert result["ocr_engine"] == "poppler_text_layer"
    pages = {c["metadata"]["page_number"] for c in result["chunks"]}
    assert pages == {1, 2}
    by_page = {c["metadata"]["page_number"]: c["text"] for c in result["chunks"]}
    assert "114/5876/5293" in by_page[1] and "23.07.2026" in by_page[2]
    assert [c["chunk_index"] for c in result["chunks"]] == list(range(len(result["chunks"])))


def test_a_layer_without_page_breaks_is_page_one_only_for_a_one_page_document(processor):
    assert {c["metadata"]["page_number"] for c in processor._chunk_text_layer(PAGE_1, 1)} == {1}
    assert {c["metadata"]["page_number"] for c in processor._chunk_text_layer(PAGE_1, None)} == {1}
    # Three pages but no form feed: the page is unknown, never a wrong "1".
    assert {c["metadata"]["page_number"] for c in processor._chunk_text_layer(PAGE_1, 3)} == {None}


def test_blank_pages_are_skipped_but_keep_the_numbering(processor):
    chunks = processor._chunk_text_layer(f"{PAGE_1}\f   \f{PAGE_2}\f", 3)
    assert [c["metadata"]["page_number"] for c in chunks] == [1, 3]


# --- #1835 ---------------------------------------------------------------------

_LOGGERS = {"logger"}
_LEVELS = {"debug", "info", "warning", "error", "exception", "critical"}
_RAW_NAMES = {"e", "exc", "err", "file_path", "preview"}


def _raw_values_in_log_calls(path: pathlib.Path) -> list[tuple[int, str]]:
    """(line, name) of every bare exception / path / preview formatted as a
    value into a logger call."""
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in _LEVELS and isinstance(node.func.value, ast.Name)
                and node.func.value.id in _LOGGERS):
            continue
        for arg in node.args:
            for sub in ast.walk(arg):
                if isinstance(sub, ast.FormattedValue) and isinstance(sub.value, ast.Name) \
                        and sub.value.id in _RAW_NAMES:
                    found.append((sub.lineno, sub.value.id))
    return found


@pytest.mark.parametrize("rel", ["services/document_processor.py", "services/folder_ingest.py"])
def test_no_raw_exception_path_or_preview_in_a_log_line(rel):
    assert _raw_values_in_log_calls(_BACKEND / rel) == []


def test_the_sweep_fires_on_a_planted_raw_line(tmp_path):
    """Negative control of the sweep itself."""
    planted = tmp_path / "planted.py"
    planted.write_text(
        'try:\n    pass\nexcept OSError as exc:\n'
        '    logger.warning(f"failed to clean up {file_path}: {exc}")\n'
    )
    assert _raw_values_in_log_calls(planted) == [(4, "file_path"), (4, "exc")]


def test_error_for_log_cuts_the_path_and_the_name():
    from services.document_processor import _error_for_log

    path = "/data/uploads/abc_Kontoauszug_Sparkasse_2026.pdf"
    line = _error_for_log(FileNotFoundError(2, "No such file or directory", path), path)
    assert "Kontoauszug" not in line and "/data/uploads" not in line
    assert line.startswith("FileNotFoundError:") and "No such file or directory" in line
    # A path that straddles the length cut is replaced before the cut.
    long_msg = RuntimeError("x" * 190 + path)
    assert "Konto" not in _error_for_log(long_msg, path)
    assert _error_for_log(ValueError("boom")) == "ValueError: boom"


def test_a_dropped_chunk_preview_is_logged_as_its_length_only(processor, monkeypatch):
    import services.document_processor as dp

    monkeypatch.setattr(dp.settings, "log_content", False, raising=False)
    log = MagicMock()
    monkeypatch.setattr(dp, "logger", log)
    processor._chunker.chunk.return_value = iter([_chunk(GARBAGE)])

    processor._create_chunks(MagicMock())

    line = log.warning.call_args.args[0]
    assert "ydl" not in line and "chars>" in line


def test_folder_ingest_cleanup_failure_logs_no_path(monkeypatch):
    import services.folder_ingest as fi

    log = MagicMock()
    monkeypatch.setattr(fi, "logger", log)
    path = "/data/uploads/0f0f_Arztbrief_Mueller.pdf"
    monkeypatch.setattr(fi.os.path, "exists", lambda p: True)

    def refuse(p):
        raise PermissionError(13, "Permission denied", p)

    monkeypatch.setattr(fi.os, "remove", refuse)

    fi._cleanup(path)

    line = log.warning.call_args.args[0]
    assert "Arztbrief" not in line and "/data/uploads" not in line
    assert "PermissionError [Errno 13] Permission denied" in line


def test_an_os_error_loses_its_path_in_the_cutter():
    """The class fix behind the folder-ingest lines: every OSError that names
    a file is cut to errno and reason wherever it is logged."""
    from utils.log_safety import error_text_without_content

    e = PermissionError(13, "Permission denied", "/data/uploads/x_Arztbrief.pdf")
    assert error_text_without_content(e) == "[Errno 13] Permission denied"
    two = OSError(18, "Invalid cross-device link", "/a/Steuer.pdf", "/b/Steuer.pdf")
    assert "Steuer" not in error_text_without_content(two)
    # Without a file name the message is the reason itself, unchanged.
    assert error_text_without_content(OSError("disk full")) == "disk full"


@pytest.mark.asyncio
async def test_folder_ingest_persist_failure_logs_no_path(monkeypatch):
    import services.folder_ingest as fi

    log = MagicMock()
    monkeypatch.setattr(fi, "logger", log)

    async def classify(db, file_hash, kb_id):
        return fi._Decision.CREATE, None

    async def refuse(file_bytes, filename):
        raise PermissionError(13, "Permission denied", f"/data/uploads/0f_{filename}")

    monkeypatch.setattr(fi, "classify_existing", classify)
    monkeypatch.setattr(fi, "_persist_bytes", refuse)

    result = await fi.ingest_document(
        b"%PDF-1.4", fi.IngestMeta(filename="Arztbrief_Mueller.pdf"), db=MagicMock(), kb_id=1
    )

    assert result.status is fi.IngestStatus.RETRY
    line = log.error.call_args.args[0]
    assert "Arztbrief" not in line
    assert "[Errno 13] Permission denied" in line
