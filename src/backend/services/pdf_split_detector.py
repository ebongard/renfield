"""Multi-document PDF boundary detection (docs/design/pdf-split.md).

Decides whether one ingested PDF actually contains several independent
documents (batch scans: invoices, letters, contracts stapled into one file)
and where the boundaries lie. Runs as a document-worker pre-stage on EVERY
PDF when ``pdf_split_enabled`` — page count is deliberately NEVER a gate,
cap, or signal: the input is an arbitrary mix of single-page documents and
multi-page contracts, so boundaries come from content evidence only.

Staged pipeline:

1. Per-page text signals via the pypdfium2 text layer; per-page quality via
   the calibrated ``DocumentProcessor.assess_text_layer_quality``.
2. Files that need slow work — a garbled/absent text layer needing per-page
   VLM transcription, or signals that exceed one LLM context window — are
   classified for the dedicated split lane (``classify_slow_lane``).
3. Strict-JSON boundary call(s) on the TEXT model (never JSON from the VLM —
   the qwen3-vl think-buffer trap, see paperless_metadata_extractor). Long
   inputs are processed in overlapping context-budget windows with an
   open-trailing-piece carry — a batching mechanism, not a size assumption.
4. Pure-Python validation: contiguous, non-overlapping, exhaustive coverage.
   Anything invalid collapses to a single-document verdict (status quo).

Best-effort by design: every public entry point degrades to "single document"
rather than raising — detection must never break ingest.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field, replace
from typing import Any

from loguru import logger

from services.pdf_split_errors import SplitTransientError, is_llm_transient
from services.prompt_manager import prompt_manager
from utils.config import settings
from utils.llm_client import (
    extract_response_content,
    get_classification_chat_kwargs,
    get_default_client,
    parse_llm_json,
)
from utils.pdfium_lock import one_pdfium_call_at_a_time

# Snippet shape per page: the header region (letterhead, sender, date, subject)
# and the footer region ("Seite 1 von 3", signatures) carry the boundary
# evidence. Caps bound the prompt, they never gate which pages participate.
_SIGNAL_HEAD_CHARS = 600
_SIGNAL_TAIL_CHARS = 200
# Fraction of garbage pages above which the text layer alone cannot support a
# boundary decision → slow lane for VLM fill-in. Fraction-based on purpose
# (never an absolute page count).
_GARBAGE_FRACTION_SLOW = 0.30
# Overlap is implicit via the open-piece carry; windows advance page-contiguous.

VERDICT_SINGLE = "single"
VERDICT_MULTI = "multi"
VERDICT_NEEDS_SLOW = "needs_slow"

SLOW_REASON_VLM = "vlm"
SLOW_REASON_WINDOWS = "windows"

_PLACEHOLDER_UNREADABLE = "[unlesbare Seite / Scan ohne Textebene]"
_PLACEHOLDER_BLANK = "[leere Seite]"

# Blank-page confirmation (see _page_is_blank). Ink is measured RELATIVE to the
# page's own paper tone: a pixel counts as ink when it is more than _INK_DELTA
# grey levels darker than the paper. A fixed cutoff (128) called pale content —
# pencil, faded thermal print, a light stamp — blank. The delta sits above
# duplex show-through (measured 200-224 on ~250 paper) and below pencil. A page
# is blank when at most _BLANK_INK_FRACTION of its pixels are ink; measured
# 2026-09-14, blank reverse sides held 0.0000, one line of text ~0.3 %.
_PAPER_MIN_LEVEL = 128
_INK_DELTA = 70
_BLANK_INK_FRACTION = 0.0005

# Blank-page fold (``pdf_split_blank_fold_enabled``). A page is a blank
# candidate only when its text layer holds at most _BLANK_MAX_TEXT_CHARS
# non-whitespace characters — OCR of an empty duplex back side yields nothing
# or a few noise glyphs, a signature line or a one-line note yields more. The
# candidate is then rendered and must ALSO pass an ink floor
# (_histogram_is_blank with _FOLD_BLANK_INK_FRACTION, below); a page that cannot be rendered is NOT blank. Text
# alone is never enough: a photo, a drawing or a handwritten signature has no
# text layer and must not be folded away. Mirrors the scanner-side audit
# (≤ ~30 chars AND near-white AND an ink floor). Rendered at the scale the ink
# thresholds were measured at (_RENDER_SCALE): a coarser render greys out thin
# strokes.
#
# The fold uses its OWN, stricter ink floor. _BLANK_INK_FRACTION backs a VLM
# that already answered "empty"; here the render is the only evidence besides
# the text layer, and at 0.0005 small content reads as blank. Simulated on an
# A4 render at scale 2.0 (1190x1684 px): a small checkmark (4 px stroke)
# 0.00028, initials 0.00021-0.00034, "Anlage 3" in 10-12 pt 0.00022-0.00028,
# a short signature 0.00033, a 120 px pen line 0.00012 — all above 0.0001.
# Blank reverse sides measured 0.0000 (2026-09-14). Below the floor stay only
# marks of ~200 px or fewer (a bare page number, a tiny tick); such a page
# cannot start a document and moves to the one before it — no page is lost.
_BLANK_MAX_TEXT_CHARS = 30
_FOLD_BLANK_INK_FRACTION = 0.0001
_RENDER_SCALE = 2.0


@dataclass(frozen=True)
class PageSignal:
    """Boundary evidence for one page. ``text`` is the trimmed head+tail
    snippet (or a VLM transcription when ``via_vlm``); ``quality_ok`` is the
    calibrated text-layer verdict for this page alone."""

    page: int  # 1-based
    text: str
    quality_ok: bool
    via_vlm: bool = False
    # Confirmed blank (text layer near-empty AND no ink). Only ever set while
    # ``pdf_split_blank_fold_enabled`` is on.
    blank: bool = False

    def to_dict(self) -> dict:
        out = {
            "page": self.page,
            "snippet": self.text,
            "quality_ok": self.quality_ok,
            "via_vlm": self.via_vlm,
        }
        if self.blank:
            # Only when set: with the fold off the persisted payload stays
            # byte-identical.
            out["blank"] = True
        return out


@dataclass(frozen=True)
class VlmFillResult:
    """What the slow-lane VLM pass achieved over the garbage pages.

    ``resolved`` = pages now usable (transcribed OR confirmed blank);
    ``transcribed`` = pages the VLM actually read text from; ``failed`` = pages
    whose VLM call timed out or errored. Kept apart because a confirmed blank page
    proves the vision host answered, not that it can read — so blank backs must
    not mask failures on the pages that carry the content."""

    signals: list[PageSignal]
    resolved: int = 0
    transcribed: int = 0
    failed: int = 0

    def __iter__(self):
        return iter((self.signals, self.resolved, self.transcribed, self.failed))


@dataclass(frozen=True)
class SplitPiece:
    start_page: int  # 1-based, inclusive
    end_page: int  # inclusive
    title: str
    doc_type: str
    confidence: float

    def to_dict(self) -> dict:
        return {
            "start_page": self.start_page,
            "end_page": self.end_page,
            "title": self.title,
            "doc_type": self.doc_type,
            "confidence": self.confidence,
        }


@dataclass(frozen=True)
class SplitVerdict:
    """Outcome of detection. ``single`` → proceed with normal ingest (the
    common case and every fallback); ``multi`` → ``pieces`` holds ≥2 validated
    boundary pieces; ``needs_slow`` → route to the dedicated split lane
    (``slow_reason``: vlm | windows)."""

    kind: str
    pieces: list[SplitPiece] = field(default_factory=list)
    page_signals: list[PageSignal] = field(default_factory=list)
    slow_reason: str = ""

    @property
    def min_confidence(self) -> float:
        return min((p.confidence for p in self.pieces), default=0.0)


def single_verdict(signals: list[PageSignal] | None = None) -> SplitVerdict:
    return SplitVerdict(kind=VERDICT_SINGLE, page_signals=signals or [])


# ---------------------------------------------------------------------------
# Stage 1 — per-page text signals (blocking; callers run_in_executor)
# ---------------------------------------------------------------------------

def _squash_ws(text: str) -> str:
    return re.sub(r"[ \t\r\f\v]+", " ", text or "").strip()


def _snippet(text: str) -> str:
    """Head+tail snippet keeping the boundary-bearing regions of a page."""
    text = _squash_ws(text)
    if len(text) <= _SIGNAL_HEAD_CHARS + _SIGNAL_TAIL_CHARS:
        return text
    return (
        text[:_SIGNAL_HEAD_CHARS].rstrip()
        + " … "
        + text[-_SIGNAL_TAIL_CHARS:].lstrip()
    )


def _visible_chars(text: str) -> int:
    return sum(1 for c in text or "" if not c.isspace())


def _signals_from_page_texts(
    pages: list[str], file_path: str | None = None
) -> list[PageSignal]:
    from services.document_processor import DocumentProcessor

    blank_pages: set[int] = set()
    if settings.pdf_split_blank_fold_enabled and file_path:
        candidates = [
            i + 1 for i, raw in enumerate(pages)
            if _visible_chars(raw) <= _BLANK_MAX_TEXT_CHARS
        ]
        if candidates:
            blank_pages = _rendered_blank_pages(file_path, candidates)

    signals: list[PageSignal] = []
    for i, raw in enumerate(pages):
        if i + 1 in blank_pages:
            # A confirmed blank page is evidence, not an unreadable page: it
            # needs no VLM transcription and does not count towards the
            # slow-lane garbage fraction. The marker is added ALONGSIDE the
            # text layer, never instead of it: the boundary model and the
            # reviewer still see what the page carries.
            snippet = _snippet(raw)
            signals.append(
                PageSignal(
                    page=i + 1,
                    text=f"{_PLACEHOLDER_BLANK} {snippet}" if snippet else _PLACEHOLDER_BLANK,
                    quality_ok=True,
                    blank=True,
                )
            )
            continue
        usable, _reason = DocumentProcessor.assess_text_layer_quality(
            raw, page_count=1
        )
        signals.append(
            PageSignal(
                page=i + 1,
                text=_snippet(raw) if usable else _PLACEHOLDER_UNREADABLE,
                quality_ok=usable,
            )
        )
    return signals


@one_pdfium_call_at_a_time
def _pdfium_page_count(file_path: str) -> int | None:
    try:
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(file_path)
        try:
            return len(pdf)
        finally:
            pdf.close()
    except Exception:
        return None


@one_pdfium_call_at_a_time
def _pypdfium_page_texts(file_path: str) -> list[str]:
    """Fallback per-page extraction via pypdfium2 textpages."""
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(file_path)
    try:
        pages: list[str] = []
        for i in range(len(pdf)):
            try:
                textpage = pdf[i].get_textpage()
                # pypdfium2 4.x: get_text_bounded() (full page by default);
                # older releases only have get_text_range().
                if hasattr(textpage, "get_text_bounded"):
                    pages.append(textpage.get_text_bounded() or "")
                else:  # pragma: no cover - legacy pypdfium2
                    pages.append(textpage.get_text_range() or "")
            except Exception:
                pages.append("")
        return pages
    finally:
        pdf.close()


def extract_page_signals(file_path: str) -> list[PageSignal]:
    """Per-page text signals. Blocking — call via ``run_in_executor``. Returns
    ``[]`` on any failure (caller then treats the file as a single document).

    Primary extractor is poppler ``pdftotext -layout`` (via the canonical
    ``DocumentProcessor.extract_text_layer``, split on the ``\\f`` page
    separators): T-A0-1 established it as the ONLY extractor recovering
    subsetted no-ToUnicode-font tokens, and ``assess_text_layer_quality`` was
    calibrated on ITS output — feeding it pypdfium text would mis-route such
    files to the slow lane. pypdfium textpages are the fallback when poppler is
    unavailable/errored or its page segmentation disagrees with the real page
    count (e.g. the text-layer char cap truncated a very long document)."""
    from services.document_processor import DocumentProcessor

    try:
        page_count = _pdfium_page_count(file_path)
        text = DocumentProcessor.extract_text_layer(file_path)
        if text and page_count:
            pages = text.split("\f")
            # pdftotext emits a trailing \f after the last page
            if pages and pages[-1].strip() == "":
                pages = pages[:-1]
            if len(pages) == page_count:
                return _signals_from_page_texts(pages, file_path)
            logger.info(
                f"pdf-split: poppler page segmentation ({len(pages)}) disagrees "
                f"with page count ({page_count}) for {file_path} — falling back "
                f"to pypdfium textpages"
            )
        return _signals_from_page_texts(_pypdfium_page_texts(file_path), file_path)
    except Exception as e:
        logger.warning(f"pdf-split: page-signal extraction failed for {file_path}: {e}")
        return []


# ---------------------------------------------------------------------------
# Stage 2 — slow-lane classification
# ---------------------------------------------------------------------------

def _signal_line(sig: PageSignal) -> str:
    return f"Seite {sig.page}: {sig.text}"


def classify_slow_lane(signals: list[PageSignal]) -> str | None:
    """Return the slow-lane reason for this file, or None when the inline
    (document-worker) path may decide directly: usable text layer AND all
    signals fit one boundary-LLM window."""
    if not signals:
        return None  # nothing to analyze — inline path yields single-doc
    garbage = sum(1 for s in signals if not s.quality_ok)
    if not signals[0].quality_ok or (garbage / len(signals)) > _GARBAGE_FRACTION_SLOW:
        return SLOW_REASON_VLM
    total_chars = sum(len(_signal_line(s)) + 1 for s in signals)
    if total_chars > settings.pdf_split_window_chars:
        return SLOW_REASON_WINDOWS
    return None


# ---------------------------------------------------------------------------
# Stage 4 — validation (pure, unit-tested hard)
# ---------------------------------------------------------------------------

_MAX_TITLE = 200
_MAX_DOC_TYPE = 60


def _clean(value: Any, cap: int) -> str:
    return (str(value).strip())[:cap] if value is not None else ""


# 🛑 HOW LARGE MAY A CLOSED GAP BE (#1368, review addendum)
#
# The repair was UNBOUNDED at first, and that was a data defect: measured,
# `(1,2),(30,38)` over 38 pages produced `1-29, 30-38` -- a two-page letter
# became a 29-page document, and 27 pages of somebody else's mail sat under its
# title. The log reported it, but by then the pages were already filed wrongly.
# A warning AFTER the filing repairs no filing.
#
# What was meant were the blank backs of a duplex feed. In the real case each
# of the seven gaps was exactly ONE page; two additionally catches a separator
# sheet blank on both sides. Above that it is no longer a blank sheet but a
# lost document -- and then the fallback "one document" is right, because it is
# visibly wrong, whereas a wrong assignment looks like a successful cut.
_MAX_ABSORBED_GAP = 2


def validate_boundaries(
    raw: dict | None, start_page: int, end_page: int, *, absorb_gaps: bool = False
) -> list[SplitPiece] | None:
    """Coerce a raw LLM boundary payload into validated pieces covering
    ``start_page..end_page`` exactly: contiguous, non-overlapping, in order.
    Returns None when the payload cannot be salvaged (caller falls back to a
    single-document verdict).

    🛑 A GAP IS REPAIRED, NEVER AN OVERLAP (#1368)
    ==============================================
    An inbox fed in duplex (38 pages, document 460, 2026-10-04) stayed uncut
    although the model had correctly recognised nine documents: it simply left
    the blank backs out (6, 12, 18, 20, 30, 34, 38). The previously exact check
    discarded ALL NINE boundaries over that and fell back to "one document".
    With a duplex stack that is the normal case, not the exception.

    🛑 The prompt is NOT the cause and was therefore not touched. It already
    says so word for word (`prompts/pdf_split.yaml`, de AND en): a
    "[leere Seite]" is "NIE eine Dokumentgrenze und NIE ein eigenes Dokument;
    sie gehoeren zum vorhergehenden Dokument", and the ranges have to cover
    "lueckenlos, ueberlappungsfrei und aufsteigend". The model does not comply.
    Tightening it further would be a hope, not a repair.

    The gap is therefore closed EXACTLY as the prompt prescribes: skipped pages
    fall to the PRECEDING document. That is not guessing, it is applying the
    documented rule.

    What is NOT repaired:
    * **A gap over `_MAX_ABSORBED_GAP` pages** -- that is no longer a blank
      sheet but a lost document. See the reasoning there.
    * **Overlaps** (`s < expected_start`) -- a real contradiction; which page
      belongs to which document is then no longer determined.
    * **A missing head** (the first piece starts after `start_page`) -- there is
      no preceding document the pages could fall to.
    Both remain a reason to discard.

    🛑 `absorb_gaps` IS OPT-IN, AND FOR A REASON
    ============================================
    Only the MODEL path (`detect_boundaries`) repairs. Approval by a HUMAN
    (`pdf_split_proposals`, `/api/pdf-split`) stays strict: whoever submits
    ranges by hand should see a **422** and correct their mistake, not get a
    silent repair. A first draft changed the shared checker for all callers --
    `test_approve_non_covering_ranges_is_422` tripped over that, rightly.

    Every repair is LOGGED. A silent repair hides that the model disregards the
    instruction -- and that number is exactly what one needs to ever judge the
    prompt.
    """
    if not isinstance(raw, dict):
        return None
    docs = raw.get("documents")
    if not isinstance(docs, list) or not docs:
        return None

    pieces: list[SplitPiece] = []
    expected_start = start_page
    absorbed = 0
    for entry in docs:
        if not isinstance(entry, dict):
            return None
        try:
            s = int(entry.get("start_page"))
            e = int(entry.get("end_page"))
        except (TypeError, ValueError):
            return None
        if absorb_gaps and s > expected_start and pieces:
            # Gap: the skipped pages fall to the preceding document -- the
            # same rule the prompt gives the model.
            gap = s - expected_start
            if gap > _MAX_ABSORBED_GAP:
                logger.warning(
                    f"pdf-split: gap of {gap} pages before page {s} "
                    f"(range {start_page}-{end_page}) — too large for blank "
                    f"back sides, a whole document is missing here. Rejected "
                    f"instead of added to the preceding document."
                )
                return None
            absorbed += gap
            previous = pieces[-1]
            pieces[-1] = replace(previous, end_page=s - 1)
            expected_start = s
        if s != expected_start or e < s or e > end_page:
            return None
        try:
            conf = float(entry.get("confidence", 0.0))
        except (TypeError, ValueError):
            conf = 0.0
        conf = min(1.0, max(0.0, conf))
        pieces.append(
            SplitPiece(
                start_page=s,
                end_page=e,
                title=_clean(entry.get("title"), _MAX_TITLE),
                doc_type=_clean(entry.get("doc_type"), _MAX_DOC_TYPE),
                confidence=conf,
            )
        )
        expected_start = e + 1
    if expected_start != end_page + 1:
        if not absorb_gaps or not pieces:
            return None  # coverage gap at the tail
        # Gap at the tail: the same limit as in the middle.
        gap = end_page + 1 - expected_start
        if gap > _MAX_ABSORBED_GAP:
            logger.warning(
                f"pdf-split: gap of {gap} pages at the end "
                f"(range {start_page}-{end_page}) — too large for blank "
                f"back sides. Rejected."
            )
            return None
        absorbed += gap
        pieces[-1] = replace(pieces[-1], end_page=end_page)
    if absorbed:
        logger.info(
            f"pdf-split: {absorbed} skipped page(s) added to the preceding "
            f"document (pages {start_page}-{end_page}, "
            f"{len(pieces)} pieces) — the model left them out, the prompt "
            f"requires gap-free coverage"
        )
    return pieces


def fold_blank_pages(
    pieces: list[SplitPiece], blank_pages: set[int]
) -> list[SplitPiece]:
    """Fold blank pages into the document BEFORE them (pure).

    A blank page cannot start a document:
    * a piece made only of blank pages is merged into the PRECEDING piece --
      or, when it leads the file, into the FOLLOWING one (a blank first page
      attaches to the document after it);
    * blank pages at the HEAD of a later piece move to the preceding piece.

    Confidence: the surviving pieces keep exactly the confidence the model
    gave them -- a fold neither lowers nor raises it. A blank-only piece's own
    confidence is DROPPED with the piece (it rated a non-document), so it can
    no longer hold the whole batch under ``pdf_split_auto_threshold``. Title
    and doc_type are those of the real piece.

    The input must be contiguous; the output is contiguous over the same range
    and keeps every page. Fewer than two survivors = the caller's single
    verdict. Page count plays no role, only the per-page blank evidence."""
    if not blank_pages or not pieces:
        return list(pieces)

    def all_blank(p: SplitPiece) -> bool:
        return all(n in blank_pages for n in range(p.start_page, p.end_page + 1))

    out: list[SplitPiece] = []
    head: int | None = None  # start page of leading blank-only pieces
    for p in pieces:
        if all_blank(p):
            if out:
                out[-1] = replace(out[-1], end_page=p.end_page)
            elif head is None:
                head = p.start_page
            continue
        if out:
            # Leading blank pages of this piece belong to the preceding one.
            # (The piece is not all-blank, so the loop stops on a real page.)
            start = p.start_page
            while start in blank_pages:
                start += 1
            if start != p.start_page:
                out[-1] = replace(out[-1], end_page=start - 1)
                p = replace(p, start_page=start)
        elif head is not None:
            p = replace(p, start_page=head)
            head = None
        out.append(p)
    if not out:
        # Every page blank: one document over the whole range.
        return [replace(pieces[0], end_page=pieces[-1].end_page)]
    if out != pieces:
        logger.info(
            f"pdf-split: blank-page fold {len(pieces)} -> {len(out)} piece(s) "
            f"({len(blank_pages)} blank page(s))"
        )
    return out


# ---------------------------------------------------------------------------
# Stage 3 — boundary LLM call(s) with window batching
# ---------------------------------------------------------------------------

def _build_windows(signals: list[PageSignal]) -> list[list[PageSignal]]:
    """Batch page signals into page-contiguous windows under the configured
    character budget. Purely a context-batching mechanism: every page appears
    in exactly one window, and a window always contains at least one page even
    if that page alone exceeds the budget (snippets are capped, so this is a
    degenerate safety case, not an expected one)."""
    budget = settings.pdf_split_window_chars
    windows: list[list[PageSignal]] = []
    current: list[PageSignal] = []
    used = 0
    for sig in signals:
        cost = len(_signal_line(sig)) + 1
        if current and used + cost > budget:
            windows.append(current)
            current, used = [], 0
        current.append(sig)
        used += cost
    if current:
        windows.append(current)
    return windows


async def _boundary_call(
    lines: list[str],
    *,
    start_page: int,
    end_page: int,
    carry_start: int | None,
    llm_client: Any,
    lang: str,
) -> dict | None:
    """One strict-JSON boundary call over the given signal lines."""
    model = settings.ollama_chat_model or settings.ollama_model
    if not model:
        logger.warning("pdf-split: no chat model configured")
        return None

    # Minimal-skeleton fallback ONLY (house convention, meeting_minutes.py):
    # prompts/pdf_split.yaml is the single source of the boundary rules.
    system = prompt_manager.get(
        "pdf_split", "system",
        default=(
            "Du erkennst Dokumentgrenzen in einer PDF-Datei (Stapelscan) "
            "ausschliesslich anhand inhaltlicher Belege. Antworte NUR als JSON: "
            '{"documents": [{"start_page": 1, "end_page": 3, "title": "...", '
            '"doc_type": "...", "confidence": 0.0}]} — lückenlos, '
            "überlappungsfrei, aufsteigend über den ganzen Seitenbereich."
        ),
        lang=lang,
    )
    carry_note = ""
    if carry_start is not None and carry_start < start_page:
        carry_note = (
            f"Hinweis: Auf Seite {carry_start} beginnt ein Dokument, das sich "
            f"in diesen Ausschnitt fortsetzen kann. Das erste Dokument deiner "
            f"Antwort MUSS auf Seite {carry_start} beginnen.\n"
        )
    user = prompt_manager.get(
        "pdf_split", "user",
        default=(
            "{carry_note}Seitenbereich: {range_start} bis {range_end}.\n"
            "Seiteninhalte (Anfang … Ende jeder Seite):\n\n{pages}"
        ),
        lang=lang,
        carry_note=carry_note,
        range_start=carry_start if carry_start is not None else start_page,
        range_end=end_page,
        pages="\n".join(lines),
    )

    client = llm_client or get_default_client()
    response = await client.chat(
        model=model,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        options={"temperature": 0.1},
        **get_classification_chat_kwargs(model),
    )
    return parse_llm_json(extract_response_content(response) or "")


async def detect_boundaries(
    signals: list[PageSignal],
    *,
    llm_client: Any = None,
    lang: str = "de",
) -> SplitVerdict:
    """Boundary detection over prepared page signals. Handles arbitrary length
    via windowing with an open-trailing-piece carry: a non-final window's last
    piece may continue past the window edge, so it is re-decided by the next
    window (which is told the open document's start page).

    Anything unparseable/invalid collapses to a single-document verdict — with
    ONE exception: a transient LLM-infrastructure failure (host down, timeout,
    5xx) raises :class:`SplitTransientError` instead. Swallowing it would
    permanently commit a multi-document PDF as one combined document (COMPLETED
    → every re-push dedups), whereas raising lets the worker's PEL-retry
    taxonomy re-deliver the entry once the LLM host is back."""
    if not signals:
        return single_verdict(signals)
    if len(signals) == 1:
        # Analytic, not a heuristic: one page cannot contain two documents, so
        # the boundary call could only ever return "single" — skip the LLM
        # round-trip. (This is NOT a page-count gate on multi-doc candidates.)
        return single_verdict(signals)
    fold = settings.pdf_split_blank_fold_enabled
    blank_pages = {s.page for s in signals if s.blank} if fold else set()
    if fold and len(signals) - len(blank_pages) <= 1:
        # Analytic, like the one-page case: with at most one non-blank page the
        # fold can only ever leave one document -- skip the LLM round-trip.
        return single_verdict(signals)
    last_page = signals[-1].page

    try:
        windows = _build_windows(signals)
        pieces: list[SplitPiece] = []
        carry_start: int | None = None
        for w_idx, window in enumerate(windows):
            w_start, w_end = window[0].page, window[-1].page
            is_final = w_idx == len(windows) - 1
            raw = await _boundary_call(
                [_signal_line(s) for s in window],
                start_page=w_start,
                end_page=w_end,
                carry_start=carry_start,
                llm_client=llm_client,
                lang=lang,
            )
            effective_start = (
                carry_start if carry_start is not None and carry_start < w_start
                else w_start
            )
            window_pieces = validate_boundaries(
                raw, effective_start, w_end, absorb_gaps=True
            )
            if window_pieces is None:
                logger.info(
                    f"pdf-split: unusable boundary response for pages "
                    f"{effective_start}-{w_end} — single-document verdict"
                )
                return single_verdict(signals)
            if is_final:
                pieces.extend(window_pieces)
            else:
                # The last piece may continue past the window edge; the next
                # window re-decides it from its start page.
                pieces.extend(window_pieces[:-1])
                carry_start = window_pieces[-1].start_page

        # Final coverage check on the merged pieces directly (no dict
        # round-trip — that would couple correctness to to_dict key names):
        # contiguous, in order, covering first..last page exactly.
        if len(pieces) < 2:
            return single_verdict(signals)
        expected = signals[0].page
        for p in pieces:
            if p.start_page != expected or p.end_page < p.start_page:
                logger.warning(
                    f"pdf-split: window merge produced a non-contiguous piece "
                    f"list at page {expected} — single-document verdict"
                )
                return single_verdict(signals)
            expected = p.end_page + 1
        if expected != last_page + 1:
            logger.warning(
                "pdf-split: window merge left a coverage gap at the tail — "
                "single-document verdict"
            )
            return single_verdict(signals)
        if fold:
            # After the window merge, before the verdict: the review proposal
            # and the persisted plan both carry the folded pieces, so a
            # replayed plan is exactly what was judged.
            pieces = fold_blank_pages(pieces, blank_pages)
            if len(pieces) < 2:
                return single_verdict(signals)
        return SplitVerdict(kind=VERDICT_MULTI, pieces=pieces, page_signals=signals)
    except SplitTransientError:
        raise
    except Exception as e:
        if is_llm_transient(e):
            raise SplitTransientError(
                f"boundary detection hit a transient LLM failure: {e}"
            ) from e
        logger.warning(f"pdf-split: boundary detection failed: {e}")
        return single_verdict(signals)


# ---------------------------------------------------------------------------
# Slow-lane VLM fill-in (PR3): transcribe garbage pages so the boundary call
# has evidence for every page. Plain-text answers ONLY — never JSON from the
# VLM (qwen3-vl think-buffer trap, see paperless_metadata_extractor).
# ---------------------------------------------------------------------------

@one_pdfium_call_at_a_time
def _render_page_b64(file_path: str, page_number: int) -> str | None:
    """Render ONE page to a base64 PNG for the VLM (blocking — executor).
    Mirrors DocumentProcessor._render_page_b64 (1-based here), so the slow
    lane renders exactly the garbage pages instead of a head slice."""
    import base64
    import io

    try:
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(file_path)
        try:
            if page_number < 1 or page_number > len(pdf):
                return None
            pil = pdf[page_number - 1].render(scale=_RENDER_SCALE).to_pil()
            buf = io.BytesIO()
            pil.save(buf, format="PNG")
            return base64.b64encode(buf.getvalue()).decode()
        finally:
            pdf.close()
    except Exception as e:
        logger.warning(f"pdf-split: VLM page render failed for {file_path}: {e}")
        return None


def _page_is_blank(image_b64: str) -> bool:
    """True when a rendered page carries no ink at all.

    Only ever consulted AFTER the VLM answered with empty text — it confirms
    that answer, it never decides on its own. The VLM alone is not enough: a
    thinking model can trap its transcription in the think buffer and return
    empty content for a page full of text, and calling that page blank would
    hide it from the boundary call."""
    import base64
    import io

    try:
        from PIL import Image

        with Image.open(io.BytesIO(base64.b64decode(image_b64))) as im:
            histogram = im.convert("L").histogram()
    except Exception as e:
        logger.warning(f"pdf-split: blank-page check failed: {e}")
        return False
    return _histogram_is_blank(histogram)


@one_pdfium_call_at_a_time
def _rendered_blank_pages(file_path: str, pages: list[int]) -> set[int]:
    """The subset of ``pages`` (1-based) whose rendered image carries no ink.
    Blocking (runs inside ``extract_page_signals``' executor). Any render
    failure leaves that page out — an unverifiable page is never blank."""
    out: set[int] = set()
    try:
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(file_path)
    except Exception as e:
        logger.warning(f"pdf-split: blank-page render failed for {file_path}: {e}")
        return out
    try:
        for page in pages:
            if page < 1 or page > len(pdf):
                continue
            try:
                pil = pdf[page - 1].render(scale=_RENDER_SCALE).to_pil()
                histogram = pil.convert("L").histogram()
            except Exception as e:
                logger.warning(
                    f"pdf-split: blank-page render of page {page} failed: {e}"
                )
                continue
            if _histogram_is_blank(histogram, _FOLD_BLANK_INK_FRACTION):
                out.add(page)
    finally:
        pdf.close()
    return out


def _histogram_is_blank(
    histogram: list[int], max_ink_fraction: float = _BLANK_INK_FRACTION
) -> bool:
    """Ink floor over a greyscale histogram (see the _INK_DELTA comment).
    ``max_ink_fraction``: the slow lane's floor by default, the fold passes
    its stricter one."""
    total = sum(histogram)
    if total == 0:
        return False
    # The paper is the dominant tone in the bright half. A page that is mostly
    # dark has no real paper peak there, so nearly everything reads as ink.
    paper = max(range(_PAPER_MIN_LEVEL, 256), key=histogram.__getitem__)
    ink_level = max(0, paper - _INK_DELTA)
    return sum(histogram[:ink_level]) / total <= max_ink_fraction


async def vlm_fill_signals(
    file_path: str,
    signals: list[PageSignal],
    *,
    ollama_service: Any = None,
) -> VlmFillResult:
    """Replace garbage-page placeholders with VLM transcriptions. Returns the new
    signal list with resolved / transcribed / failed page counts.

    A page is resolved when the VLM transcribed it, or when the VLM answered
    with nothing AND the page image carries no ink — a blank page (typically a
    duplex reverse side) is evidence, not an outage. Counting it as unresolved
    made a stack whose only garbage pages were blank backs look exactly like a
    dead vision host, so the slow lane retried it until it gave up and filed
    the whole stack as ONE document.

    Deliberately NO page cap (user requirement — cost is bounded by the
    per-call timeout and the dedicated worker's isolation, not by skipping
    pages). A page whose render or transcription fails keeps its placeholder —
    the boundary prompt treats unreadable pages as continuation pages. Never
    raises for per-page failures; a missing vision model returns unchanged."""
    if not settings.ollama_vision_model:
        return VlmFillResult(signals)

    if ollama_service is None:
        from services.ollama_service import OllamaService

        ollama_service = OllamaService()

    loop = asyncio.get_running_loop()
    out = list(signals)
    resolved = transcribed = failed = 0
    for i, sig in enumerate(out):
        if sig.quality_ok:
            continue
        b64 = await loop.run_in_executor(
            None, _render_page_b64, file_path, sig.page
        )
        if not b64:
            continue
        try:
            text = await asyncio.wait_for(
                ollama_service.extract_text_from_image(b64),
                timeout=settings.pdf_split_vlm_page_timeout_s,
            )
        except TimeoutError:
            logger.warning(
                f"pdf-split: VLM transcription of page {sig.page} timed out "
                f"({settings.pdf_split_vlm_page_timeout_s}s) — keeping placeholder"
            )
            failed += 1
            continue
        except Exception as e:
            logger.warning(
                f"pdf-split: VLM transcription of page {sig.page} failed: {e}"
            )
            failed += 1
            continue
        if text is None:
            failed += 1  # the call failed — keep the placeholder
            continue
        if text.strip():
            resolved_text = _snippet(text)
            transcribed += 1
        elif await loop.run_in_executor(None, _page_is_blank, b64):
            resolved_text = _PLACEHOLDER_BLANK
        else:
            continue  # empty answer but ink on the page — still unreadable
        out[i] = PageSignal(
            page=sig.page,
            text=resolved_text,
            quality_ok=True,
            via_vlm=True,
            blank=(
                resolved_text == _PLACEHOLDER_BLANK
                and settings.pdf_split_blank_fold_enabled
            ),
        )
        resolved += 1
    return VlmFillResult(out, resolved, transcribed, failed)
