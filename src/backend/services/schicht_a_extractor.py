"""Schicht A field extractor — structured facts from a document's ``field_text``.

Runs as the ``post_document_ingest`` consumer (see
``schicht_a_post_document_ingest_hook``). Hybrid by design:

  * **Deterministic layer** — regex over a *whitespace-normalized* view of the
    text for the two identifiers whose format is fixed AND whose recovery the
    normalization step gates: **Steuernummer** and **IBAN**. poppler
    ``pdftotext -layout`` letter-spaces wide-tracked lines, so a Steuernummer
    arrives as ``11 4 / 5 8 7 6 / 5 2 9 3`` and the keyword as
    ``S t e u e r n u m m e r``. We collapse intra-number spacing for value
    extraction and fully squish for keyword-presence gating. Deterministic =
    high trust, no LLM cost, the ``normalized_value`` is exact-matchable.

  * **LLM layer** — obligations (zahlung/kuendigung/widerspruch/… with a
    date/amount/legal_gate, recall being the safety axis) plus universal facts
    (issuer, total, Rechnungsnummer). Mirrors ``PaperlessMetadataExtractor``:
    classification kwargs + thinking-model-safe ``extract_response_content``.

The extractor is pure (text in, typed facts out). Storage as atoms lives in the
hook. Spec: ``tests/eval/schicht_a_fixtures_local/labels.yaml`` (local/gitignored).
"""
from __future__ import annotations

import asyncio
import contextlib
import re
import secrets
import time
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from models.database import (
    DOC_FACT_CATEGORY_IDENTIFIER,
    DOC_FACT_CATEGORY_OBLIGATION,
    DOC_FACT_CATEGORY_UNIVERSAL,
    DOC_FACT_SOURCE_DETERMINISTIC,
    DOC_FACT_SOURCE_LLM,
)
from services.bank_facts import (
    BOOKING_KIND,
    compose_booking,
    fold_bank_kind,
    ground_booking_parts,
    parse_normalized_booking,
    slash_day_first,
    statement_period,
)
from services.fact_grounding import (
    PART_METER_UNGROUNDED,
    PART_UNIT_UNGROUNDED,
    GroundingText,
    admit,
)
from services.lease_facts import (
    LEASE_ENTRY_KEYS,
    LEASE_KINDS,
    LEASE_PREPAYMENT_KIND,
    LEASE_QUANTITY_KINDS,
    compose_lease_fact,
    fold_lease_kind,
    ground_lease_parts,
    identity_text,
)
from services.meter_facts import (
    METER_NUMBER_KIND,
    METER_READING_KIND,
    assign_sole_meter,
    clean_language,
    compose_reading,
    fold_meter_kind,
    is_quantity_kind,
    parse_normalized_reading,
)
from services.prompt_manager import prompt_manager
from services.schicht_a_progress import POLL_INTERVAL_S, ProgressWatch
from services.schicht_a_stream import STOP_NO_ENTRY, AnswerWatch
from services.schicht_a_windowing import (
    MIN_ANSWER_TOKENS,
    PageWindow,
    looks_like_table,
    merge_window_facts,
    num_ctx_from_show,
    page_window_plan,
    slot_context_from_props,
    split_windows,
    window_chars_for_context,
)
from utils.config import settings
from utils.llm_client import (
    FallbackContextTooSmall,
    extract_response_content,
    get_classification_chat_kwargs,
    get_default_client,
    use_openai_for_tier,
)
from utils.log_safety import error_text_without_content

# Obligations that are ALWAYS human-confirmed regardless of what the LLM says
# about legal_gate (golden set: statutory remedy => mandatory review). Now that
# the obligation kind is an OPEN label (no fixed enum), match keywords on the
# kind OR the excerpt — an exact-kind set would miss e.g. a "termin" whose
# excerpt cites a Widerspruch. Recall-first: over-gating only adds a review
# step, a missed statutory deadline is the real harm.
_LEGAL_GATE_KEYWORDS = (
    "widerspruch", "einspruch", "klage", "rechtsbehelf",
    "berufung", "beschwerde", "revision",
)
# Left-boundary (prefix) match, NOT \bword\b: German legal terms compound
# ("Widerspruchsfrist", "Klageschrift"), so the right edge must stay open to keep
# recall. The left \b kills the substring false positives where the keyword is a
# suffix/infix ("Anklage", "Beklagte", "Preisrevision", "Verklagen").
_LEGAL_GATE_RE = re.compile(r"\b(?:" + "|".join(_LEGAL_GATE_KEYWORDS) + r")")

# The window size is derived from the context ONE slot of the model server
# offers (llama-server /props, Ollama /api/show), minus the prompt and room for
# the answer (schicht_a_windowing.window_chars_for_context). Only when the server
# cannot tell is this used -- the size one call was proven with -- and the run
# counts it (window_size_fallback). Every window is read, one after the other:
# a long document never holds more than one slot.
_FALLBACK_WINDOW_CHARS = 12_000
# How long the server's answer to "what is your context" may take; a slow or
# absent answer costs the fallback size, never the extraction.
_CONTEXT_PROBE_TIMEOUT_S = 5.0
# Below this a window refused by the fail-over is not split further; it takes
# the emergency path's own handling.
_MIN_RESPLIT_CHARS = 500
# No cap on how many facts or obligations a document keeps: a model entry is
# admitted when the text holds it (services/fact_grounding.py). This bounds only
# the INPUT of the title prompt (the first facts name issuer, type and date);
# every fact is stored either way.
_MAX_TITLE_FACTS = 120


def _as_list(value: object) -> list:
    """Coerce untrusted LLM JSON to a list. A truthy non-list (dict/int/str)
    would otherwise survive ``x or []`` and reach a slice/iteration that raises
    out of _facts_from_payload — discarding the whole batch. Anything that isn't
    a list becomes []."""
    return value if isinstance(value, list) else []


def _is_legal_gate(kind: str, excerpt: object) -> bool:
    """A statutory-remedy deadline (Widerspruch/Einspruch/Klage…) always needs
    human confirmation. Keyword-matched across the kind AND the excerpt so an
    open/free kind label can't slip a legal deadline past the gate."""
    hay = f"{kind} {excerpt or ''}".lower()
    return _LEGAL_GATE_RE.search(hay) is not None

# Steuernummer: German tax number, NN(N)/NNN(N)/NNNN(N). Distinctive enough that
# a keyword gate (below) is the precision guard, not the pattern alone.
_STEUERNUMMER_RE = re.compile(r"\b(\d{2,3}/\d{3,4}/\d{4,5})\b")
# German IBAN: DE + 2 check digits + 18 digits = 22 chars, no internal spaces
# after full-collapse. DE\d{20} is specific enough that a spurious 20-digit run
# is vanishingly rare.
_IBAN_DE_RE = re.compile(r"\b(DE\d{20})\b")


class ExtractedFact(BaseModel):
    """One fact, shaped to the ``document_facts`` row it becomes."""
    category: str                         # identifier | obligation | universal
    kind: str                             # steuernummer | zahlung | issuer | ...
    value: str                            # verbatim value / short summary
    normalized_value: str | None = None   # whitespace-collapsed (identifiers)
    excerpt: str | None = None            # verbatim source span (trust anchor)
    obligation_date: date | None = None
    amount_value: Decimal | None = None
    amount_currency: str | None = None
    legal_gate: bool = False
    payment_method: str | None = None
    confidence: float | None = None
    source: str = DOC_FACT_SOURCE_DETERMINISTIC


class SchichtAResult(BaseModel):
    facts: list[ExtractedFact] = Field(default_factory=list)
    error: str | None = None
    # How much of the text the LLM pass read (counts only; 0 = not recorded).
    windows: int = 0
    failed_windows: int = 0
    chars: int = 0


# ``SchichtAResult.error`` values. PARTIAL: a long text was read in windows and
# at least one window failed — the facts of the others are in the result.
ERROR_LLM_FAILED = "llm_extraction_failed"
ERROR_LLM_PARTIAL = "llm_extraction_partial"


_UNSET = object()


@dataclass
class ExtractionRun:
    """What the last LLM pass of an extractor did — counts only, no content."""
    chars: int = 0
    windows: int = 0
    window_chars: int = 0
    # 1 when the server did not state its context and the window size fell
    # back to _FALLBACK_WINDOW_CHARS.
    window_size_fallback: int = 0
    # Windows split again because the primary was down and the fail-over
    # model's context could not hold them (nothing cut, every piece sent).
    fallback_resplit_windows: int = 0
    # Readings without a meter given the document's only meter (assign_sole_meter).
    reading_meter_inferred: int = 0
    # 1 when the caller passed no page texts (plain text, an old path): windows
    # were cut from field_text at the context size instead of one per page.
    page_info_missing: int = 0
    pages: int = 0
    # Windows that produced no answer at all -- once per window, however many
    # fail-over pieces it was split into.
    failed_windows: int = 0
    # Fail-over pieces (fallback_resplit_windows) that failed; their window
    # counts in failed_windows only when none of its pieces answered.
    failed_failover_pieces: int = 0
    # Per failed call, content-free: exception class, where it failed
    # (STAGE_*), seconds since the call started, seconds since the last
    # streamed chunk, chunks and characters streamed until then.
    window_failures: list[dict[str, Any]] = field(default_factory=list)
    # Per window, content-free (window_meter_stats): page, overlap, meter facts
    # and the readings whose meter stands only on the previous page.
    window_stats: list[dict[str, Any]] = field(default_factory=list)
    # Answers stopped because they streamed far beyond their longest entry
    # without completing one (schicht_a_stream.STOP_NO_ENTRY); also counted in
    # stalled_windows.
    stalled_no_entry: int = 0
    # Calls the server reported no progress on (schicht_a_progress) and that
    # were therefore sent once more, fresh.
    no_progress_retries: int = 0
    # Calls whose progress could not be told: our slot not identified
    # (progress_unknown), or no progress source at all -- no llama-server
    # /slots or /metrics, e.g. the Ollama path (progress_unavailable). Those
    # keep today's behaviour.
    progress_unknown: int = 0
    progress_unavailable: int = 0
    # Windows whose answer fell into a loop and was stopped (services/
    # schicht_a_stream.py): everything up to the loop is kept, the window
    # counts as answered, not as failed.
    stalled_windows: int = 0
    document_language: str | None = None
    duplicates: int = 0
    # Model entries NOT admitted because the text does not hold them, by
    # content-free reason (fact_grounding.REASON_*) -> count; and per entry
    # (reason, category, kind) for a measuring script -- kept in memory only,
    # never logged (a kind is a model label).
    dropped_ungrounded: dict[str, int] = field(default_factory=dict)
    dropped_entries: list[tuple[str, str, str]] = field(default_factory=list)
    # Meter-reading parts removed from the normalized form because the text
    # does not hold them (meter_ungrounded / unit_ungrounded) -> count.
    reading_parts_dropped: dict[str, int] = field(default_factory=dict)
    readings_without_normalized_form: int = 0
    # The same number by reason: reading_ambiguous / reading_contradiction /
    # reading_split_number / reading_several_numbers / reading_malformed_<branch>
    # (meter_facts.MALFORMED_REASONS) -> count.
    unreadable_readings: dict[str, int] = field(default_factory=dict)
    # Notes on readings, content-free: read_with_trailing_text /
    # read_with_trailing_digits (text behind a read number that is no unit),
    # read_with_meter_is_unit (`meter` held only a unit, taken as no meter) -> count.
    reading_notes: dict[str, int] = field(default_factory=dict)
    # Drifted meter labels folded to the fixed kinds, by suffix class
    # (start / end / no_role / compound) -> count (meter_facts.fold_meter_kind).
    kind_folded: dict[str, int] = field(default_factory=dict)
    # Lease facts (SCHICHT_A_LEASE_FACTS_ENABLED, services/lease_facts.py):
    # whether the block was on for this run, and content-free counts --
    # drifted labels folded, by the fixed kind they were folded to; parts left
    # out of the normalized form, by reason (lease_facts.UNREAD_*); parts
    # dropped at admission because the text does not hold them
    # (lease_facts.PART_*) -> count.
    lease_facts: bool = False
    lease_folded: dict[str, int] = field(default_factory=dict)
    lease_unread: dict[str, int] = field(default_factory=dict)
    lease_parts_dropped: dict[str, int] = field(default_factory=dict)
    # Bank-statement block (SCHICHT_A_BANK_TRANSACTIONS_ENABLED, services/
    # bank_facts.py): whether it was on for this run, and content-free counts --
    # `buchung` facts kept with a normalized form, those without one by reason
    # (booking_<reason>), notes (booking_note_<note>), parts dropped by
    # grounding (bank_facts.PART_*), drifted labels folded by class.
    bank_bookings: bool = False
    bookings: int = 0
    unreadable_bookings: dict[str, int] = field(default_factory=dict)
    booking_notes: dict[str, int] = field(default_factory=dict)
    booking_parts_dropped: dict[str, int] = field(default_factory=dict)
    booking_kind_folded: dict[str, int] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Normalization — the load-bearing step
# ---------------------------------------------------------------------------


def normalize_field_text(text: str) -> str:
    """Collapse poppler ``-layout`` intra-number letter-spacing.

    ``11 4 / 5 8 7 6 / 5 2 9 3`` -> ``114/5876/5293``. Only collapses a run of
    whitespace when BOTH neighbours are a digit or ``/`` — so prose words and
    normal spacing are untouched; only spaced-out numeric identifiers close up.
    """
    if not text:
        return ""
    return re.sub(r"(?<=[\d/])\s+(?=[\d/])", "", text)


def _squish(text: str) -> str:
    """Strip every non-alphanumeric and lowercase — a keyword-presence view that
    survives arbitrary letter-spacing (``S t e u e r n u m m e r`` -> contains
    ``steuernummer``). Boolean gate only; never used for value extraction."""
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _fact_identity_key(
    category: object, kind: object, normalized_value: object, value: object
) -> tuple[str, str, str]:
    """Stable cross-re-extraction identity for a fact row.

    A re-extraction recreates the whole ``document_facts`` set from scratch
    (new ids, new atoms), so a per-fact tier override (``tier_overridden``)
    can only be carried forward by matching a freshly-extracted fact to its
    prior version on *content* identity, not row id.

    Identity = ``(category, kind, value-signature)`` where the value signature
    prefers ``normalized_value`` (identifiers — the whitespace-collapsed form
    is the stable anchor) and falls back to ``value`` (obligations / universals
    whose value is a short summary). Both are ``_squish``-ed so arbitrary
    poppler letter-spacing / case differences between two OCR passes don't
    break the match. Deterministic regex facts (identifiers) match reliably;
    LLM summaries may drift between passes — a drifted summary simply doesn't
    match and the re-extracted fact reverts to the doc tier (the documented
    fail-safe: never MORE visible than the parent doc).

    A lease kind keys on its normalized form AND its value
    (``lease_facts.identity_text``): ``role=mieter`` is every tenant's form, and
    one tenant's override must not be carried to the other.
    """
    sig_src = identity_text(kind, normalized_value, value)
    if sig_src is None:
        sig_src = normalized_value if (normalized_value not in (None, "")) else value
    return (
        str(category or "").lower(),
        str(kind or "").lower(),
        _squish(str(sig_src or "")),
    )


# ---------------------------------------------------------------------------
# Deterministic identifier extraction
# ---------------------------------------------------------------------------


def extract_identifiers(field_text: str) -> list[ExtractedFact]:
    """Steuernummer + IBAN from a whitespace-normalized view. Keyword-gated for
    precision (recall is the safety axis, but a bare NN/NNNN/NNNN run with no
    'steuernummer' anywhere in the doc is more likely a coincidence than a tax
    number). De-duplicated by normalized value."""
    if not field_text:
        return []
    norm = normalize_field_text(field_text)
    facts: list[ExtractedFact] = []
    seen: set[tuple[str, str]] = set()

    for m in _STEUERNUMMER_RE.finditer(norm):
        # Co-location gate: the keyword must sit NEAR this number, not merely
        # somewhere in the document. A whole-doc "steuernummer" check turns any
        # slash-grouped run (date ranges, article/order numbers) on an invoice
        # that merely mentions the word in a footer into a false fact. Squish a
        # local window so a letter-spaced keyword ("S t e u e r n u m m e r")
        # still matches.
        window = _squish(norm[max(0, m.start() - 120):m.end() + 20])
        if "steuernummer" not in window and "stnr" not in window:
            continue
        val = m.group(1)
        key = ("steuernummer", val)
        if key in seen:
            continue
        seen.add(key)
        facts.append(ExtractedFact(
            category=DOC_FACT_CATEGORY_IDENTIFIER,
            kind="steuernummer",
            value=val,
            normalized_value=val,
            excerpt=_window(norm, m.start(), m.end()),
            confidence=0.95,
            source=DOC_FACT_SOURCE_DETERMINISTIC,
        ))

    # IBAN from the SAME intra-number-normalized view: group-spacing
    # ("DE89 3704 0044 …") closes up to "DE89370400440532013000", while word
    # spacing is preserved so the trailing \b still holds (a full collapse would
    # merge the IBAN with the next word and lose the boundary).
    for m in _IBAN_DE_RE.finditer(norm):
        val = m.group(1)
        key = ("iban", val)
        if key in seen:
            continue
        seen.add(key)
        facts.append(ExtractedFact(
            category=DOC_FACT_CATEGORY_IDENTIFIER,
            kind="iban",
            value=val,
            normalized_value=val,
            excerpt=val,
            confidence=0.97,
            source=DOC_FACT_SOURCE_DETERMINISTIC,
        ))

    return facts


def _window(text: str, start: int, end: int, pad: int = 40) -> str:
    """A short verbatim span around a match, for the trust anchor."""
    return text[max(0, start - pad):min(len(text), end + pad)].strip()


# ---------------------------------------------------------------------------
# LLM obligation + universal-fact extraction
# ---------------------------------------------------------------------------


class SchichtAExtractor:
    """Hybrid extractor. One per request; ``llm_client`` injectable for tests."""

    def __init__(self, llm_client: Any = None, context_probe: Any = None, progress_source: Any = None):
        self._llm_client = llm_client
        # Where the call's progress is asked (``slots()``, ``metrics()``,
        # ``interval``); default: the configured llama-server, None without one.
        self._progress_source = progress_source if progress_source is not None else _default_progress_source()
        # async (model) -> context tokens of one server slot, or None. Default:
        # ask the configured model server (_server_slot_context).
        self._context_probe = context_probe or _server_slot_context
        self.last_run = ExtractionRun()
        self._progress: _CallProgress | None = None    # the current model call

    async def extract(
        self, field_text: str, *, lang: str = "de", pages: list[str] | None = None,
    ) -> SchichtAResult:
        """Deterministic identifiers + LLM obligations/universal facts, merged
        and de-duplicated. Never raises — extraction failure returns whatever the
        deterministic layer found plus ``error`` set. ``pages``: ``field_text``
        page by page (the processor's ``field_pages``) -- one window per page;
        None = the caller has no page info (counted, ``page_info_missing``)."""
        if not field_text or not field_text.strip():
            return SchichtAResult(facts=[])

        facts = extract_identifiers(field_text)
        seen_ident = {(f.kind, f.normalized_value or f.value) for f in facts}

        error: str | None = None
        self.last_run = ExtractionRun()
        try:
            llm_facts = await self._extract_llm(field_text, lang=lang, pages=pages)
            for f in llm_facts:
                # Don't let the LLM duplicate an identifier the deterministic
                # layer already nailed (its normalized form is authoritative).
                # Compare on the SAME key the dedup set uses — the LLM's raw value
                # is usually space-grouped ("DE89 3704 …"), so keying on f.value
                # would miss the dupe; key on its normalized_value.
                if f.category == DOC_FACT_CATEGORY_IDENTIFIER and (
                    f.kind, f.normalized_value or f.value
                ) in seen_ident:
                    continue
                facts.append(f)
            if self.last_run.failed_windows or self.last_run.failed_failover_pieces:
                # Not every window answered: the facts in hand are real, the
                # set is incomplete. The hook stores them on a first extraction
                # and keeps the prior LLM facts on a re-extraction.
                error = ERROR_LLM_PARTIAL
        except Exception as e:
            logger.warning(f"Schicht A LLM extraction failed: {e}")
            error = ERROR_LLM_FAILED

        run = self.last_run
        return SchichtAResult(
            facts=facts, error=error, windows=run.windows,
            failed_windows=run.failed_windows, chars=run.chars,
        )

    async def _extract_llm(
        self, field_text: str, *, lang: str, pages: list[str] | None = None,
    ) -> list[ExtractedFact]:
        """The LLM facts of the whole text.

        A text that fits one window is ONE call. A longer one is read in
        overlapping windows -- ALL of it, sequentially -- and the facts of the
        windows are merged. The window size follows the model server's context
        (:meth:`_window_chars`). A failing window does not cost the others (it is
        counted in ``last_run.failed_windows``); only when NO window answers
        does this raise, as the single call does.
        """
        model = (
            settings.schicht_a_extraction_model
            or settings.ollama_chat_model
            or settings.ollama_model
        )
        if not model:
            raise RuntimeError("No extraction model configured")

        # The conditional prompt blocks, read ONCE per document: every window,
        # the window size and the mapping of every answer use the same flags.
        lease_facts = bool(settings.schicht_a_lease_facts_enabled)
        bank_bookings = bool(settings.schicht_a_bank_transactions_enabled)
        size, fallback = await self._window_chars(
            model, lang=lang, lease_facts=lease_facts, bank_bookings=bank_bookings)
        # One window per PAGE: a model call yields a bounded number of facts
        # whatever its input length (measured: context-sized windows, every
        # bill one call, 489 facts against 769), so the page is the unit. A
        # page longer than the context allows is cut further. Without page
        # info: paragraph/line cutting at the context size, counted.
        has_pages = bool(pages) and any(p.strip() for p in pages)
        plan = (page_window_plan(pages, size=size) if has_pages
                else [PageWindow(text=w, page=-1, previous=-1, overlap="")
                      for w in split_windows(field_text, size=size)])
        windows = [w.text for w in plan]
        run = self.last_run = ExtractionRun(
            chars=len(field_text), windows=len(windows), window_chars=size,
            window_size_fallback=int(fallback), page_info_missing=int(not has_pages),
            pages=sum(1 for p in pages or [] if p.strip()),
            lease_facts=lease_facts, bank_bookings=bank_bookings,
        )
        if fallback:
            logger.warning(
                f"Schicht A: the model server did not state its context; windows of "
                f"{size} characters (the fallback size)"
            )

        payloads: list[dict] = []
        payload_window: list[int] = []     # the window index of each payload
        failed: set[int] = set()
        for number, window in enumerate(windows, start=1):
            # One after the other: the model server is shared.
            self._progress = None
            try:
                got = await self._window_payloads(window, lang=lang, model=model)
                payloads.extend(got)
                payload_window.extend([number - 1] * len(got))
            except Exception as e:
                self._record_failure(e, f"window {number}/{len(windows)}")
                if len(windows) == 1:
                    raise
                run.failed_windows += 1
                failed.add(number - 1)
        if not payloads:
            raise ValueError("no window produced a usable answer")

        # The language of the DOCUMENT is decided once — by the first window
        # that states it — and applies to every window: a later window may be
        # a bare table that says nothing about its language.
        run.document_language = next(
            (lang_ for lang_ in map(_document_language, payloads) if lang_), None
        )
        stats: dict[str, int] = {}

        def ground() -> list[list[ExtractedFact]]:
            # The page texts are the same content as field_text, but Docling's
            # per-page export may join items differently: ground against both.
            grounding = GroundingText(
                field_text + ("\n\n" + "\n\n".join(pages) if has_pages else ""))
            return [
                self._admit(
                    _facts_from_payload(p, document_language=run.document_language, stats=stats,
                                        lease_facts=run.lease_facts, bank_bookings=run.bank_bookings),
                    grounding,
                )
                for p in payloads
            ]

        # Normalizing a long document and searching it for every entry is CPU
        # work of seconds: in a thread, so the event loop serves other requests.
        per_window = await asyncio.to_thread(ground)
        run.window_stats = window_meter_stats(
            plan, per_window, payload_window, pages if has_pages else None, failed)
        if run.dropped_ungrounded:
            logger.info(
                f"Schicht A: model entries not found in the text and not kept: {run.dropped_ungrounded}"
            )
        if run.reading_parts_dropped:
            logger.info(
                f"Schicht A: meter-reading parts not found in the text, dropped from the "
                f"normalized form: {run.reading_parts_dropped}"
            )
        # A reading the model gave no meter belongs to the document's only
        # meter, if it has exactly one (never a guess between two). Before the
        # merge, so a reading seen with and without its meter is one reading.
        run.reading_meter_inferred = assign_sole_meter([f for window in per_window for f in window])
        if run.reading_meter_inferred:
            logger.info(
                f"Schicht A: {run.reading_meter_inferred} reading(s) without a meter "
                f"assigned to the document's only meter"
            )
        if len(per_window) == 1:
            facts = per_window[0]
        else:
            facts, merged = merge_window_facts(per_window)
            run.duplicates = merged.duplicates
            logger.info(
                f"Schicht A: {len(windows)} windows ({run.failed_windows} failed), "
                f"{len(facts)} fact(s) after removing {merged.duplicates} duplicate(s)"
            )
        unreadable = {
            reason: n for reason, n in stats.items() if reason.startswith("reading_")
        }
        if unreadable:
            run.readings_without_normalized_form = sum(unreadable.values())
            run.unreadable_readings = dict(unreadable)
            logger.warning(
                f"Schicht A: meter reading(s) stored without a normalized form: {unreadable} "
                f"(document language: {run.document_language or 'not stated'})"
            )
        run.reading_notes = {
            note: n for note, n in stats.items() if note.startswith("read_with_")
        }
        run.kind_folded = {
            name.removeprefix("kind_folded_"): n for name, n in stats.items()
            if name.startswith("kind_folded_")
        }
        if run.kind_folded:
            logger.info(f"Schicht A: drifted meter labels folded to the fixed kinds: {run.kind_folded}")
        if run.lease_facts:
            self._log_lease(stats)
        if run.bank_bookings:
            self._log_bookings(facts, stats)
        if stats.get("amount_dropped_quantity"):
            logger.info(
                f"Schicht A: money amount dropped on {stats['amount_dropped_quantity']} "
                f"consumption/meter fact(s)"
            )
        return facts

    def _log_lease(self, stats: dict[str, int]) -> None:
        """Content-free counts of the lease block on ``last_run`` and in the log."""
        run = self.last_run
        run.lease_folded = {
            name.removeprefix("lease_folded_"): n for name, n in stats.items()
            if name.startswith("lease_folded_")
        }
        run.lease_unread = {
            name.removeprefix("lease_unread_"): n for name, n in stats.items()
            if name.startswith("lease_unread_")
        }
        if run.lease_folded:
            logger.info(f"Schicht A: drifted lease labels folded to the fixed kinds: {run.lease_folded}")
        if run.lease_unread:
            logger.info(f"Schicht A: lease-fact parts left out of the normalized form: {run.lease_unread}")
        if run.lease_parts_dropped:
            logger.info(
                f"Schicht A: lease-fact parts not found in the text, dropped from the "
                f"normalized form: {run.lease_parts_dropped}"
            )

    def _log_bookings(self, facts: list[ExtractedFact], stats: dict[str, int]) -> None:
        """Content-free counts of the bank-statement block on ``last_run`` and in the log."""
        run = self.last_run
        run.bookings = sum(1 for f in facts if f.kind == BOOKING_KIND and f.normalized_value)
        run.unreadable_bookings = {
            name.removeprefix("booking_"): n for name, n in stats.items()
            if name.startswith("booking_") and not name.startswith(("booking_note_", "booking_folded_"))}
        run.booking_notes = {name.removeprefix("booking_note_"): n for name, n in stats.items()
                             if name.startswith("booking_note_")}
        run.booking_kind_folded = {name.removeprefix("booking_folded_"): n for name, n in stats.items()
                                   if name.startswith("booking_folded_")}
        if run.bookings or run.unreadable_bookings or run.booking_parts_dropped:
            logger.info(
                f"Schicht A: {run.bookings} bank booking(s) with a normalized form; without one: "
                f"{run.unreadable_bookings}; parts not in the text, dropped: {run.booking_parts_dropped}; "
                f"notes: {run.booking_notes}; drifted labels folded: {run.booking_kind_folded}"
            )

    def _admit(self, facts: list[ExtractedFact], grounding: GroundingText) -> list[ExtractedFact]:
        """The facts the text holds (fact_grounding.admit); the rest is counted
        by reason. A meter reading keeps its number but loses a meter or unit
        the text does not hold, so it is never tied to a phantom meter. A bank
        booking (block switched on) loses the parts of its normalized form its
        OWN line does not hold (bank_facts.ground_booking_parts), and the whole
        form and its amount when that line does not print its amount."""
        run = self.last_run
        kept: list[ExtractedFact] = []
        period: Any = _UNSET             # the statement period, computed for the first booking
        day_first: bool | None = None    # the slash-date order, computed with it
        for f in facts:
            reading = (parse_normalized_reading(f.normalized_value)
                       if f.kind == METER_READING_KIND else None)
            booking = run.bank_bookings and f.kind == BOOKING_KIND
            amount = f.amount_value
            if booking and amount is not None:
                # The text prints a debit's magnitude; the sign may be an S/H
                # mark or a separate column, so the number is grounded unsigned.
                amount = abs(amount)
            reason = admit(
                f, grounding,
                reading_value=reading["value"] if reading else None,
                obligation_date=f.obligation_date,
                amount=amount,
            )
            if reason is not None:
                run.dropped_ungrounded[reason] = run.dropped_ungrounded.get(reason, 0) + 1
                run.dropped_entries.append((reason, str(f.category), str(f.kind)))
                continue
            if reading is not None:
                f.normalized_value = self._ground_reading_parts(f.normalized_value, reading, grounding)
            elif run.lease_facts and f.kind in LEASE_KINDS and f.normalized_value:
                f.normalized_value, dropped = ground_lease_parts(
                    f.kind, f.normalized_value, grounding.holds, grounding.dates)
                parts = run.lease_parts_dropped
                for label in dropped:
                    parts[label] = parts.get(label, 0) + 1
            elif booking and f.normalized_value:
                if period is _UNSET:
                    day_first = slash_day_first(grounding)
                    period = statement_period(grounding, day_first)
                f.normalized_value, dropped = ground_booking_parts(
                    f.normalized_value, grounding, f.value, f.excerpt, period=period, day_first=day_first)
                for label in dropped:
                    run.booking_parts_dropped[label] = run.booking_parts_dropped.get(label, 0) + 1
                if f.normalized_value is None:
                    # Its own line does not print the amount: the fact stays as
                    # printed (admitted like any fact), but carries no amount --
                    # a number nobody read from THIS booking's line is never summed.
                    f.amount_value = None
                elif (grounded := parse_normalized_booking(f.normalized_value)) is not None:
                    # The column of a debit/credit layout may have set the sign.
                    f.amount_value = grounded["amount"]
            kept.append(f)
        return kept

    def _ground_reading_parts(self, normalized: str, reading: dict, grounding: GroundingText) -> str:
        drop: set[str] = set()
        for key, part, label in (("meter_id", "meter", PART_METER_UNGROUNDED),
                                 ("unit", "unit", PART_UNIT_UNGROUNDED)):
            if reading.get(key) and not grounding.holds(reading[key]):
                drop.add(part)
                parts = self.last_run.reading_parts_dropped
                parts[label] = parts.get(label, 0) + 1
        if not drop:
            return normalized
        return ";".join(p for p in normalized.split(";") if p.partition("=")[0] not in drop)

    async def _window_payloads(self, window: str, *, lang: str, model: str) -> list[dict]:
        """The answer(s) for one window. Normally one call. When the primary is
        down and the fail-over model's context is too small for this window
        (FallbackContextTooSmall -- the emergency path refuses rather than cut
        the input), the window is split again at fallback size, with the same
        boundary rules, and every piece is sent: nothing is lost in the
        emergency path. A failing piece is counted (failed_failover_pieces); the
        window fails -- and is counted by the caller -- only when no piece answers."""
        try:
            return [await self._call_once_more_on_no_progress(window, lang=lang, model=model)]
        except FallbackContextTooSmall as e:
            run = self.last_run
            prompt = self._prompt_chars(lang, lease_facts=run.lease_facts, bank_bookings=run.bank_bookings)
            size = min(window_chars_for_context(e.context_tokens, prompt),
                       len(window) // 2)
            if size < _MIN_RESPLIT_CHARS:
                # Nothing smaller to send: the emergency path's own handling.
                return [await self._call_once_more_on_no_progress(
                    window, lang=lang, model=model, context_check=False)]
            self.last_run.fallback_resplit_windows += 1
            logger.warning(
                f"Schicht A: the fail-over model's context ({e.context_tokens} tokens) is too "
                f"small for a window of {len(window)} characters; split into windows of {size}"
            )
        payloads: list[dict] = []
        for piece in split_windows(window, size=size):
            try:
                payloads.extend(await self._window_payloads(piece, lang=lang, model=model))
            except Exception as e:
                self.last_run.failed_failover_pieces += 1
                self._record_failure(e, "a fail-over piece")
        if not payloads:
            raise ValueError("no fail-over piece produced a usable answer")
        return payloads

    async def _call_once_more_on_no_progress(
        self, text_: str, *, lang: str, model: str, context_check: bool = True,
    ) -> dict:
        """:meth:`_call_llm`; when the server reported no progress on it, sent
        ONCE more, fresh (counted) -- the SDK's own silent retries are off for
        this call. A second standstill fails the window."""
        try:
            return await self._call_llm(text_, lang=lang, model=model, context_check=context_check)
        except NoProgressAbort as e:
            self.last_run.no_progress_retries += 1
            logger.warning(f"Schicht A: the model server made no progress on a window ({e.reason}); sent once more")
            return await self._call_llm(text_, lang=lang, model=model, context_check=context_check)

    def _record_failure(self, exc: Exception, where: str) -> None:
        """Note WHY a call failed, content-free, on ``last_run.window_failures``
        and in the log: the exception class, the stage (no chunk yet / mid-
        stream / parse), seconds since the call started and since the last
        chunk, chunks and characters streamed."""
        now = time.monotonic()
        progress = getattr(self, "_progress", None)
        failure: dict[str, Any] = {"error": type(exc).__name__, "stage": STAGE_BEFORE_CALL,
                                   "reason": exc.reason if isinstance(exc, NoProgressAbort) else None,
                                   "sec": 0, "idle_sec": 0, "chunks": 0, "chars": 0}
        if progress is not None:
            failure.update(stage=progress.stage, sec=int(now - progress.started),
                           idle_sec=int(now - progress.last), chunks=progress.chunks,
                           chars=progress.chars)
        self.last_run.window_failures.append(failure)
        logger.warning(
            f"Schicht A: {where} failed ({error_text_without_content(exc)}; stage "
            f"{failure['stage']}, {failure['sec']} s, {failure['idle_sec']} s since the last "
            f"chunk, {failure['chunks']} chunk(s), {failure['chars']} char(s))"
        )

    async def _window_chars(
        self, model: str, *, lang: str, lease_facts: bool, bank_bookings: bool,
    ) -> tuple[int, bool]:
        """(window size in characters, whether it is the fallback size)."""
        try:
            context = await self._context_probe(model)
        except Exception:
            context = None
        if not context:
            return _FALLBACK_WINDOW_CHARS, True
        prompt = self._prompt_chars(lang, lease_facts=lease_facts, bank_bookings=bank_bookings)
        return window_chars_for_context(context, prompt), False

    @staticmethod
    def _prompt_chars(lang: str, *, lease_facts: bool, bank_bookings: bool) -> int:
        """The prompt of one call without the document text."""
        system = _system_prompt(lang, lease_facts=lease_facts, bank_bookings=bank_bookings)
        user = prompt_manager.get(
            "schicht_a_extraction", "user", default="{document_text}", lang=lang,
            document_text="",
        )
        return len(system or "") + len(user or "")

    async def _call_llm(self, text_: str, *, lang: str, model: str, context_check: bool = True) -> dict:
        """One model call over one window; the parsed JSON object. Raises on a
        failed call and on an answer the parser cannot use."""
        run = self.last_run
        system = _system_prompt(lang, lease_facts=run.lease_facts, bank_bookings=run.bank_bookings)
        user = prompt_manager.get(
            "schicht_a_extraction", "user",
            default="{document_text}", lang=lang,
            document_text=text_,
        )

        progress = self._progress = _CallProgress()
        client = self._llm_client or get_default_client()
        classification_kwargs = get_classification_chat_kwargs(model)
        # No num_predict by default (settings value 0) → let the model generate
        # to completion (bounded by the server context). A fixed cap truncated
        # rich docs → unparseable JSON → lost facts. Set >0 only to bound a
        # misbehaving model.
        options: dict[str, Any] = {"temperature": 0.1}
        if settings.schicht_a_extraction_num_predict > 0:
            options["num_predict"] = settings.schicht_a_extraction_num_predict
        # The emergency fail-over (in-cluster Ollama, smaller context) must not
        # cut this window: opted in, it refuses an oversized prompt and the
        # caller splits the window (_window_payloads).
        if context_check and getattr(client, "supports_fallback_context_check", False) is True:
            classification_kwargs = {**classification_kwargs, "fallback_answer_tokens": MIN_ANSWER_TOKENS}
        # The progress watch (services/schicht_a_progress.py) decides when a call
        # is dead, not 600 s of silence: the call carries a seed unique to it
        # (our slot is found by it), and -- where the client lets this call set
        # it -- no read timeout and no SDK retries (a timeout must never re-send
        # the window silently; our own retry is counted).
        source = self._progress_source
        seed = secrets.randbelow(2**31 - 1) + 1
        if source is not None:
            options["seed"] = seed
            if getattr(client, "supports_request_options", False) is True:
                classification_kwargs = {**classification_kwargs, "request_options": _watched_request_options()}
        # Streamed, so a looping answer can be stopped while it loops instead
        # of when the server's context is full (see services/schicht_a_stream).
        # No length cap: a long answer of distinct facts always runs to its end.
        response = await client.chat(
            model=model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            options=options,
            stream=True,
            **classification_kwargs,
        )
        if hasattr(response, "message"):
            # A client that answers whole despite stream=True (no stall stop possible).
            raw = extract_response_content(response) or ""
        else:
            raw, stop = await self._consume(response, progress, source, seed)
            if stop == STOP_NO_ENTRY:
                self.last_run.stalled_windows += 1
                self.last_run.stalled_no_entry += 1
                logger.warning(
                    "Schicht A: the answer streamed far beyond its longest entry without "
                    "completing one and was stopped; the entries before are kept"
                )
            elif stop:
                self.last_run.stalled_windows += 1
                logger.warning(
                    "Schicht A: the answer repeated itself and was stopped; "
                    "the entries before the repetition are kept"
                )
        progress.stage = STAGE_PARSE
        payload = _parse_llm_json(raw)
        if not isinstance(payload, dict):
            raise ValueError("unparseable LLM response")
        return payload


    async def _consume(
        self, response: Any, progress: _CallProgress, source: Any, seed: int,
    ) -> tuple[str, str | None]:
        """Read the stream; with a progress source, ask the server every
        ``source.interval`` whether it still works on this call and abort with
        :class:`NoProgressAbort` when it reports none (schicht_a_progress)."""
        run = self.last_run
        if source is None:
            run.progress_unavailable += 1
            return await _read_stream(response, progress)
        watch = ProgressWatch(seed=seed)
        reader = asyncio.ensure_future(_read_stream(response, progress))
        try:
            while True:
                done, _pending = await asyncio.wait({reader}, timeout=source.interval)
                if reader in done:
                    return reader.result()
                slots, metrics = await source.slots(), await source.metrics()
                verdict = watch.observe(slots, metrics, chunks=progress.chunks,
                                        silent_s=time.monotonic() - progress.last)
                if verdict.abort:
                    raise NoProgressAbort(verdict.reason or "")
        finally:
            if not reader.done():
                reader.cancel()                 # closes the stream: the server frees the slot
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await reader
            if not watch.identified and watch.unavailable_polls:
                run.progress_unavailable += 1
            elif not watch.identified and watch.unknown_polls:
                run.progress_unknown += 1


class NoProgressAbort(Exception):
    """The model server reported no progress on this call (content-free reason)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# The extraction call under the progress watch: SDK defaults (5 s connect,
# 600 s write/pool) except the read timeout -- the watch, not silence, decides
# -- and no SDK retries (they would re-send the same window unseen).
def _watched_request_options() -> dict[str, Any]:
    import httpx

    return {"timeout": httpx.Timeout(connect=5.0, read=None, write=600.0, pool=600.0), "max_retries": 0}



class _HttpProgressSource:
    """llama-server's own ``/slots`` and ``/metrics``; None on any failure."""
    interval = POLL_INTERVAL_S

    def __init__(self, base: str) -> None:
        self.base = base

    async def _get(self, path: str) -> Any:
        import httpx

        try:
            async with httpx.AsyncClient(timeout=_CONTEXT_PROBE_TIMEOUT_S) as http:
                response = await http.get(f"{self.base}{path}")
                response.raise_for_status()
                return response
        except Exception:
            return None

    async def slots(self) -> Any:
        response = await self._get("/slots")
        try:
            return response.json() if response is not None else None
        except ValueError:
            return None

    async def metrics(self) -> Any:
        response = await self._get("/metrics")
        return response.text if response is not None else None


def _default_progress_source() -> _HttpProgressSource | None:
    """The configured llama-server (the chat tier on the OpenAI-compatible
    endpoint), else None: Ollama has no /slots -- today's behaviour, counted."""
    base = getattr(settings, "llm_openai_base_url", "") or ""
    if not isinstance(base, str) or not base or use_openai_for_tier("chat") is not True:
        return None
    base = base.rstrip("/")
    return _HttpProgressSource(base[:-3] if base.endswith("/v1") else base)


# Where a call failed (ExtractionRun.window_failures): before the call began,
# before the first streamed chunk (request, queue, prompt processing), after
# at least one chunk, or on the parse of the complete answer.
STAGE_BEFORE_CALL = "before_call"
STAGE_OPEN = "open"
STAGE_STREAM = "stream"
STAGE_PARSE = "parse"


@dataclass
class _CallProgress:
    """How far one model call got -- counts and clocks only."""
    stage: str = STAGE_OPEN
    started: float = field(default_factory=lambda: time.monotonic())
    last: float = field(default_factory=lambda: time.monotonic())
    chunks: int = 0
    chars: int = 0


def window_meter_stats(
    plan: list[PageWindow], per_window: list[list[ExtractedFact]], payload_window: list[int],
    pages: list[str] | None, failed: set[int],
) -> list[dict[str, Any]]:
    """Per window, content-free, BEFORE the sole-meter rule: the meters and
    readings it yielded, readings without a meter, and -- with pages -- readings
    whose meter stands on the previous page but not on the window's own page
    (a meter table cut by a page break), whether that meter was in the carried
    block, and whether the carried block looked like a table."""
    stats: list[dict[str, Any]] = []
    grounded: dict[int, GroundingText] = {}

    def text_of(index: int) -> GroundingText | None:
        if pages is None or index < 0:
            return None
        if index not in grounded:
            grounded[index] = GroundingText(pages[index])
        return grounded[index]

    for index, window in enumerate(plan):
        facts = [f for owner, batch in zip(payload_window, per_window, strict=True)
                 if owner == index for f in batch]
        meters = {(f.normalized_value or f.value).casefold() for f in facts if f.kind == METER_NUMBER_KIND}
        readings = [f for f in facts if f.kind == METER_READING_KIND]
        own, before = text_of(window.page), text_of(window.previous)
        carried = GroundingText(window.overlap) if window.overlap else None
        no_meter = prev_only = in_overlap = 0
        for reading in readings:
            parsed = parse_normalized_reading(reading.normalized_value) or {}
            meter = parsed.get("meter_id")
            if not meter:
                no_meter += 1
                continue
            if own is not None and before is not None and before.holds(meter) and not own.holds(meter):
                prev_only += 1
            if carried is not None and carried.holds(meter):
                in_overlap += 1
        stats.append({
            "page": window.page, "overlap_chars": len(window.overlap),
            "overlap_table": looks_like_table(window.overlap), "failed": int(index in failed),
            "meters": len(meters), "readings": len(readings), "readings_no_meter": no_meter,
            "readings_meter_prev_page_only": prev_only, "readings_meter_in_overlap": in_overlap,
        })
    return stats


async def _server_slot_context(model: str) -> int | None:
    """The context of one slot of the server this extraction talks to, or None.

    llama-server (the chat tier on the OpenAI-compatible endpoint): ``/props``
    -- the PRIMARY alone; the emergency fail-over never shrinks it, it splits a
    window it cannot hold itself (_window_payloads). Ollama: the model's ``num_ctx``
    from ``/api/show``. Asked once per document, never cached: a server
    restarted with a smaller context must not get windows cut for the old one."""
    import httpx

    if use_openai_for_tier("chat") and settings.llm_openai_base_url:
        base = settings.llm_openai_base_url.rstrip("/")
        base = base[:-3] if base.endswith("/v1") else base
        async with httpx.AsyncClient(timeout=_CONTEXT_PROBE_TIMEOUT_S) as http:
            response = await http.get(f"{base}/props")
            response.raise_for_status()
            return slot_context_from_props(response.json()) or None

    base = settings.ollama_url.rstrip("/")
    async with httpx.AsyncClient(timeout=_CONTEXT_PROBE_TIMEOUT_S) as http:
        response = await http.post(f"{base}/api/show", json={"model": model})
        response.raise_for_status()
        return num_ctx_from_show(response.json()) or None


async def _read_stream(stream: Any, progress: _CallProgress | None = None) -> tuple[str, str | None]:
    """The streamed answer and why it was stopped (``AnswerWatch.stop_reason``:
    a loop, or no completed entry for far too long), None when it ran to its
    end. On a stop the stream is closed (the server frees its slot) and the
    text ends after the last entry kept — the parser's salvage closes it.
    ``progress`` counts chunks and characters and notes when the last chunk came."""
    watch = AnswerWatch()
    try:
        async for chunk in stream:
            message = getattr(chunk, "message", None)
            piece = getattr(message, "content", None) if message is not None else None
            if progress is not None:
                progress.stage = STAGE_STREAM
                progress.chunks += 1
                progress.last = time.monotonic()
                progress.chars += len(piece) if isinstance(piece, str) else 0
            if isinstance(piece, str) and watch.feed(piece):
                break
    finally:
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            await aclose()
    return watch.kept_text(), watch.stop_reason


# The conditional prompt blocks, in their fixed order: (block key, anchor key).
# Each block is inserted in front of the line its anchor key names (the
# "document language" section, so both come after the meter block and before
# the JSON schema); a prompt file without that line gets the block at its end.
_PROMPT_BLOCKS = (
    ("lease_block", "lease_block_before"),
    ("bank_block", "bank_block_before"),
)


def _system_prompt(lang: str, *, lease_facts: bool, bank_bookings: bool) -> str:
    """The system prompt of one extraction call.

    The flags are the run's (``ExtractionRun.lease_facts`` / ``bank_bookings``,
    read from SCHICHT_A_LEASE_FACTS_ENABLED / SCHICHT_A_BANK_TRANSACTIONS_ENABLED
    once per document). Every block that is on is inserted in front of its
    anchor, lease before bank; with neither on the prompt file's ``system`` is
    returned exactly as it is, byte for byte."""
    system = prompt_manager.get(
        "schicht_a_extraction", "system",
        default="Extract obligations and facts as JSON.", lang=lang,
    )
    enabled = {"lease_block": lease_facts, "bank_block": bank_bookings}
    for block_key, anchor_key in _PROMPT_BLOCKS:
        if not enabled[block_key]:
            continue
        block = prompt_manager.get("schicht_a_extraction", block_key, default="", lang=lang)
        if not block:
            continue
        block = block.rstrip("\n") + "\n\n"
        anchor = prompt_manager.get("schicht_a_extraction", anchor_key, default="", lang=lang)
        at = system.find(anchor) if anchor else -1
        if at < 0:
            system = system.rstrip("\n") + "\n\n" + block
        else:
            system = system[:at] + block + system[at:]
    return system


def _document_language(payload: Any) -> str | None:
    """The language the model states for the DOCUMENT (not the prompt language)."""
    return clean_language(payload.get("document_language")) if isinstance(payload, dict) else None


# ---------------------------------------------------------------------------
# Document title synthesis (from facts, for the Wissen/Dokumente display name)
# ---------------------------------------------------------------------------

_MAX_TITLE_LEN = 160

_TITLE_SYSTEM_DEFAULT = (
    "Du erzeugst aus den extrahierten Fakten eines Dokuments einen kurzen, "
    "sprechenden Titel für eine Dokumentenliste. Nimm den Aussteller/Absender, "
    "die Dokumentart und (falls vorhanden) das Datum. Leite die Dokumentart aus "
    "dem Kontext ab (z. B. Rechnung, Mahnung, Bescheid, Vertrag, Kündigung, "
    "Fragebogen, Pfändung), auch wenn sie nicht wörtlich als Fakt vorliegt. "
    "Maximal ~80 Zeichen, keine Anführungszeichen im Titel, kein Dateiname. "
    "Antworte AUSSCHLIESSLICH als JSON: {\"title\": \"<Titel>\"}."
)
_TITLE_USER_DEFAULT = "Fakten des Dokuments:\n{facts}"


def _facts_to_block(facts: list[Any]) -> str:
    """Compact 'kind: value (Frist …) (Betrag …)' lines for the title prompt.
    Accepts ExtractedFact or DocumentFact rows (duck-typed on the shared attrs),
    so the same synthesizer serves ingest and the backfill."""
    lines: list[str] = []
    for f in (facts or [])[:_MAX_TITLE_FACTS]:
        kind = getattr(f, "kind", "") or ""
        value = (getattr(f, "value", "") or "")[:120]
        extra = ""
        od = getattr(f, "obligation_date", None)
        if od:
            extra += f" (Frist {od})"
        av = getattr(f, "amount_value", None)
        if av is not None:
            cur = getattr(f, "amount_currency", "") or ""
            extra += f" (Betrag {av} {cur})" if cur else f" (Betrag {av})"
        lines.append(f"- {kind}: {value}{extra}")
    return "\n".join(lines)


async def generate_document_title(
    facts: list[Any], *, lang: str = "de", llm_client: Any = None
) -> str | None:
    """Synthesize a short human-readable title from a document's Schicht A facts
    (issuer + document type + date, inferring the type from context).

    Works from the FACTS, never the raw OCR text — so the ingest hook and the
    one-off backfill produce identical titles. Returns None on no facts / no model
    / generation failure (caller keeps the metadata title or filename). Never
    raises — title synthesis must not break ingest.
    """
    if not facts:
        return None
    model = (
        settings.schicht_a_extraction_model
        or settings.ollama_chat_model
        or settings.ollama_model
    )
    if not model:
        return None

    system = prompt_manager.get(
        "schicht_a_title", "system", default=_TITLE_SYSTEM_DEFAULT, lang=lang,
    )
    # Substitute {facts} ourselves (not via prompt_manager kwargs): prompt_manager
    # returns the DEFAULT verbatim when the key isn't in the YAML, so a kwarg would
    # never reach the default template. .replace (not .format) is brace-safe — fact
    # values can contain literal braces.
    user_template = prompt_manager.get(
        "schicht_a_title", "user", default=_TITLE_USER_DEFAULT, lang=lang,
    )
    facts_block = _facts_to_block(facts)
    user = (
        user_template.replace("{facts}", facts_block)
        if "{facts}" in user_template
        else f"{user_template}\n{facts_block}"
    )
    try:
        client = llm_client or get_default_client()
        classification_kwargs = get_classification_chat_kwargs(model)
        response = await client.chat(
            model=model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            options={"temperature": 0.2},
            **classification_kwargs,
        )
        raw = extract_response_content(response) or ""
        payload = _parse_llm_json(raw)
        if not isinstance(payload, dict):
            return None
        title = payload.get("title")
        if isinstance(title, str):
            title = " ".join(title.split()).strip().strip('"').strip()[:_MAX_TITLE_LEN]
            return title or None
    except Exception as e:
        logger.warning(f"Schicht A title synthesis failed: {e}")
    return None


# ---------------------------------------------------------------------------
# LLM payload → facts
# ---------------------------------------------------------------------------


def _facts_from_payload(
    payload: dict,
    *,
    document_language: str | None = None,
    stats: dict[str, int] | None = None,
    lease_facts: bool = False,
    bank_bookings: bool = False,
) -> list[ExtractedFact]:
    """Map the LLM JSON to facts. Current prompt schema is
    {obligations:[...], facts:[{category,kind,value,amount?,excerpt}, ...]}; the
    legacy {universal_facts:{issuer,total,identifiers}} shape is still mapped as a
    safety net in case the model emits the older shape (the prompt no longer asks
    for it). Tolerant of missing/oddly-typed fields — a malformed entry is skipped,
    not fatal (recall: keep the good ones).

    ``document_language`` decides how an ambiguous printed meter reading is
    read; when not given, the payload's own ``document_language`` is used.
    ``stats`` (optional) collects counts the caller logs: readings left
    without a normalized form by reason (``reading_<status>``) and notes on
    readings (``read_with_<note>``). Every entry is mapped -- the extractor
    admits the result by grounding, not by a count.

    ``lease_facts`` (the lease block is on) folds lease labels into the nine
    fixed kinds of services/lease_facts.py; ``bank_bookings`` (the
    bank-statement block is on) maps ``buchung`` facts and their drifted labels
    to the convention of services/bank_facts.py. Off (the extractor passes
    the flags of its run), both take the generic path exactly as before.
    Folding order: meter, lease (only for a label the meter fold left alone),
    bank, then the column width."""
    facts: list[ExtractedFact] = []
    language = document_language or _document_language(payload)
    counts = stats if stats is not None else {}

    def _count(name: str, n: int = 1) -> None:
        if n > 0:
            counts[name] = counts.get(name, 0) + n

    for ob in _as_list(payload.get("obligations")):
        if not isinstance(ob, dict):
            continue
        # Bound to the kind column width (String(32)). An unbounded value would
        # raise StringDataRightTruncation on Postgres flush (sqlite silently
        # ignores it), which the hook's outer except would swallow — losing the
        # whole batch. .lower() AFTER truncation.
        kind = (_clean_str(ob.get("kind"), 32) or "").lower()
        if not kind:
            continue
        amount = ob.get("amount") if isinstance(ob.get("amount"), dict) else {}
        legal_gate = bool(ob.get("legal_gate")) or _is_legal_gate(kind, ob.get("excerpt"))
        facts.append(ExtractedFact(
            category=DOC_FACT_CATEGORY_OBLIGATION,
            kind=kind,
            value=str(ob.get("excerpt") or kind)[:500],
            excerpt=str(ob.get("excerpt") or "")[:500] or None,
            obligation_date=_parse_date(ob.get("date")),
            amount_value=_parse_amount(amount.get("value")),
            amount_currency=_clean_currency(amount.get("currency")),
            legal_gate=legal_gate,
            payment_method=_clean_str(ob.get("payment_method"), 16),
            confidence=0.7,
            source=DOC_FACT_SOURCE_LLM,
        ))

    uni = payload.get("universal_facts")
    if isinstance(uni, dict):
        issuer = _clean_str(uni.get("issuer"), 500)
        if issuer:
            facts.append(ExtractedFact(
                category=DOC_FACT_CATEGORY_UNIVERSAL, kind="issuer",
                value=issuer, confidence=0.7, source=DOC_FACT_SOURCE_LLM,
            ))
        total = uni.get("total") if isinstance(uni.get("total"), dict) else None
        if total:
            amt = _parse_amount(total.get("value"))
            if amt is not None:
                facts.append(ExtractedFact(
                    category=DOC_FACT_CATEGORY_UNIVERSAL, kind="total",
                    value=str(total.get("value")),
                    amount_value=amt,
                    amount_currency=_clean_currency(total.get("currency")),
                    confidence=0.7, source=DOC_FACT_SOURCE_LLM,
                ))
        for ident in _as_list(uni.get("identifiers")):
            if not isinstance(ident, dict):
                continue
            ikind = _clean_str(ident.get("kind"), 32)
            ival = _clean_str(ident.get("value"), 500)
            if ikind and ival:
                facts.append(ExtractedFact(
                    category=DOC_FACT_CATEGORY_IDENTIFIER, kind=ikind.lower(),
                    value=ival, normalized_value=re.sub(r"\s+", "", ival),
                    confidence=0.6, source=DOC_FACT_SOURCE_LLM,
                ))

    # Open key-fact list (current prompt schema). Each entry is
    # {category, kind, value, amount?, excerpt} where the LLM's rich `category`
    # (party|date|amount|identifier|reference|status|other) is collapsed into
    # the two stored buckets: identifier/reference -> IDENTIFIER (carries a
    # whitespace-stripped normalized_value for matching), everything else ->
    # UNIVERSAL. `kind` is a free snake_case label; the deliberately open shape
    # lets each document surface its own Eckdaten instead of fixed slots.
    for f in _as_list(payload.get("facts")):
        if not isinstance(f, dict):
            continue
        # .lower() AFTER the 32-char truncation (kind column width — see the
        # obligation loop above for the StringDataRightTruncation rationale).
        # Read longer than the stored 32 characters so a drifted meter label
        # (`zaehlerstand_vorjahr_anfangsstand`, 33) is folded before the clip.
        kind = (_clean_str(f.get("kind"), 64) or "").lower()
        value = _clean_str(f.get("value"), 500)
        if not kind or not value:
            continue
        # A drifted meter label (`zaehlerstand_neu`) back to its fixed kind,
        # before grounding, the sole-meter rule and the merge, so its copies
        # collapse with the fixed-label ones. The suffix's role only where the
        # model gave none (model wins).
        kind, suffix_role, suffix_class = fold_meter_kind(kind)
        lease_implied: dict[str, str] = {}
        if lease_facts and suffix_class is None:
            kind, lease_implied, lease_folded = fold_lease_kind(kind)
            if lease_folded:
                _count(f"lease_folded_{kind}")
        if bank_bookings:
            kind, bank_fold = fold_bank_kind(kind)
            if bank_fold is not None:
                _count(f"booking_folded_{bank_fold}")
        kind = kind[:32]
        model_role = f.get("role")
        if suffix_class is not None:
            _count(f"kind_folded_{suffix_class}")
        # _clean_str (not raw .strip()) so a non-str category from a hostile
        # payload can't raise AttributeError and discard the whole batch.
        is_ident = (_clean_str(f.get("category"), 16) or "").lower() in ("identifier", "reference")
        normalized = re.sub(r"\s+", "", value) if is_ident else None
        # Meter data has no column of its own: the two fixed kinds carry it by
        # convention (services/meter_facts.py), so their bucket and normalized
        # form must not depend on the category the model happened to pick.
        # Every other kind takes the unchanged path above.
        if kind == METER_NUMBER_KIND:
            is_ident = True
            normalized = re.sub(r"\s+", "", value)
        elif kind == METER_READING_KIND:
            is_ident = False
            # None when the printed value yields no certain number — the fact
            # is kept verbatim, only the linkable form is missing (and counted).
            problems: list[str] = []
            notes: list[str] = []
            normalized = compose_reading(
                value,
                meter=f.get("meter"),
                unit=f.get("unit"),
                reading_date=_parse_date(f.get("reading_date")),
                role=model_role if model_role not in (None, "") else suffix_role,
                medium=f.get("medium"),
                hint=f.get("reading"),
                language=language,
                problems=problems,
                notes=notes,
            )
            for reason in problems:
                _count(f"reading_{reason}")
            for note in notes:
                _count(f"read_with_{note}")
        amount = f.get("amount") if isinstance(f.get("amount"), dict) else {}
        signed: Decimal | None = None
        booking = False
        if lease_facts and kind in LEASE_KINDS:
            # Lease data rides on the normalized form (services/lease_facts.py);
            # the bucket does not depend on the category the model picked.
            is_ident = False
            entry = {**lease_implied,
                     **{k: f.get(k) for k in LEASE_ENTRY_KEYS if f.get(k) not in (None, "")}}
            lease_problems: list[str] = []
            normalized = compose_lease_fact(
                kind, value, entry,
                amount_hint=amount.get("value") if kind == LEASE_PREPAYMENT_KIND else None,
                language=language, problems=lease_problems,
            )
            for reason in lease_problems:
                _count(f"lease_unread_{reason}")
            if amount and kind in LEASE_QUANTITY_KINDS and not _CURRENCY_IN_TEXT_RE.search(value):
                _count("amount_dropped_quantity")
                amount = {}
        elif bank_bookings and kind == BOOKING_KIND:
            booking = True
            is_ident = False
            problems = []
            notes = []
            normalized, signed = compose_booking(
                value,
                amount_hint=amount.get("value"),
                currency=_clean_currency(amount.get("currency")),
                # As printed: a year-less "15.03." stays year-less until the
                # grounding step fixes its year from the statement period.
                booking_date=f.get("booking_date"),
                value_date=f.get("value_date"),
                counterparty=f.get("counterparty"),
                purpose=f.get("purpose"),
                language=language,
                problems=problems,
                notes=notes,
            )
            for reason in problems:
                _count(f"booking_{reason}")
            for note in notes:
                _count(f"booking_note_{note}")
        # A consumption or meter fact is a quantity: an amount the model put on
        # it would store kWh as money (#1812). The printed value stays in value.
        # A value that itself names a currency is money whatever the label says.
        if amount and is_quantity_kind(kind) and not _CURRENCY_IN_TEXT_RE.search(value):
            _count("amount_dropped_quantity")
            amount = {}
        facts.append(ExtractedFact(
            category=DOC_FACT_CATEGORY_IDENTIFIER if is_ident else DOC_FACT_CATEGORY_UNIVERSAL,
            kind=kind,
            value=value,
            normalized_value=normalized,
            excerpt=_clean_str(f.get("excerpt"), 500),
            # A booking read under the convention carries the signed amount of
            # its PRINT (bank_facts.read_signed_amount) or none -- never the
            # model's number, which nobody read from the print. Otherwise the model's.
            amount_value=signed if booking else _parse_amount(amount.get("value")),
            amount_currency=_clean_currency(amount.get("currency")),
            confidence=0.7,
            source=DOC_FACT_SOURCE_LLM,
        ))

    return facts


def _parse_llm_json(raw: str) -> dict | None:
    """Thin delegate to the shared ``utils.llm_client.parse_llm_json`` — the
    fence-tolerant strict parse + truncation salvage (which once cost doc 43
    all 14 facts before the salvage existed) moved there so every strict-JSON
    extractor shares ONE hardened implementation. Kept as a local name so call
    sites/tests are unchanged; the shared helper logs when salvage kicks in."""
    from utils.llm_client import parse_llm_json

    return parse_llm_json(raw)


def _salvage_truncated_json(s: str) -> dict | None:
    """Thin delegate — implementation moved to utils.llm_client.salvage_truncated_json."""
    from utils.llm_client import salvage_truncated_json

    return salvage_truncated_json(s)


def _parse_date(value: Any) -> date | None:
    """ISO yyyy-mm-dd or dd.mm.yyyy → date. AS PRINTED; never computed."""
    if not value or not isinstance(value, str):
        return None
    v = value.strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", v)
    if m:
        try:
            return date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            return None
    m = re.match(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})$", v)
    if m:
        try:
            return date(int(m[3]), int(m[2]), int(m[1]))
        except ValueError:
            return None
    return None


# "1,234.56" / "12,345,678.9" as a whole number token: comma groups of three,
# then a decimal point — not part of a longer run of digits or marks.
_ENGLISH_GROUPED_AMOUNT_RE = re.compile(r"(?<![\d.,])(-)?(\d{1,3}(?:,\d{3})+\.\d+)(?![\d,])")


def _parse_amount(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            return Decimal(str(value))
        s = str(value).strip().replace(" ", "")
        # ONE case is read differently from the rule below: a number written
        # the English way, comma groups and a decimal point ("1,234.56"), which
        # the rule turns into 1.23456. Only the NUMBER decides that — a dot in
        # what follows it ("12,50 EUR.", "85,00 p.a.") is not a decimal sign,
        # so every other input takes the rule exactly as before.
        english = _ENGLISH_GROUPED_AMOUNT_RE.search(s)
        if english:
            return Decimal(("-" if english.group(1) else "") + english.group(2).replace(",", ""))
        # German "1.234,56" → "1234.56"; plain "107.10" passes through.
        if "," in s and "." in s:
            s = s.replace(".", "").replace(",", ".")
        elif "," in s:
            s = s.replace(",", ".")
        s = re.sub(r"[^\d.\-]", "", s)
        return Decimal(s) if s else None
    except (InvalidOperation, ValueError):
        return None


def _clean_str(value: Any, maxlen: int) -> str | None:
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    return s[:maxlen] if s else None


# ISO-4217 active alpha-3 currency codes. A static set (no runtime dependency):
# the LLM is asked for a currency but can hallucinate a free-form string, so we
# validate against the standard and drop anything that isn't a real code.
_ISO_4217: frozenset[str] = frozenset({
    "AED", "AFN", "ALL", "AMD", "ANG", "AOA", "ARS", "AUD", "AWG", "AZN",
    "BAM", "BBD", "BDT", "BGN", "BHD", "BIF", "BMD", "BND", "BOB", "BOV",
    "BRL", "BSD", "BTN", "BWP", "BYN", "BZD", "CAD", "CDF", "CHE", "CHF",
    "CHW", "CLF", "CLP", "CNY", "COP", "COU", "CRC", "CUC", "CUP", "CVE",
    "CZK", "DJF", "DKK", "DOP", "DZD", "EGP", "ERN", "ETB", "EUR", "FJD",
    "FKP", "GBP", "GEL", "GHS", "GIP", "GMD", "GNF", "GTQ", "GYD", "HKD",
    "HNL", "HTG", "HUF", "IDR", "ILS", "INR", "IQD", "IRR", "ISK", "JMD",
    "JOD", "JPY", "KES", "KGS", "KHR", "KMF", "KPW", "KRW", "KWD", "KYD",
    "KZT", "LAK", "LBP", "LKR", "LRD", "LSL", "LYD", "MAD", "MDL", "MGA",
    "MKD", "MMK", "MNT", "MOP", "MRU", "MUR", "MVR", "MWK", "MXN", "MXV",
    "MYR", "MZN", "NAD", "NGN", "NIO", "NOK", "NPR", "NZD", "OMR", "PAB",
    "PEN", "PGK", "PHP", "PKR", "PLN", "PYG", "QAR", "RON", "RSD", "RUB",
    "RWF", "SAR", "SBD", "SCR", "SDG", "SEK", "SGD", "SHP", "SLE", "SOS",
    "SRD", "SSP", "STN", "SVC", "SYP", "SZL", "THB", "TJS", "TMT", "TND",
    "TOP", "TRY", "TTD", "TWD", "TZS", "UAH", "UGX", "USD", "USN", "UYI",
    "UYU", "UYW", "UZS", "VED", "VES", "VND", "VUV", "WST", "XAF", "XAG",
    "XAU", "XCD", "XDR", "XOF", "XPF", "XSU", "XUA", "YER", "ZAR", "ZMW",
    "ZWG",
})

# Common symbols / words the LLM may emit instead of an ISO code, mapped to the
# canonical alpha-3. Applied before the ISO-4217 check.
_CURRENCY_ALIASES: dict[str, str] = {
    "€": "EUR", "EURO": "EUR", "EUROS": "EUR",
    "$": "USD", "US$": "USD", "USD$": "USD", "DOLLAR": "USD", "DOLLARS": "USD",
    "£": "GBP", "POUND": "GBP", "POUNDS": "GBP",
    "¥": "JPY", "FR": "CHF", "FR.": "CHF", "SFR": "CHF", "CHF.": "CHF",
}


# A currency named in a printed value ("33,82 €", "EUR 12,50"): such a value is
# money even under a consumption label (#1812).
_CURRENCY_IN_TEXT_RE = re.compile(r"[€$£]|\b(?:eur|euro|usd|chf|gbp)\b", re.IGNORECASE)


def _clean_currency(value: Any) -> str | None:
    """Normalize a currency to a valid ISO-4217 alpha-3 code, else drop it.

    Maps common symbols/words (€, $, "Euro", …) to their code, then validates
    against ISO-4217. A hallucinated / non-currency string returns None so it
    never lands on a fact as bogus data (the field is nullable).
    """
    c = _clean_str(value, 8)
    if not c:
        return None
    up = c.upper()
    up = _CURRENCY_ALIASES.get(up, up)
    return up if up in _ISO_4217 else None


# ---------------------------------------------------------------------------
# post_document_ingest hook — extract + store facts as atoms
# ---------------------------------------------------------------------------

# Per-document advisory-lock namespace for Schicht A re-extraction. 0x5341 = "SA".
# Kept distinct from other subsystems' namespaces (e.g. the KG reconciler's
# _RECONCILER_LOCK_NS = 0x4B47) so their locks never collide.
_SCHICHT_A_REINDEX_LOCK_NS = 0x5341

# Bounded wait for the DEDICATED advisory-lock connection. The hook already holds
# a pooled session connection, and this lock opens a SECOND one; a folder-ingest
# backlog fanning many hooks at once could otherwise pile up on the pool (the
# failure class behind the 2026-07-01 watch-folder outage). A short timeout means
# that under pool pressure we DEGRADE to running unlocked (a rare duplicate the
# next reindex reconciles) rather than blocking the ingest path or exhausting the
# pool — breaking the hold-and-wait needed for a two-resource deadlock.
_LOCK_CONN_ACQUIRE_TIMEOUT_S = 5.0


def _resolve_lock_engine(bind: Any) -> AsyncEngine | None:
    """The AsyncEngine to open the dedicated advisory-lock connection on.

    Mirrors ``kg_reconciler_service._resolve_lock_engine`` (kept local to avoid
    coupling two feature modules over a 3-line helper). An ``AsyncSession``
    commit returns its connection to the pool — which drops a session-level
    advisory lock — so the lock must live on a SEPARATE connection that spans the
    hook's mid-flight commit + the post-commit purge. Prod binds to an
    ``AsyncEngine`` (use directly; its ``.engine`` is the SYNC engine); tests bind
    to an ``AsyncConnection`` (its ``.engine`` IS the AsyncEngine).
    """
    if isinstance(bind, AsyncEngine):
        return bind
    if isinstance(bind, AsyncConnection):
        return bind.engine
    return None


@asynccontextmanager
async def _reindex_lock(bind: Any, document_id: int | None):
    """Serialize Schicht A re-extraction of ONE document (Postgres advisory lock).

    Yields ``True`` when the caller holds the per-document lock, ``False`` when
    another re-extraction of the same document is already in flight (the caller
    must skip — the in-flight run refreshes the fact set, so skipping avoids the
    duplicate-fact race where two overlapping write-new-then-purge-old passes
    each leave their new set behind). No-op (always ``True``) on non-Postgres
    (the sqlite test harness has neither advisory locks nor concurrency).

    Non-blocking ``pg_try_advisory_lock`` (skip, don't wait) mirrors the KG
    reconciler: reindex is idempotent over the document's current content, so the
    winner's fresh set is always a valid refresh.

    The dedicated lock connection is acquired with a bounded timeout; if the pool
    can't hand one over in time (backlog), we DEGRADE to unlocked (yield ``True``)
    instead of blocking the ingest path — see ``_LOCK_CONN_ACQUIRE_TIMEOUT_S``.
    """
    dialect = bind.dialect.name if bind is not None else ""
    lock_engine = _resolve_lock_engine(bind) if dialect == "postgresql" else None
    if lock_engine is None or document_id is None:
        yield True
        return

    try:
        lock_conn = await asyncio.wait_for(
            lock_engine.connect(), timeout=_LOCK_CONN_ACQUIRE_TIMEOUT_S
        )
    except Exception as e:
        # Degrade to unlocked rather than block or fail the ingest: the guard is
        # best-effort, and a rare duplicate is reconciled by the next reindex.
        logger.warning(
            f"Schicht A: advisory-lock connection unavailable for doc "
            f"{document_id} ({e!r}); proceeding UNLOCKED"
        )
        yield True
        return

    try:
        got = bool((await lock_conn.execute(
            text("SELECT pg_try_advisory_lock(:ns, :doc)"),
            {"ns": _SCHICHT_A_REINDEX_LOCK_NS, "doc": int(document_id)},
        )).scalar())
        try:
            yield got
        finally:
            if got:
                # Explicit unlock; a checkin-hook (pg_advisory_unlock_all) is the
                # backstop if this raises or the connection dies.
                try:
                    await lock_conn.execute(
                        text("SELECT pg_advisory_unlock(:ns, :doc)"),
                        {"ns": _SCHICHT_A_REINDEX_LOCK_NS, "doc": int(document_id)},
                    )
                except Exception as e:
                    logger.warning(
                        f"Schicht A: advisory unlock failed for doc {document_id} "
                        f"({error_text_without_content(e)}); checkin backstop will release it"
                    )
    finally:
        await lock_conn.close()


def _warn_no_facts(document_id: int, error: str | None, n_chars: int) -> None:
    # No facts → no generated title and no document date either; the document
    # stays that way until it is re-extracted. This exit was silent, so such a
    # document left no trace at all (xidra doc 669). Counts only, no content.
    logger.warning(
        f"Schicht A: doc {document_id} produced no facts "
        f"(error={error or 'none'}, {n_chars} chars of "
        f"field text) — no title, no document date"
    )


# document_facts column limits (models.database.DocumentFact): a value beyond
# one fails the INSERT, and the failed flush loses EVERY fact of the document.
_AMOUNT_LIMIT = Decimal(10) ** 12           # Numeric(14, 2): 12 digits before the point
_AMOUNT_STEP = Decimal("0.01")
_STRING_LIMITS = {"category": 16, "kind": 32, "amount_currency": 8, "payment_method": 16, "source": 16}
# Every text column of the row: Postgres refuses NUL (\x00) in text.
_STRING_FIELDS = ("category", "kind", "value", "normalized_value", "excerpt",
                  "amount_currency", "payment_method", "source")


def fit_fact_columns(fact: ExtractedFact) -> tuple[ExtractedFact, list[str]]:
    """The fact as its ``document_facts`` row can hold it, and what had to give.

    An amount Numeric(14,2) cannot hold (an IBAN or a reference read as a sum,
    or not a finite number) is dropped -- the fact stays, without an amount
    (``amount_out_of_range``). A string longer than its column is cut to it
    (``column_clipped``; the extractor already clips, this is the backstop).
    A NUL character (OCR debris; Postgres refuses it in text) is removed from
    every string (``nul_stripped``, once per fact).
    Pure; the returned fact is a copy when anything changed."""
    update: dict[str, Any] = {}
    reasons: list[str] = []
    for name in _STRING_FIELDS:
        value = getattr(fact, name)
        if isinstance(value, str) and "\x00" in value:
            update[name] = value.replace("\x00", "")
    if update:
        reasons.append("nul_stripped")
    amount = fact.amount_value
    if amount is not None:
        try:
            fits = amount.is_finite() and abs(amount.quantize(_AMOUNT_STEP, rounding=ROUND_HALF_UP)) < _AMOUNT_LIMIT
        except (InvalidOperation, AttributeError):
            fits = False
        if not fits:
            update["amount_value"] = None
            reasons.append("amount_out_of_range")
    for name, limit in _STRING_LIMITS.items():
        value = update.get(name, getattr(fact, name))
        if isinstance(value, str) and len(value) > limit:
            update[name] = value[:limit]
            reasons.append("column_clipped")
    if not update:
        return fact, reasons
    return fact.model_copy(update=update), reasons


async def _store_fact(
    db: Any,
    atom_svc: Any,
    *,
    document_id: int,
    owner_id: int,
    fact: ExtractedFact,
    tier: int,
    tier_overridden: bool,
) -> None:
    """Write one fact row behind its atom (AtomService — never a direct INSERT).
    The fact is fitted to its columns first, so no single fact can fail the
    flush that carries the whole document's set."""
    from models.database import ATOM_TYPE_DOCUMENT_FACT, DocumentFact

    fact, reasons = fit_fact_columns(fact)
    for reason in reasons:
        HOOK_COUNTERS[reason] += 1
    if reasons:
        logger.info(
            f"Schicht A: doc {document_id}: a fact did not fit its columns "
            f"({', '.join(sorted(set(reasons)))}); stored without that part"
        )
    atom_id = await atom_svc.create_with_source(
        atom_type=ATOM_TYPE_DOCUMENT_FACT,
        owner_user_id=int(owner_id),
        tier=tier,
    )
    row = DocumentFact(
        document_id=document_id,
        category=fact.category,
        kind=fact.kind,
        value=fact.value,
        normalized_value=fact.normalized_value,
        excerpt=fact.excerpt,
        obligation_date=fact.obligation_date,
        amount_value=fact.amount_value,
        amount_currency=fact.amount_currency,
        legal_gate=fact.legal_gate,
        payment_method=fact.payment_method,
        confidence=fact.confidence,
        source=fact.source,
        atom_id=atom_id,
        circle_tier=tier,
        tier_overridden=tier_overridden,
    )
    db.add(row)
    await db.flush()
    await atom_svc.finalize_source_id(atom_id, row.id)


async def _refresh_deterministic_facts(
    db: Any,
    *,
    document_id: int,
    owner_id: int,
    tier: int,
    facts: list[ExtractedFact],
) -> tuple[int, int, int, int]:
    """Re-extraction whose LLM step failed: replace only the prior DETERMINISTIC
    facts by the freshly extracted ones; the prior LLM facts stay as they are.

    The deterministic layer ran on the new text (a re-OCR / VLM fallback exists to
    produce cleaner text), so its identifiers are the better ones even when the
    LLM is down. A prior deterministic row whose content identity
    (``_fact_identity_key``) matches a fresh fact is KEPT unchanged — row id,
    atom, tier and any per-fact tier override survive without a carry-over step.
    Unmatched fresh facts are written at the document tier; unmatched prior rows
    are purged after the commit (write-new-then-purge-old, as on the full path).
    The caller only comes here with at least one fresh deterministic fact; an
    empty fresh set keeps the prior facts (as a successful run with zero facts).

    Returns ``(kept_llm, kept_det, added_det, removed_det)``.
    """
    from sqlalchemy import func, select

    from models.database import DocumentFact
    from services.atom_purge_service import AtomPurgeService
    from services.atom_service import AtomService

    prior = (await db.execute(
        select(
            DocumentFact.atom_id,
            DocumentFact.category,
            DocumentFact.kind,
            DocumentFact.normalized_value,
            DocumentFact.value,
        ).where(
            DocumentFact.document_id == document_id,
            DocumentFact.source == DOC_FACT_SOURCE_DETERMINISTIC,
        ).order_by(DocumentFact.id)
    )).all()
    kept_llm = int((await db.execute(
        select(func.count()).select_from(DocumentFact).where(
            DocumentFact.document_id == document_id,
            DocumentFact.source != DOC_FACT_SOURCE_DETERMINISTIC,
        )
    )).scalar() or 0)

    # First row per identity wins; a duplicate prior row is retired.
    prior_by_key: dict[tuple[str, str, str], str] = {}
    for r in prior:
        prior_by_key.setdefault(
            _fact_identity_key(r.category, r.kind, r.normalized_value, r.value),
            r.atom_id,
        )

    keep_atom_ids: set[str] = set()
    seen: set[tuple[str, str, str]] = set()
    to_add: list[ExtractedFact] = []
    for f in facts:
        if f.source != DOC_FACT_SOURCE_DETERMINISTIC:
            continue
        key = _fact_identity_key(f.category, f.kind, f.normalized_value, f.value)
        if key in seen:
            continue
        seen.add(key)
        match = prior_by_key.get(key)
        if match is not None:
            keep_atom_ids.add(match)
        else:
            to_add.append(f)

    atom_svc = AtomService(db)
    for f in to_add:
        await _store_fact(
            db, atom_svc, document_id=document_id, owner_id=owner_id,
            fact=f, tier=tier, tier_overridden=False,
        )
    await db.commit()

    removed = 0
    for r in prior:
        if r.atom_id and r.atom_id not in keep_atom_ids:
            await AtomPurgeService.purge(
                db, atom_id=r.atom_id, reason="schicht_a_reextract"
            )
            removed += 1
    return kept_llm, len(keep_atom_ids), len(to_add), removed


# Content-free counts of the ingest hook since the process started.
HOOK_COUNTERS: Counter[str] = Counter()


async def _document_owner(db: Any, doc: Any, fallback: int | None) -> int | None:
    """The document's own atom owner (authoritative); else ``fallback`` (the
    ingesting user)."""
    from sqlalchemy import select

    from models.database import Atom

    if doc.atom_id:
        doc_atom = (await db.execute(
            select(Atom).where(Atom.atom_id == doc.atom_id)
        )).scalar_one_or_none()
        if doc_atom is not None:
            return doc_atom.owner_user_id
    return fallback


async def schicht_a_post_document_ingest_hook(
    chunks: list[str],
    document_id: int | None = None,
    user_id: int | None = None,
    field_text: str = "",
    lang: str | None = None,
    field_pages: list[str] | None = None,
    structured_facts: list[ExtractedFact] | None = None,
    embedded_facts: list[ExtractedFact] | None = None,
    **kwargs: Any,
) -> None:
    """Extract Schicht A facts from ``field_text`` and store them as atoms.
    ``field_pages`` (the processor's page texts) gives one window per page.
    ``structured_facts``: the processor read the facts from structured data (an
    e-invoice's XML); they are the complete set and no model is asked for any.
    ``embedded_facts``: the same from an XML inside a PDF. They win over the text's
    facts; what the XML does not state still comes from the text.

    Registered on ``post_document_ingest`` (api/lifecycle.py). Opt-in via
    ``settings.schicht_a_extraction_enabled``. Best-effort: any failure logs a
    warning and returns — ingestion has already committed the chunks, so a fact
    extraction miss never fails the upload. Idempotent on re-ingest: prior facts
    for the document are purged (via the sanctioned AtomPurgeService) before
    re-extraction, so reindexing a document refreshes its facts instead of
    duplicating them. Exception: a re-extraction whose LLM step failed
    (``result.error``) on a document that already has facts refreshes only the
    deterministic facts (``_refresh_deterministic_facts``) — the prior LLM facts,
    generated title and document date are kept rather than replaced by the
    deterministic subset.

    Per-fact tier-override carry-over: before writing the fresh fact set, the
    prior facts that carry an owner-set per-fact tier override
    (``tier_overridden=True``) are snapshotted by content identity
    (``_fact_identity_key``). Each re-extracted fact that matches a snapshotted
    override re-acquires that tier + the sticky flag, so re-OCR/re-ingest no
    longer silently resets a deliberate per-fact override to the document tier.
    A fact whose content drifted enough not to match reverts to the doc tier
    (fail-safe: never more visible than the parent doc by default).
    """
    if not settings.schicht_a_extraction_enabled:
        return
    # §2 D14: never mine facts from a meeting transcript — small talk would
    # spawn phantom obligations/calendar events. Purpose-built action-item
    # extraction ships with the minutes phase, not here.
    from models.database import MEETING_TRANSCRIPT_SOURCE

    if kwargs.get("source") == MEETING_TRANSCRIPT_SOURCE:
        return
    if document_id is None or not (field_text or "").strip():
        return

    from sqlalchemy import select

    from models.database import Document, DocumentFact
    from services.atom_purge_service import AtomPurgeService
    from services.atom_service import AtomService
    from services.database import AsyncSessionLocal
    from services.post_ingest_chain import note_incomplete

    try:
        # Read what the extraction needs and give the connection back BEFORE the
        # model runs: an extraction takes minutes (one call per page), and a
        # session held across it is a connection idle in a transaction the
        # whole time -- pool slots and snapshot held, vacuum blocked.
        async with AsyncSessionLocal() as db:
            doc = (await db.execute(
                select(Document).where(Document.id == document_id)
            )).scalar_one_or_none()
            if doc is None:
                return

            # Without an owner we can't mint atoms — skip before the model runs.
            if await _document_owner(db, doc, user_id) is None:
                logger.warning(
                    f"Schicht A: no owner for doc {document_id}; skipping fact storage"
                )
                return
            await db.commit()
        lang = lang or settings.default_language

        if structured_facts is not None:
            result = SchichtAResult(facts=structured_facts)
        else:
            result = await SchichtAExtractor().extract(field_text, lang=lang, pages=field_pages)
            if embedded_facts:
                from services.e_invoice_facts import overlay

                result.facts = overlay(embedded_facts, result.facts)
        if result.error:
            note_incomplete("facts")

        # A fresh session for the storage; the document may have been deleted
        # while the model read it (its facts would then reference nothing).
        async with AsyncSessionLocal() as db:
            doc = (await db.execute(
                select(Document).where(Document.id == document_id)
            )).scalar_one_or_none()
            if doc is None:
                HOOK_COUNTERS["document_deleted_during_extraction"] += 1
                logger.info(
                    f"Schicht A: doc {document_id} was deleted during the extraction; "
                    f"nothing stored"
                )
                return
            # Tier and owner as they are NOW: a document made private while the
            # model read it must not get facts more visible than itself.
            owner_id = await _document_owner(db, doc, user_id)
            if owner_id is None:
                logger.warning(
                    f"Schicht A: no owner for doc {document_id}; skipping fact storage"
                )
                return
            tier = int(doc.circle_tier or 0)
            if result.error == ERROR_LLM_PARTIAL:
                # Some windows of a long text failed (a timeout, the model
                # server restarting under a deploy); the facts of the others
                # are in the result (stored on a first extraction, see below).
                # Counts only — this line is how an incompletely read document
                # is found again.
                logger.warning(
                    f"Schicht A: doc {document_id} NOT fully read "
                    f"({result.error}): {result.failed_windows} of "
                    f"{result.windows} window(s) failed; {len(result.facts)} "
                    f"fact(s) from the windows that answered"
                )
            elif result.error:
                # extract() logs the failure itself, but without the document: the
                # line could not be tied to the document it cost. Name it here.
                logger.warning(
                    f"Schicht A: extraction for doc {document_id} failed "
                    f"({result.error}); kept {len(result.facts)} deterministic "
                    f"fact(s)"
                )
            # An LLM failure with no deterministic facts still has to reach the
            # lock below: on a REINDEX it retires the prior deterministic facts.
            if not result.facts and not result.error:
                _warn_no_facts(document_id, result.error, len(field_text))
                return

            # Every fact is stored: the model's entries were admitted by grounding
            # in the extractor (no count cap -- a cap cost real facts).
            facts_to_store = result.facts

            # Serialize concurrent re-extraction of THIS document. Two overlapping
            # passes each do write-new-then-purge-old and would leave BOTH new sets
            # behind (duplicate facts). The loser skips — the winner's fresh set is a
            # complete refresh of the document's facts. Postgres-only advisory lock on
            # a DEDICATED connection (a session-level lock would drop at the mid-flight
            # commit below); a no-op on the sqlite test harness.
            async with _reindex_lock(db.bind, document_id) as got_lock:
                if not got_lock:
                    logger.info(
                        f"Schicht A: doc {document_id} re-extract already in flight; "
                        f"skipping (the in-flight pass refreshes the facts)"
                    )
                    return

                # Capture prior fact-atoms BEFORE writing — they're purged only AFTER
                # the new set is safely committed. AtomPurgeService.purge commits per
                # call, so a purge-then-write ordering would, on any write failure,
                # leave the document with ZERO facts. Write-new-then-purge-old means
                # the worst case is recoverable duplicates (cleaned on the next
                # reindex) — and the advisory lock above closes the concurrent window
                # that produced them — never silent loss of a document's facts.
                old_atom_ids = (await db.execute(
                    select(DocumentFact.atom_id).where(
                        DocumentFact.document_id == document_id
                    )
                )).scalars().all()

                # A RE-extraction whose LLM step failed (outage / timeout) holds only
                # the deterministic subset. Replacing the prior set with it would
                # silently downgrade the document's facts for good, and the title
                # and document date derived below with them. Keep the prior LLM
                # facts, title and date; the next successful reindex refreshes them.
                # The deterministic facts DID run on the new (possibly cleaner)
                # text, so they replace the prior deterministic ones — unless the new
                # text yields none at all: like a successful run with zero facts
                # (early exit above), an empty result keeps everything. A FIRST
                # extraction has nothing to keep and stores the subset.
                if result.error and old_atom_ids and not any(
                    f.source == DOC_FACT_SOURCE_DETERMINISTIC for f in facts_to_store
                ):
                    logger.warning(
                        f"Schicht A: doc {document_id} re-extraction incomplete and "
                        f"found no deterministic facts; kept the existing "
                        f"{len(old_atom_ids)} fact(s), title and document date"
                    )
                    return
                if result.error and old_atom_ids:
                    kept_llm, kept_det, added_det, removed_det = (
                        await _refresh_deterministic_facts(
                            db, document_id=document_id, owner_id=int(owner_id),
                            tier=tier, facts=facts_to_store,
                        )
                    )
                    logger.warning(
                        f"Schicht A: doc {document_id} re-extraction incomplete; "
                        f"kept {kept_llm} LLM fact(s), title and document date; "
                        f"deterministic facts: {kept_det} kept, {added_det} added, "
                        f"{removed_det} removed"
                    )
                    return
                if not facts_to_store:
                    _warn_no_facts(document_id, result.error, len(field_text))
                    return

                # Carry-over snapshot: a per-fact tier OVERRIDE (e.g. a public issuer
                # on a private document) is bound to the current fact row, but a
                # re-extraction recreates the fact set from scratch — without this it
                # would silently reset to the doc tier. Snapshot the prior OVERRIDDEN
                # facts keyed by content identity so a re-extracted fact that matches
                # re-acquires its override. Only overrides need carrying; non-overridden
                # facts already follow the doc tier by default.
                prior_overrides = (await db.execute(
                    select(
                        DocumentFact.category,
                        DocumentFact.kind,
                        DocumentFact.normalized_value,
                        DocumentFact.value,
                        DocumentFact.circle_tier,
                    ).where(
                        DocumentFact.document_id == document_id,
                        DocumentFact.tier_overridden.is_(True),
                    )
                )).all()
                override_by_key: dict[tuple[str, str, str], int] = {
                    _fact_identity_key(r.category, r.kind, r.normalized_value, r.value):
                        int(r.circle_tier)
                    for r in prior_overrides
                }

                atom_svc = AtomService(db)
                stored = 0
                carried_over = 0
                for f in facts_to_store:
                    # If this fact matches a prior per-fact override, carry that tier
                    # + the sticky flag forward; otherwise it follows the doc tier.
                    # An override can never raise a fact ABOVE the document's own
                    # visibility intent in a way the owner didn't pick — they DID pick
                    # it (the prior PATCH), and a re-extraction must not silently undo
                    # that choice. (The override tier is whatever the owner set; it is
                    # NOT clamped to the doc tier — same as the live override.)
                    carried = override_by_key.get(
                        _fact_identity_key(
                            f.category, f.kind, f.normalized_value, f.value
                        )
                    )
                    fact_tier = carried if carried is not None else tier
                    is_override = carried is not None

                    await _store_fact(
                        db, atom_svc, document_id=document_id, owner_id=int(owner_id),
                        fact=f, tier=fact_tier, tier_overridden=is_override,
                    )
                    stored += 1
                    if is_override:
                        carried_over += 1

                await db.commit()

                # New facts are committed; now retire the prior set.
                for aid in old_atom_ids:
                    if aid:
                        await AtomPurgeService.purge(
                            db, atom_id=aid, reason="schicht_a_reextract"
                        )

                logger.info(
                    f"Schicht A: stored {stored} fact(s) for doc {document_id} "
                    f"(tier={tier}, carried-over overrides={carried_over})"
                )

            # Synthesize a human-meaningful display title from the facts (best-
            # effort; a miss leaves the metadata title / filename as-is). Outside the
            # re-extract lock — it touches only documents.generated_title, not facts.
            try:
                title = await generate_document_title(facts_to_store, lang=lang)
                if title:
                    doc.generated_title = title
                    await db.commit()
            except Exception as e:
                logger.warning(f"Schicht A: title synthesis failed for doc {document_id}: {error_text_without_content(e)}")

            # #881: rename the archived folder-ingest copy in the share's
            # processed/ dir to the freshly-synthesized human title so the SMB
            # share is browsable. Dark by default + best-effort — this NEVER
            # breaks ingest (the helper swallows its own errors; the wrap is
            # belt-and-braces). Gated on source=='folder_ingest' + a title inside.
            try:
                from services.folder_ingest_rename import rename_processed_to_title

                await rename_processed_to_title(
                    source=doc.source,
                    filename=doc.filename,
                    generated_title=doc.generated_title,
                )
            except Exception as e:
                logger.warning(
                    f"Schicht A: processed rename failed for doc {document_id}: {error_text_without_content(e)}"
                )

            # Derive the document's OWN date (invoice/letter date) for sorting on
            # /wissen/dokumente — the shared derivation (explicit document-date
            # kinds; never an obligation/deadline; event dates and the title only
            # up to the import date + tolerance). Best-effort; a miss leaves
            # document_date NULL (sorted last).
            try:
                from services.document_date import derive_document_date

                fact_tuples = [
                    (
                        getattr(f, "category", None),
                        getattr(f, "kind", None),
                        getattr(f, "normalized_value", None),
                        getattr(f, "value", None),
                    )
                    for f in facts_to_store
                ]
                created = getattr(doc, "created_at", None)
                ddate = derive_document_date(
                    fact_tuples,
                    [doc.generated_title, doc.title],
                    reference_date=created.date() if created else None,
                )
                if ddate is not None and doc.document_date != ddate:
                    doc.document_date = ddate
                    await db.commit()
            except Exception as e:
                logger.warning(f"Schicht A: document_date derivation failed for doc {document_id}: {error_text_without_content(e)}")

            # #1240 stage 4: the issuer's own numbers, now that the issuer fact is
            # committed. Dark (CONTACT_POINTS_FROM_DOCUMENTS_ENABLED); best-effort,
            # own session, never fails the ingest. The early returns above (LLM
            # outage on a re-extraction) skip it; the backfill catches those up.
            # #1850: with the addressee rule on they run as their own hook after
            # the rule and the KG instead, under the owner the rule decided.
            from services.document_contact_points import (
                contact_points_post_extraction,
                contact_points_run_after_kg,
            )

            if not contact_points_run_after_kg():
                await contact_points_post_extraction(document_id, field_text)
    except Exception as e:
        logger.warning(f"Schicht A post_document_ingest hook failed: {error_text_without_content(e)}")
        note_incomplete("facts")
