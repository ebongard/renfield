"""Schicht A over a long text: windows, one call each, merged — and the
document language deciding how a printed number is read.

The model is a mock: these tests are about what the extractor sends, in which
order, and what it makes of the answers. All texts and values are synthetic.
"""
from __future__ import annotations

import asyncio
import json
import sys
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

# Stub modules unavailable in a bare test env (mirrors sibling test files).
_missing_stubs = [
    "asyncpg", "whisper", "piper", "piper.voice", "speechbrain",
    "speechbrain.inference", "speechbrain.inference.speaker",
    "openwakeword", "openwakeword.model",
]
import importlib as _importlib

for _mod in _missing_stubs:
    if _mod in sys.modules:
        continue
    try:
        _importlib.import_module(_mod)
    except Exception:
        sys.modules[_mod] = MagicMock()

from services.schicht_a_extractor import (
    _FALLBACK_WINDOW_CHARS,
    ERROR_LLM_FAILED,
    ERROR_LLM_PARTIAL,
    SchichtAExtractor,
    _facts_from_payload,
    _parse_amount,
)
from services.schicht_a_extractor import _server_slot_context as _real_slot_context

pytestmark = [pytest.mark.unit]


def _text(chars: int) -> str:
    """Numbered 40-character lines with a blank line after every fifth."""
    out, i = [], 0
    while sum(map(len, out)) < chars:
        out.append(f"Zeile {i:05d} ".ljust(39, "x") + "\n" + ("\n" if i % 5 == 4 else ""))
        i += 1
    return "".join(out)[:chars]


class _Model:
    """A chat client answering from a list — one entry per call, in order. An
    entry is a dict (sent as JSON), a str (sent as is) or an exception (raised
    when the call opens). Asked to stream (the extractor always is), it STREAMS
    the reply in pieces of ``piece`` characters, as the real server does -- so
    every test using it runs the stream reader, the answer watch and the
    progress path; ``whole=True`` answers whole despite stream=True (the
    extractor's branch for such a client). Records what it was sent and how many
    calls were in flight at once (a stream is in flight until it ends)."""

    def __init__(self, replies, *, whole=False, piece=64):
        self.replies = list(replies)
        self.whole, self.piece = whole, piece
        self.sent: list[str] = []
        self.streams = 0
        self.in_flight = 0
        self.max_in_flight = 0

    async def chat(self, *, model, messages, stream=False, **kwargs):
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        streaming = False
        try:
            await asyncio.sleep(0)
            self.sent.append(messages[1]["content"])
            reply = self.replies[len(self.sent) - 1]
            if isinstance(reply, Exception):
                raise reply
            content = reply if isinstance(reply, str) else json.dumps(reply)
            if not stream or self.whole:
                return MagicMock(message=MagicMock(content=content))
            streaming = True
            self.streams += 1
            return self._pieces(content)
        finally:
            if not streaming:
                self.in_flight -= 1

    async def _pieces(self, content):
        try:
            for i in range(0, len(content), self.piece):
                await asyncio.sleep(0)
                yield MagicMock(message=MagicMock(content=content[i:i + self.piece]))
        finally:
            self.in_flight -= 1


class _ReadsTheText(_Model):
    """Answers from what it was SENT: the fact of a marker line when the window
    holds it, nothing otherwise."""

    def __init__(self, marker: str, fact: dict):
        super().__init__([])
        self.marker, self.fact = marker, fact

    async def chat(self, *, model, messages, **kwargs):
        content = messages[1]["content"]
        self.replies.append({"facts": [self.fact] if self.marker in content else []})
        return await super().chat(model=model, messages=messages, **kwargs)


def _holding(chars: int, *values: str) -> str:
    """A text of `chars` characters that HOLDS these values (first line):
    model entries are admitted only when the text holds them."""
    line = " | ".join(values) + "\n"
    return line + _text(chars - len(line))


def _fact(kind, value, category="other", **extra):
    return {"category": category, "kind": kind, "value": value, "excerpt": value, **extra}


@pytest.fixture(autouse=True)
def _model_configured(monkeypatch):
    monkeypatch.setattr("services.schicht_a_extractor.settings.schicht_a_extraction_model", "x")
    monkeypatch.setattr("services.schicht_a_extractor.settings.schicht_a_extraction_num_predict", 0)

    async def _silent_server(_model):
        return None                         # the server states no context: the fallback size

    monkeypatch.setattr("services.schicht_a_extractor._server_slot_context", _silent_server)
    # No test asks a real model server for its progress (tests that do inject a source).
    monkeypatch.setattr("services.schicht_a_extractor._default_progress_source", lambda: None)


@pytest.mark.asyncio
class TestWindows:
    @pytest.mark.parametrize("chars", [200, _FALLBACK_WINDOW_CHARS])
    async def test_text_within_one_window_is_exactly_one_call(self, chars):
        text = _holding(chars, "Beispiel GmbH")
        model = _Model([{"obligations": [], "facts": [_fact("aussteller", "Beispiel GmbH")]}])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(text, lang="de")
        assert len(model.sent) == 1
        assert text in model.sent[0]                      # the whole text, uncut
        assert [f.kind for f in result.facts] == ["aussteller"] and result.error is None
        assert extractor.last_run.windows == 1

    async def test_one_character_more_is_a_second_call(self):
        """Negative control for the boundary above."""
        model = _Model([{"facts": []}, {"facts": []}])
        await SchichtAExtractor(llm_client=model).extract(_text(_FALLBACK_WINDOW_CHARS + 1), lang="de")
        assert len(model.sent) == 2

    async def test_long_text_is_read_to_its_end_one_call_after_the_other(self):
        text = _holding(30_000, "Wert-A0", "Wert-A1", "Wert-A2") + "SCHLUSSZEILE Zaehlertabelle\n"
        model = _Model([{"facts": [_fact(f"k{i}", f"Wert-A{i}")]} for i in range(4)])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(text, lang="de")
        assert len(model.sent) == extractor.last_run.windows == 3
        assert model.max_in_flight == 1                   # sequential, no fan-out
        assert "Zeile 00000" in model.sent[0] and "SCHLUSSZEILE" not in model.sent[0]
        assert "SCHLUSSZEILE Zaehlertabelle" in model.sent[-1]   # main never saw this
        assert [f.kind for f in result.facts] == ["k0", "k1", "k2"] and result.error is None

    async def test_fact_seen_in_two_windows_is_stored_once(self):
        same = _fact("aussteller", "Beispiel Energie GmbH")
        model = _Model([{"facts": [same]}, {"facts": [same, _fact("kundennummer", "K-1")]}])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(_holding(20_000, "Beispiel Energie GmbH", "K-1"), lang="de")
        assert [f.kind for f in result.facts] == ["aussteller", "kundennummer"]
        assert extractor.last_run.duplicates == 1

    @pytest.mark.parametrize("broken", [RuntimeError("timeout"), "kein json", "[1, 2]"])
    async def test_failing_window_does_not_cost_the_others(self, broken):
        model = _Model([{"facts": [_fact("a", "1")]}, broken, {"facts": [_fact("c", "3")]}])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(_text(30_000), lang="de")
        assert len(model.sent) == 3                       # the run went on after the failure
        assert [f.kind for f in result.facts] == ["a", "c"]
        assert result.error == ERROR_LLM_PARTIAL          # ... and says it is incomplete
        assert extractor.last_run.failed_windows == 1
        assert (result.windows, result.failed_windows) == (3, 1)   # what the hook logs

    async def test_all_windows_failing_is_a_failed_extraction(self):
        model = _Model([RuntimeError("down"), "kein json"])
        result = await SchichtAExtractor(llm_client=model).extract(
            "IBAN DE89 3704 0044 0532 0130 00\n" + _text(15_000), lang="de")
        assert result.error == ERROR_LLM_FAILED
        assert [f.kind for f in result.facts] == ["iban"]  # the deterministic layer stays

    async def test_single_call_failure_is_still_a_failed_extraction(self):
        result = await SchichtAExtractor(llm_client=_Model(["kein json"])).extract(
            _text(500), lang="de")
        assert result.error == ERROR_LLM_FAILED and result.facts == []

    async def test_a_text_longer_than_eight_windows_is_read_to_its_last_page(self):
        """No bound on the windows (it used to be 8, ~73k characters): the fact
        on the last page arrives."""
        text = _text(_FALLBACK_WINDOW_CHARS * 11) + "LETZTE SEITE Zaehler Z-LAST\n"
        model = _ReadsTheText("LETZTE SEITE", _fact("zaehlernummer", "Z-LAST", "identifier"))
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(text, lang="de")
        assert extractor.last_run.windows > 8 and len(model.sent) == extractor.last_run.windows
        assert model.max_in_flight == 1
        assert "LETZTE SEITE" in model.sent[-1]
        assert [f.value for f in result.facts] == ["Z-LAST"] and result.error is None

    async def test_no_count_cap_every_grounded_fact_of_every_window_is_kept(self):
        """Three windows of 40 distinct grounded facts each: all 120 stay (the
        old cap of 60 cut them)."""
        values = [f"Posten-{w}-{i}" for w in range(3) for i in range(40)]
        model = _Model([{"facts": [_fact(f"k{w}_{i}", f"Posten-{w}-{i}") for i in range(40)]}
                        for w in range(3)])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(_holding(30_000, *values), lang="de")
        assert len(result.facts) == 120
        assert extractor.last_run.dropped_ungrounded == {}

    async def test_deterministic_identifier_beyond_the_first_window_is_not_duplicated(self):
        text = _text(15_000) + "IBAN DE89 3704 0044 0532 0130 00\n"
        model = _Model([{"facts": []}, {"facts": [
            _fact("iban", "DE89 3704 0044 0532 0130 00", "identifier")]}])
        result = await SchichtAExtractor(llm_client=model).extract(text, lang="de")
        assert [(f.kind, f.source) for f in result.facts] == [("iban", "deterministic")]


@pytest.mark.asyncio
class TestDocumentLanguage:
    READING = _fact("zaehlerstand", "12.345 kWh", meter="S-1", role="end")
    HELD = ("Zaehler S-1", "Stand 12.345 kWh")

    async def test_language_of_the_first_window_applies_to_a_later_window(self):
        model = _Model([{"document_language": "de", "facts": []}, {"facts": [self.READING]}])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(_holding(20_000, *self.HELD), lang="en")   # prompt language is NOT it
        assert extractor.last_run.document_language == "de"
        assert result.facts[0].normalized_value == "meter=S-1;reading=12345;unit=kWh;role=end"

    async def test_no_window_states_a_language_strict_rule(self):
        """Negative control: the prompt language (`lang`) decides nothing."""
        model = _Model([{"facts": []}, {"facts": [self.READING]}])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(_holding(20_000, *self.HELD), lang="de")
        assert extractor.last_run.document_language is None
        assert result.facts[0].value == "12.345 kWh" and result.facts[0].normalized_value is None
        assert extractor.last_run.readings_without_normalized_form == 1
        assert extractor.last_run.unreadable_readings == {"reading_ambiguous": 1}   # the reason, as a count
        assert extractor.last_run.reading_notes == {}

    async def test_text_behind_a_read_number_is_a_note_not_an_unreadable_reading(self):
        model = _Model([{"document_language": "de", "facts": [
            _fact("zaehlerstand", "4567 am 31.12.2024", meter="S-1"),
            _fact("zaehlerstand", "4568 laut Ablesung", meter="S-1"),
            _fact("zaehlerstand", "4569 kWh", meter="S-1"),            # control: a unit
        ]}])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(_text(5_000), lang="de")
        assert all(f.normalized_value for f in result.facts if f.kind == "zaehlerstand")
        assert extractor.last_run.reading_notes == {"read_with_trailing_digits": 1,
                                                    "read_with_trailing_text": 1}
        assert extractor.last_run.readings_without_normalized_form == 0
        assert extractor.last_run.unreadable_readings == {}

    async def test_unit_in_meter_is_no_meter_and_is_counted(self):
        model = _Model([{"document_language": "de", "facts": [
            _fact("zaehlerstand", "815,0", meter="m3", role="start"),
            _fact("zaehlerstand", "912,0", meter="m3", role="end"),
            _fact("zaehlerstand", "4569", meter="M3-4471"),              # control: a real id
        ]}])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(_holding(5_000, "Zaehler M3-4471 Stand 4569", "815,0 m3", "912,0 m3"), lang="de")
        assert [f.normalized_value for f in result.facts if f.kind == "zaehlerstand"] == [
            # the unit is no meter; the document's ONLY meter then takes the two readings
            "meter=M3-4471;reading=815.0;unit=m3;role=start", "meter=M3-4471;reading=912.0;unit=m3;role=end",
            "meter=M3-4471;reading=4569;role=unknown"]
        assert extractor.last_run.reading_notes == {"read_with_meter_is_unit": 2}
        assert extractor.last_run.reading_meter_inferred == 2
        assert extractor.last_run.readings_without_normalized_form == 0

    async def test_language_is_decided_once_by_the_first_window_stating_it(self):
        model = _Model([{"document_language": "en", "facts": []},
                        {"document_language": "de", "facts": [self.READING]}])
        result = await SchichtAExtractor(llm_client=model).extract(_holding(20_000, *self.HELD), lang="de")
        assert result.facts[0].normalized_value == "meter=S-1;reading=12.345;unit=kWh;role=end"

    async def test_failed_first_window_leaves_the_decision_to_the_next(self):
        model = _Model([RuntimeError("down"),
                        {"document_language": "de", "facts": [self.READING]}])
        result = await SchichtAExtractor(llm_client=model).extract(_holding(20_000, *self.HELD), lang="de")
        assert result.facts[0].normalized_value.startswith("meter=S-1;reading=12345;")

    async def test_single_call_uses_its_own_stated_language(self):
        model = _Model([{"document_language": "en", "facts": [
            _fact("zaehlerstand", "12,345 kWh", meter="E-9")]}])
        result = await SchichtAExtractor(llm_client=model).extract("Meter E-9 reading 12,345 kWh", lang="de")
        assert result.facts[0].normalized_value == "meter=E-9;reading=12345;unit=kWh;role=unknown"


class TestMappingLanguage:
    def test_payload_language_decides_and_value_stays_as_printed(self):
        facts = _facts_from_payload({"document_language": "de", "facts": [
            _fact("zaehlerstand", "12.345", meter="M1")]})
        assert (facts[0].value, facts[0].normalized_value) == (
            "12.345", "meter=M1;reading=12345;role=unknown")

    def test_explicit_language_wins_over_the_payload(self):
        facts = _facts_from_payload(
            {"document_language": "de", "facts": [_fact("zaehlerstand", "12.345")]},
            document_language="en")
        assert facts[0].normalized_value == "reading=12.345;role=unknown"

    def test_contradiction_is_stored_verbatim_and_counted(self):
        stats: dict[str, int] = {}
        facts = _facts_from_payload({"document_language": "de", "facts": [
            _fact("zaehlerstand", "12.345", reading=12.345),      # rule: 12345, model: 12.345
            _fact("zaehlerstand", "12.346", reading=12346),       # agree
            _fact("zaehlerstand", "siehe Anlage"),
        ]}, stats=stats)
        assert [(f.value, f.normalized_value) for f in facts] == [
            ("12.345", None), ("12.346", "reading=12346;role=unknown"), ("siehe Anlage", None)]
        assert stats == {"reading_contradiction": 1, "reading_malformed_no_digit": 1}

    def test_labelled_value_is_read_split_and_several_numbers_are_counted(self):
        stats: dict[str, int] = {}
        facts = _facts_from_payload({"document_language": "de", "facts": [
            _fact("zaehlerstand", "Stand neu: 12.345,6 kWh", meter="S-1"),   # no `reading` sent
            _fact("zaehlerstand", "12 345,6 kWh"),
            _fact("zaehlerstand", "am 31.12.2024: 15.912,0 kWh"),
        ]}, stats=stats)
        assert [f.normalized_value for f in facts] == [
            "meter=S-1;reading=12345.6;unit=kWh;role=unknown", None, None]
        assert [f.value for f in facts][1:] == ["12 345,6 kWh", "am 31.12.2024: 15.912,0 kWh"]  # verbatim
        assert stats == {"reading_split_number": 1, "reading_several_numbers": 1}

    @pytest.mark.parametrize("language", ["fr", "xx", 7, None])
    def test_unknown_language_is_the_strict_rule(self, language):
        stats: dict[str, int] = {}
        facts = _facts_from_payload({"document_language": language, "facts": [
            _fact("zaehlerstand", "12.345")]}, stats=stats)
        assert facts[0].normalized_value is None and stats == {"reading_ambiguous": 1}

    def test_language_does_not_touch_other_kinds(self):
        """Negative control: only the meter reading is read by the language rule."""
        with_language = _facts_from_payload({"document_language": "de", "facts": [
            _fact("verbrauch", "12.345 kWh"), _fact("kundennummer", "12.345", "identifier")]})
        without = _facts_from_payload({"facts": [
            _fact("verbrauch", "12.345 kWh"), _fact("kundennummer", "12.345", "identifier")]})
        shape = lambda fs: [(f.category, f.kind, f.value, f.normalized_value) for f in fs]  # noqa: E731
        assert shape(with_language) == shape(without)

    def test_every_entry_of_an_answer_is_mapped(self):
        stats: dict[str, int] = {}
        facts = _facts_from_payload({"facts": [_fact(f"k{i}", "v") for i in range(300)]}, stats=stats)
        assert len(facts) == 300 and stats == {}

    def test_nothing_to_count_leaves_stats_empty(self):
        stats: dict[str, int] = {}
        _facts_from_payload({"facts": [_fact("a", "1")], "obligations": "nope"}, stats=stats)
        assert stats == {}


class TestAmountEnglishGrouping:
    """`_parse_amount` reads ONE form differently from origin/main: a number
    with comma groups and a decimal point ("1,234.56"), which came out as
    1.23456. Everything else returns exactly what origin/main returned — the
    expected values of the first table were produced by origin/main's code."""

    @pytest.mark.parametrize("raw,as_on_main", [
        # a dot in what FOLLOWS the number is not a decimal sign (review finding:
        # a rule over the whole string made these 1250, 8500, 15, None, None, None)
        ("12,50 EUR.", Decimal("12.50")),
        ("85,00 €/Mon.", Decimal("85.00")),
        ("1,5 Mio.", Decimal("1.5")),
        ("19,00 inkl. MwSt.", Decimal("19.00")),
        ("1.234,56 zzgl. Gebühr", Decimal("1234.56")),
        ("EUR 85,00 p.a.", Decimal("85.00")),
        ("ca. 1.234,56", Decimal("1234.56")),
        # the cases this file's sibling has always tested
        ("107.10", Decimal("107.10")),
        ("1.234,56", Decimal("1234.56")),
        ("1234,56", Decimal("1234.56")),
        (107.10, Decimal("107.1")),
        ("€ 99,00", Decimal("99.00")),
        (None, None),
        ("", None),
        # one mark, groups of every length, signs, junk
        ("1.234", Decimal("1.234")),
        ("1,234", Decimal("1.234")),
        ("12.345.678,90", Decimal("12345678.90")),
        ("-12,50", Decimal("-12.50")),
        ("0,00", Decimal("0.00")),
        ("3,5 %", Decimal("3.5")),
        ("abc", None),
        ("1.2.3", None),
        ("p.a.", None),
        # NOT the English form (groups are not three digits): the old rule still applies
        ("1,23.45", Decimal("1.2345")),
        ("1,2345.6", Decimal("1.23456")),
    ])
    def test_everything_else_is_read_as_on_main(self, raw, as_on_main):
        assert _parse_amount(raw) == as_on_main

    @pytest.mark.parametrize("raw,on_main,now", [
        ("1,234.56", "1.23456", "1234.56"),
        ("$ 1,234.56", "1.23456", "1234.56"),
        ("-1,234.56", "-1.23456", "-1234.56"),
        ("USD 1,234.56 p.a.", "1.23456", "1234.56"),
        ("12,345,678.90", None, "12345678.90"),
    ])
    def test_the_one_form_that_changed(self, raw, on_main, now):
        assert _parse_amount(raw) == Decimal(now)
        assert on_main is None or Decimal(on_main) != Decimal(now)


class _StreamModel:
    """A chat client that STREAMS: one reply per call, cut into small pieces.
    Records how many pieces each stream handed out and whether it was closed
    before its end (the server would free its slot)."""

    def __init__(self, replies, piece=9):
        self.replies = list(replies)
        self.piece = piece
        self.calls = 0
        self.handed: list[int] = []
        self.total: list[int] = []
        self.closed_early: list[bool] = []

    async def chat(self, *, model, messages, stream=False, **kwargs):
        assert stream is True
        reply = self.replies[self.calls]
        self.calls += 1
        text = reply if isinstance(reply, str) else json.dumps(reply)
        pieces = [text[i:i + self.piece] for i in range(0, len(text), self.piece)]
        index = len(self.handed)
        self.handed.append(0)
        self.total.append(len(pieces))
        self.closed_early.append(False)

        async def gen():
            try:
                for p in pieces:
                    self.handed[index] += 1
                    yield MagicMock(message=MagicMock(content=p))
            except GeneratorExit:
                self.closed_early[index] = self.handed[index] < len(pieces)
                raise

        return gen()


@pytest.mark.asyncio
class TestStallStop:
    LOOP = [_fact(f"position_{i}", f"P-{i}") for i in range(12)]

    async def test_a_looping_answer_is_stopped_and_keeps_every_distinct_fact(self):
        model = _StreamModel([{"facts": self.LOOP * 60, "document_language": "de"}])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(_text(3_000), lang="de")
        assert [f.kind for f in result.facts] == [f["kind"] for f in self.LOOP]
        assert model.closed_early == [True]
        assert model.handed[0] < model.total[0] // 5           # stopped while looping
        assert extractor.last_run.stalled_windows == 1
        assert extractor.last_run.failed_windows == 0 and result.error is None

    async def test_a_long_answer_of_distinct_facts_is_read_to_its_end(self):
        """Negative control: 400 distinct facts, never cut."""
        facts = [_fact(f"k{i}", f"V-{i}") for i in range(400)]
        model = _StreamModel([{"facts": facts}])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(_text(3_000), lang="de")
        assert model.handed == model.total and model.closed_early == [False]
        assert extractor.last_run.stalled_windows == 0 and result.error is None

    async def test_revisiting_one_earlier_fact_once_is_not_cut(self):
        facts = [_fact(f"k{i}", f"V-{i}") for i in range(30)]
        model = _StreamModel([{"facts": [*facts, facts[2], _fact("schluss", "S")]}])
        extractor = SchichtAExtractor(llm_client=model)
        await extractor.extract(_text(3_000), lang="de")
        assert model.closed_early == [False] and extractor.last_run.stalled_windows == 0

    async def test_a_stall_in_one_window_does_not_fail_the_document(self):
        model = _StreamModel([
            {"facts": self.LOOP * 40},
            {"facts": [_fact("kundennummer", "K-9")], "document_language": "de"},
        ])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(_holding(20_000, "Kunde K-9", *[f"P-{i}" for i in range(12)]), lang="de")
        assert model.calls == 2
        assert [f.kind for f in result.facts][-1] == "kundennummer"
        assert len(result.facts) == len(self.LOOP) + 1
        assert (extractor.last_run.stalled_windows, extractor.last_run.failed_windows) == (1, 0)
        assert result.error is None


# ---------------------------------------------------------------------------
# Grounding instead of counting
# ---------------------------------------------------------------------------


class TestGrounding:
    async def test_more_than_sixty_grounded_facts_in_one_document_are_all_kept(self):
        values = [f"Artikel-{i:03d}" for i in range(150)]
        model = _Model([{"facts": [_fact(f"position_{i}", v) for i, v in enumerate(values)]}])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(_holding(9_000, *values), lang="de")
        assert len(result.facts) == 150 and extractor.last_run.dropped_ungrounded == {}

    async def test_hostile_garbage_is_all_dropped_and_counted_by_reason(self):
        garbage = [_fact(f"k{i}", f"Phantom-{i}-xq") for i in range(3000)]
        model = _Model([{"facts": [_fact("aussteller", "Beispiel GmbH"), *garbage]}])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(_holding(3_000, "Beispiel GmbH"), lang="de")
        assert [f.value for f in result.facts] == ["Beispiel GmbH"]
        assert extractor.last_run.dropped_ungrounded == {"ungrounded_value_and_excerpt": 3000}   # _fact has an excerpt
        assert len(extractor.last_run.dropped_entries) == 3000

    async def test_a_fact_grounded_in_its_excerpt_only_is_kept(self):
        fact = {**_fact("lastschrift", "monatliche Abbuchung"),
                "excerpt": "wird jeweils zum 15. eines Monats abgebucht"}
        model = _Model([{"facts": [fact]}])
        extractor = SchichtAExtractor(llm_client=model)
        text = _holding(3_000, "Der Abschlag wird jeweils zum 15. eines Monats abgebucht")
        result = await extractor.extract(text, lang="de")
        assert [f.kind for f in result.facts] == ["lastschrift"]

    async def test_a_long_meter_id_in_the_text_is_kept_an_absent_one_is_dropped(self):
        long_id = "DE0001234567890000000000000000000000000000000000000000000000000000012345678"   # > 64 chars
        model = _Model([{"document_language": "de", "facts": [
            _fact("zaehlerstand", "4711", meter=long_id),
            _fact("zaehlerstand", "4712", meter="PHANTOM-99"),
            _fact("zaehlernummer", "Z-2", "identifier"),           # a second meter: nothing is inferred
        ]}])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(_holding(3_000, f"Zaehler {long_id}", "Stand 4711", "4712", "Z-2"),
                                         lang="de")
        assert [f.normalized_value for f in result.facts if f.kind == "zaehlerstand"] == [
            f"meter={long_id};reading=4711;role=unknown",
            "reading=4712;role=unknown",                    # the reading stays, the phantom meter does not
        ]
        assert extractor.last_run.reading_parts_dropped == {"meter_ungrounded": 1}

    async def test_a_unit_absent_from_the_text_is_dropped_from_the_reading(self):
        model = _Model([{"document_language": "de", "facts": [
            _fact("zaehlerstand", "4711 kWh", meter="S-1"),
            _fact("zaehlerstand", "4712 m3", meter="S-1"),           # control: the text states m3
        ]}])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(_holding(3_000, "Zaehler S-1 Stand 4711", "4712 m3"), lang="de")
        assert [f.normalized_value for f in result.facts] == [
            "meter=S-1;reading=4711;role=unknown", "meter=S-1;reading=4712;unit=m3;role=unknown"]
        assert extractor.last_run.reading_parts_dropped == {"unit_ungrounded": 1}


# ---------------------------------------------------------------------------
# The window size follows the model server's context
# ---------------------------------------------------------------------------


class TestWindowSize:
    @staticmethod
    def _probe(context):
        async def probe(_model):
            if isinstance(context, Exception):
                raise context
            return context
        return probe

    async def test_window_size_follows_the_stated_context(self):
        from services.schicht_a_windowing import window_chars_for_context

        text = _text(60_000)
        model = _Model([{"facts": []}] * 20)
        extractor = SchichtAExtractor(llm_client=model, context_probe=self._probe(40_000))
        await extractor.extract(text, lang="de")
        run = extractor.last_run
        expected = window_chars_for_context(40_000, SchichtAExtractor._prompt_chars("de", lease_facts=False, bank_bookings=False))
        assert run.window_chars == expected != _FALLBACK_WINDOW_CHARS and run.window_size_fallback == 0
        assert all(len(sent) <= expected + SchichtAExtractor._prompt_chars("de", lease_facts=False, bank_bookings=False) for sent in model.sent)

    async def test_a_larger_context_means_fewer_windows(self):
        small, large = _Model([{"facts": []}] * 40), _Model([{"facts": []}] * 40)
        await SchichtAExtractor(llm_client=small, context_probe=self._probe(16_384)).extract(_text(80_000), lang="de")
        await SchichtAExtractor(llm_client=large, context_probe=self._probe(65_536)).extract(_text(80_000), lang="de")
        assert len(large.sent) < len(small.sent)

    @pytest.mark.parametrize("silent", [None, 0, TimeoutError("probe")])
    async def test_no_stated_context_falls_back_and_is_counted(self, silent):
        model = _Model([{"facts": []}] * 5)
        extractor = SchichtAExtractor(llm_client=model, context_probe=self._probe(silent))
        result = await extractor.extract(_text(20_000), lang="de")
        assert extractor.last_run.window_chars == _FALLBACK_WINDOW_CHARS
        assert extractor.last_run.window_size_fallback == 1 and result.error is None

    async def test_a_cut_never_splits_a_line(self):
        text = _text(50_000)
        model = _Model([{"facts": []}] * 20)
        await SchichtAExtractor(llm_client=model, context_probe=self._probe(None)).extract(text, lang="de")
        lines = set(text.split("\n"))
        for sent in model.sent:
            body = [line for line in sent.split("\n") if line.startswith("Zeile")]
            assert body and all(line in lines for line in body)   # every line whole, none cut


# ---------------------------------------------------------------------------
# Emergency fail-over: never shrinks the primary path, splits what it cannot hold
# ---------------------------------------------------------------------------


class _FailoverModel:
    """Stands in for the fail-over client while the primary is down: it opted
    in (supports_fallback_context_check) and refuses a prompt longer than
    `limit` characters with FallbackContextTooSmall, as the real wrapper does on
    the first chunk of a stream. Answers the fact of a marker line."""

    supports_fallback_context_check = True

    def __init__(self, limit: int, context_tokens: int, marker: str, fact: dict):
        self.limit, self.context_tokens = limit, context_tokens
        self.marker, self.fact = marker, fact
        self.sent: list[str] = []
        self.refused = 0
        self.answer_tokens: list = []

    async def chat(self, *, model, messages, stream=False, fallback_answer_tokens=None, **kwargs):
        from utils.llm_client import FallbackContextTooSmall

        content = messages[1]["content"]
        self.answer_tokens.append(fallback_answer_tokens)

        async def gen():
            if fallback_answer_tokens is not None and len(content) > self.limit:
                self.refused += 1
                raise FallbackContextTooSmall(self.context_tokens, len(content) // 3)
            self.sent.append(content)
            reply = {"facts": [self.fact] if self.marker in content else []}
            yield MagicMock(message=MagicMock(content=json.dumps(reply)))

        return gen()


class TestEmergencyFailover:
    @staticmethod
    def _probe(context):
        async def probe(_model):
            return context
        return probe

    async def test_an_oversized_window_on_failover_is_split_and_the_last_piece_arrives(self):
        text = _text(40_000) + "LETZTE ZEILE Zaehler Z-END\n"
        model = _FailoverModel(limit=25_000, context_tokens=16_384,
                               marker="LETZTE ZEILE", fact=_fact("zaehlernummer", "Z-END", "identifier"))
        extractor = SchichtAExtractor(llm_client=model, context_probe=self._probe(65_536))
        result = await extractor.extract(text, lang="de")
        run = extractor.last_run
        assert run.windows == 1 and run.window_size_fallback == 0      # the primary's size: one window
        assert model.refused == run.fallback_resplit_windows >= 1
        assert len(model.sent) > 1 and all(len(piece) <= 25_000 for piece in model.sent)
        assert "LETZTE ZEILE" in model.sent[-1]
        assert [f.value for f in result.facts] == ["Z-END"] and result.error is None
        assert all(any(line in piece for piece in model.sent)                      # nothing cut away
                   for line in text.split("\n") if line)

    async def test_a_fitting_window_on_failover_is_sent_unchanged(self):
        text = _holding(9_000, "Beispiel GmbH")
        model = _FailoverModel(limit=50_000, context_tokens=32_768,
                               marker="Beispiel GmbH", fact=_fact("aussteller", "Beispiel GmbH"))
        extractor = SchichtAExtractor(llm_client=model, context_probe=self._probe(65_536))
        result = await extractor.extract(text, lang="de")
        assert model.refused == 0 and extractor.last_run.fallback_resplit_windows == 0
        assert len(model.sent) == 1 and text in model.sent[0]
        assert [f.kind for f in result.facts] == ["aussteller"]

    async def test_the_opt_in_is_sent_only_to_a_client_that_supports_it(self):
        """Negative control: a plain client never receives fallback_answer_tokens."""
        seen: list[dict] = []

        class _Plain(_Model):
            async def chat(self, *, model, messages, **kwargs):
                seen.append(kwargs)
                return await super().chat(model=model, messages=messages, **kwargs)

        await SchichtAExtractor(llm_client=_Plain([{"facts": []}])).extract(_text(500), lang="de")
        assert seen and all("fallback_answer_tokens" not in kwargs for kwargs in seen)
        failover = _FailoverModel(limit=10**9, context_tokens=32_768, marker="-", fact={})
        await SchichtAExtractor(llm_client=failover).extract(_text(500), lang="de")
        assert failover.answer_tokens == [8_192]

    async def test_the_primary_context_is_used_even_with_the_failover_enabled(self, monkeypatch):
        import httpx

        from services import schicht_a_extractor as mod  # its _server_slot_context is faked here

        n_ctx = {"value": 262_144}

        class _Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"default_generation_settings": {"n_ctx": n_ctx["value"]}, "total_slots": 4}

        class _Http:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def get(self, url):
                assert url.endswith("/props")
                return _Response()

        monkeypatch.setattr(httpx, "AsyncClient", _Http)
        monkeypatch.setattr(mod, "use_openai_for_tier", lambda _tier: True)
        monkeypatch.setattr(mod.settings, "llm_openai_base_url", "http://primary.invalid:8081/v1", raising=False)
        monkeypatch.setattr(mod.settings, "llm_openai_fallback_enabled", True, raising=False)
        monkeypatch.setattr(mod.settings, "ollama_num_ctx", 32_768, raising=False)
        assert await _real_slot_context("x") == 262_144
        # The server restarts with a smaller context between two documents: the
        # second document is cut for the new size, not a remembered one (#1742).
        n_ctx["value"] = 65_536
        assert await _real_slot_context("x") == 65_536


# ---------------------------------------------------------------------------
# A reading without a meter and the document's only meter
# ---------------------------------------------------------------------------


class TestSoleMeter:
    TEXT = _holding(3_000, "Zaehlernummer W-88120045", "Anfangsstand 1204 m3 geschaetzt", "Endstand 1391 m3",
                    "Zaehler G-17", "Strom 5000 kWh")

    async def test_readings_without_meter_take_the_only_meter(self):
        model = _Model([{"document_language": "de", "facts": [
            _fact("zaehlernummer", "W-88120045", "identifier"),
            _fact("zaehlerstand", "1204", meter="m3", role="start"),      # the unit in `meter`
            _fact("zaehlerstand", "1391", unit="m3", role="end"),
        ]}])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(self.TEXT, lang="de")
        assert [f.normalized_value for f in result.facts if f.kind == "zaehlerstand"] == [
            "meter=W-88120045;reading=1204;unit=m3;role=start", "meter=W-88120045;reading=1391;unit=m3;role=end"]
        assert extractor.last_run.reading_meter_inferred == 2

    async def test_two_meters_leave_the_reading_without_a_meter(self):
        model = _Model([{"document_language": "de", "facts": [
            _fact("zaehlernummer", "W-88120045", "identifier"), _fact("zaehlernummer", "G-17", "identifier"),
            _fact("zaehlerstand", "1204", unit="m3", role="start"),
        ]}])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(self.TEXT, lang="de")
        assert [f.normalized_value for f in result.facts if f.kind == "zaehlerstand"] == [
            "reading=1204;unit=m3;role=start"]
        assert extractor.last_run.reading_meter_inferred == 0

    async def test_a_meter_named_only_by_a_reading_counts_as_a_second_meter(self):
        model = _Model([{"document_language": "de", "facts": [
            _fact("zaehlernummer", "W-88120045", "identifier"),
            _fact("zaehlerstand", "5000", meter="G-17", unit="kWh"),
            _fact("zaehlerstand", "1204", unit="m3", role="start"),
        ]}])
        extractor = SchichtAExtractor(llm_client=model)
        await extractor.extract(self.TEXT, lang="de")
        assert extractor.last_run.reading_meter_inferred == 0

    async def test_a_medium_contradiction_leaves_the_reading_without_a_meter(self):
        model = _Model([{"document_language": "de", "facts": [
            _fact("zaehlerstand", "1391", meter="W-88120045", unit="m3", medium="wasser", role="end"),
            _fact("zaehlerstand", "5000", unit="kWh", medium="strom"),     # medium says otherwise
            _fact("zaehlerstand", "5000", unit="kWh"),                     # unit says otherwise (kWh: no water)
            _fact("zaehlerstand", "1204", unit="m3", role="start"),        # control: fits, assigned
        ]}])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(self.TEXT, lang="de")
        assert [f.normalized_value for f in result.facts if f.kind == "zaehlerstand"] == [
            "meter=W-88120045;reading=1391;unit=m3;role=end;medium=wasser",
            "reading=5000;unit=kWh;role=unknown;medium=strom",
            "reading=5000;unit=kWh;role=unknown",
            "meter=W-88120045;reading=1204;unit=m3;role=start"]
        assert extractor.last_run.reading_meter_inferred == 1

    async def test_no_meter_at_all_assigns_nothing(self):
        model = _Model([{"document_language": "de", "facts": [_fact("zaehlerstand", "1204", unit="m3")]}])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(self.TEXT, lang="de")
        assert result.facts[0].normalized_value == "reading=1204;unit=m3;role=unknown"
        assert extractor.last_run.reading_meter_inferred == 0


# ---------------------------------------------------------------------------
# Drifted meter labels folded to the fixed kinds
# ---------------------------------------------------------------------------


class TestKindFolding:
    TEXT = _holding(3_000, "Zaehler alt Z-1 Zaehler neu Z-2", "Stand 1204", "Stand 1391", "Differenz 187",
                    "Verbrauch 187 kWh", "Nummer XY-9")

    async def _run(self, facts):
        model = _Model([{"document_language": "de", "facts": facts}])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(self.TEXT, lang="de")
        return result, extractor.last_run

    async def test_variants_fold_to_the_fixed_kinds_and_role_only_from_unambiguous_suffixes(self):
        result, run = await self._run([
            _fact("zaehlernummer_alt", "Z-1", "identifier"),
            _fact("zaehlernummer_neu", "Z-2", "identifier"),
            _fact("zaehlerstand_anfang", "1204", meter="Z-1"),
            _fact("zaehlerstand_endstand", "1391", meter="Z-2"),
        ])
        assert [(f.kind, f.normalized_value) for f in result.facts] == [
            ("zaehlernummer", "Z-1"), ("zaehlernummer", "Z-2"),
            ("zaehlerstand", "meter=Z-1;reading=1204;role=start"),
            ("zaehlerstand", "meter=Z-2;reading=1391;role=end")]
        assert run.kind_folded == {"no_role": 2, "start": 1, "end": 1}

    async def test_alt_keeps_the_role_unknown(self):
        """On a meter exchange `zaehlerstand_alt` is usually the OLD meter's final
        reading (an end) -- the suffix decides no role."""
        result, run = await self._run([_fact("zaehlerstand_alt", "1204", meter="Z-1")])
        assert result.facts[0].kind == "zaehlerstand"
        assert result.facts[0].normalized_value == "meter=Z-1;reading=1204;role=unknown"
        assert run.kind_folded == {"no_role": 1}

    async def test_the_model_role_wins_over_the_suffix(self):
        result, _run = await self._run([_fact("zaehlerstand_start", "1391", meter="Z-2", role="end")])
        assert result.facts[0].normalized_value == "meter=Z-2;reading=1391;role=end"

    async def test_a_folded_copy_collapses_with_the_fixed_label_across_windows(self):
        text = _holding(20_000, "Zaehler Z-1", "Stand 1204")
        model = _Model([{"facts": [_fact("zaehlerstand", "1204", meter="Z-1", role="start")]},
                        {"facts": [_fact("zaehlerstand_anfangsstand", "1204", meter="Z-1")]}])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(text, lang="de")
        assert [f.kind for f in result.facts] == ["zaehlerstand"] and extractor.last_run.duplicates == 1

    @pytest.mark.parametrize("kind", ["zaehlerstandsdifferenz", "zaehlernummer_xyz", "verbrauch",
                                      "zaehlerstand_", "alt_zaehlerstand", "zaehlerstand_alt_neu",
                                      "zaehlerstand_alt_xyz", "zaehlerstand_ende_differenz",
                                      "zaehlerstand_start_ende", "zaehlerstand_alt_ende_neu",
                                      "zaehlerstand_alt__ende"])
    async def test_other_kinds_are_untouched(self, kind):
        value = {"zaehlerstandsdifferenz": "187", "verbrauch": "187 kWh"}.get(kind, "XY-9")
        result, run = await self._run([_fact(kind, value)])
        assert [f.kind for f in result.facts] == [kind] and run.kind_folded == {}


    async def test_compound_variants_fold_with_the_role_of_their_boundary_part(self):
        """Fixture eval, zaehlerwechsel rep 2: all four readings came as compound
        labels and were lost; the boundary part gives the role, the era part
        (alt/neu) is only counted."""
        result, run = await self._run([
            _fact("zaehlerstand_alt_start", "1204", meter="Z-1"),
            _fact("zaehlerstand_alt_ende", "1391", meter="Z-1"),
            _fact("zaehlerstand_neu_anfangsstand", "1204", meter="Z-2"),
            _fact("zaehlerstand_ende_neu", "1391", meter="Z-2"),
        ])
        assert [(f.kind, f.normalized_value) for f in result.facts] == [
            ("zaehlerstand", "meter=Z-1;reading=1204;role=start"),
            ("zaehlerstand", "meter=Z-1;reading=1391;role=end"),
            ("zaehlerstand", "meter=Z-2;reading=1204;role=start"),
            ("zaehlerstand", "meter=Z-2;reading=1391;role=end")]
        assert run.kind_folded == {"compound": 4}

    async def test_the_model_role_wins_over_a_compound_part(self):
        result, _run = await self._run([_fact("zaehlerstand_neu_start", "1391", meter="Z-2", role="end")])
        assert result.facts[0].normalized_value == "meter=Z-2;reading=1391;role=end"

    async def test_a_compound_longer_than_the_stored_kind_is_folded_before_the_clip(self):
        result, run = await self._run([_fact("zaehlerstand_vorjahr_anfangsstand", "1204", meter="Z-1")])
        assert result.facts[0].kind == "zaehlerstand" and run.kind_folded == {"compound": 1}
        assert result.facts[0].normalized_value == "meter=Z-1;reading=1204;role=start"

    async def test_an_unfolded_kind_is_still_clipped_to_32(self):
        kind = "sonstige_angabe_mit_sehr_langem_namen_xyz"
        result, _run = await self._run([_fact(kind, "XY-9")])
        assert [f.kind for f in result.facts] == [kind[:32]]


class TestPageWindowsInTheExtractor:
    """One model call per page (measured: a call yields a bounded number of
    facts whatever its input, so context-sized windows lost facts)."""

    async def test_one_call_per_page_each_opening_with_the_paragraph_before(self):
        pages = ["Kopf\n\nTabelle\n| Z-1 | 100 |", "| Z-2 | 200 |\n\nSumme", "Seite drei"]
        model = _Model([{"facts": []}] * 3)
        extractor = SchichtAExtractor(llm_client=model)
        await extractor.extract("\n\n".join(pages), lang="de", pages=pages)
        assert len(model.sent) == extractor.last_run.windows == 3
        assert extractor.last_run.pages == 3 and extractor.last_run.page_info_missing == 0
        assert "Tabelle\n| Z-1 | 100 |\n\n| Z-2 | 200 |" in model.sent[1]   # the table whole once
        assert "Kopf" not in model.sent[1]

    async def test_short_text_with_pages_is_still_one_call_per_page(self):
        """Negative control for the fallback: the same short text without pages
        is ONE call; with two pages it is two."""
        text = "Seite eins Beispiel GmbH\n\nSeite zwei K-1"
        model = _Model([{"facts": []}] * 3)
        await SchichtAExtractor(llm_client=model).extract(text, lang="de")
        await SchichtAExtractor(llm_client=model).extract(
            text, lang="de", pages=["Seite eins Beispiel GmbH", "Seite zwei K-1"])
        assert len(model.sent) == 3

    @pytest.mark.parametrize("pages", [None, [], ["", "  \n"]])
    async def test_no_page_info_falls_back_to_the_cut_and_is_counted(self, pages):
        model = _Model([{"facts": []}] * 3)
        extractor = SchichtAExtractor(llm_client=model)
        await extractor.extract(_text(_FALLBACK_WINDOW_CHARS + 1), lang="de", pages=pages)
        assert extractor.last_run.page_info_missing == 1 and extractor.last_run.pages == 0
        assert len(model.sent) == 2                       # the context-size cut

    async def test_empty_pages_are_skipped(self):
        model = _Model([{"facts": []}] * 2)
        extractor = SchichtAExtractor(llm_client=model)
        await extractor.extract("A\n\nB", lang="de", pages=["A", " ", "B"])
        assert len(model.sent) == 2 and extractor.last_run.pages == 2

    async def test_a_page_longer_than_the_window_is_cut_further(self):
        giant = _text(2 * _FALLBACK_WINDOW_CHARS)
        model = _Model([{"facts": []}] * 6)
        extractor = SchichtAExtractor(llm_client=model)
        await extractor.extract(giant + "\n\nkurz", lang="de", pages=[giant, "kurz"])
        assert extractor.last_run.windows == len(model.sent) >= 4

    async def test_facts_from_every_page_are_grounded_and_kept(self):
        pages = ["Beispiel Energie GmbH", "Kundennummer K-4711"]
        model = _Model([{"facts": [_fact("aussteller", "Beispiel Energie GmbH")]},
                        {"facts": [_fact("kundennummer", "K-4711")]}])
        result = await SchichtAExtractor(llm_client=model).extract(
            "\n\n".join(pages), lang="de", pages=pages)
        assert [f.kind for f in result.facts] == ["aussteller", "kundennummer"]


class _BreakingStream:
    """Streams `pieces` chunks of 10 characters, then raises `error`; the clock
    advances `step` seconds per chunk."""

    def __init__(self, pieces, error, clock, step=5):
        self.pieces, self.error, self.clock, self.step = pieces, error, clock, step

    async def chat(self, *, model, messages, stream=False, **kwargs):
        async def gen():
            for _ in range(self.pieces):
                self.clock[0] += self.step
                yield MagicMock(message=MagicMock(content="x" * 10))
            self.clock[0] += 100                      # silence before the break
            raise self.error
        return gen()


class TestWindowFailureDetail:
    """WHY a window failed, content-free: class, stage, seconds, chunks, chars."""

    @pytest.fixture
    def clock(self, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr("services.schicht_a_extractor.time.monotonic", lambda: now[0])
        return now

    async def test_failure_before_the_first_chunk_is_stage_open(self, clock):
        model = _Model([RuntimeError("timeout"), {"facts": []}])
        extractor = SchichtAExtractor(llm_client=model)
        await extractor.extract(_text(_FALLBACK_WINDOW_CHARS + 1), lang="de")
        assert extractor.last_run.window_failures == [
            {"error": "RuntimeError", "stage": "open", "reason": None, "sec": 0, "idle_sec": 0, "chunks": 0, "chars": 0}]

    async def test_failure_mid_stream_counts_chunks_chars_and_the_silence(self, clock):
        extractor = SchichtAExtractor(llm_client=_BreakingStream(3, TimeoutError(), clock))
        result = await extractor.extract("kurzer Text", lang="de")
        assert result.error is not None
        assert extractor.last_run.window_failures == [
            {"error": "TimeoutError", "stage": "stream", "reason": None, "sec": 115, "idle_sec": 100, "chunks": 3, "chars": 30}]

    async def test_unparseable_answer_is_stage_parse(self, clock):
        model = _Model(["kein json", {"facts": []}])
        extractor = SchichtAExtractor(llm_client=model)
        await extractor.extract(_text(_FALLBACK_WINDOW_CHARS + 1), lang="de")
        [failure] = extractor.last_run.window_failures
        assert (failure["error"], failure["stage"]) == ("ValueError", "parse")

    async def test_a_window_that_answers_records_no_failure(self, clock):
        """Negative control."""
        extractor = SchichtAExtractor(llm_client=_Model([{"facts": []}]))
        await extractor.extract("kurzer Text", lang="de")
        assert extractor.last_run.window_failures == []


class TestPageBreakMeterStats:
    """Content-free per-window counters for the hypothesis that a meter table
    cut by a page break loses readings (meter on page N, readings on N+1)."""

    async def test_reading_whose_meter_stands_only_on_the_previous_page_is_counted(self):
        pages = ["Kopf\n\nZaehler Z-123 Strom\n| Stand | Datum |", "| 1204 | 01.01. |\n| 1391 | 31.12. |"]
        model = _Model([
            {"facts": [_fact("zaehlernummer", "Z-123", "identifier")]},
            {"facts": [_fact("zaehlerstand", "1391", meter="Z-123", role="end"),
                       _fact("zaehlerstand", "1204")]},
        ])
        extractor = SchichtAExtractor(llm_client=model)
        await extractor.extract("\n\n".join(pages), lang="de", pages=pages)
        first, second = extractor.last_run.window_stats
        assert (first["page"], first["meters"], first["readings"], first["overlap_chars"]) == (0, 1, 0, 0)
        assert second["page"] == 1 and second["readings"] == 2 and second["readings_no_meter"] == 1
        assert second["readings_meter_prev_page_only"] == 1
        assert second["readings_meter_in_overlap"] == 1      # the carried block held the meter
        assert second["overlap_table"] is False              # one table row only

    async def test_meter_on_its_own_page_is_not_counted_as_previous_page(self):
        """Negative control: the meter is on the reading's own page as well."""
        pages = ["Zaehler Z-123", "Zaehler Z-123 Stand 1391"]
        model = _Model([{"facts": []}, {"facts": [_fact("zaehlerstand", "1391", meter="Z-123")]}])
        extractor = SchichtAExtractor(llm_client=model)
        await extractor.extract("\n\n".join(pages), lang="de", pages=pages)
        assert extractor.last_run.window_stats[1]["readings_meter_prev_page_only"] == 0

    async def test_a_carried_table_block_is_flagged_and_a_failed_window_marked(self):
        pages = ["Kopf\n\n| Zaehler | Stand |\n| Z-1 | 100 |", "Rest", "Ende"]
        model = _Model([{"facts": []}, RuntimeError("x"), {"facts": []}])
        extractor = SchichtAExtractor(llm_client=model)
        await extractor.extract("\n\n".join(pages), lang="de", pages=pages)
        stats = extractor.last_run.window_stats
        assert [w["overlap_table"] for w in stats] == [False, True, False]
        assert [w["failed"] for w in stats] == [0, 1, 0]

    async def test_without_pages_every_window_has_page_minus_one(self):
        extractor = SchichtAExtractor(llm_client=_Model([{"facts": []}]))
        await extractor.extract("kurzer Text", lang="de")
        assert [w["page"] for w in extractor.last_run.window_stats] == [-1]


class _HangingStreams:
    """A streaming client: per call either a normal answer or a stream that
    sends `chunks` pieces and then hangs until it is closed. Records each
    call's seed and request options, and whether a hanging stream was closed."""

    supports_request_options = True

    def __init__(self, plan, answer=None):
        self.plan = list(plan)             # per call: "hang" or "answer"
        self.answer = answer or {"facts": []}
        self.seeds: list = []
        self.request_options: list = []
        self.closed = 0

    async def chat(self, *, model, messages, stream=False, options=None, request_options=None, **kwargs):
        self.seeds.append((options or {}).get("seed"))
        self.request_options.append(request_options)
        kind = self.plan.pop(0)
        text = json.dumps(self.answer)

        async def gen():
            if kind == "answer":
                for i in range(0, len(text), 9):
                    yield MagicMock(message=MagicMock(content=text[i:i + 9]))
                return
            try:
                yield MagicMock(message=MagicMock(content='{"facts": ['))
                await asyncio.Event().wait()           # the server went silent
            finally:
                self.closed += 1
        return gen()


class _Source:
    """A progress source answering from a function of the current seed."""
    interval = 0.001

    def __init__(self, client, slots=None, metrics=None):
        self.client, self._slots, self._metrics = client, slots, metrics

    async def slots(self):
        return self._slots(self.client.seeds[-1]) if self._slots else None

    async def metrics(self):
        return self._metrics


def _standing(seed):
    return [{"id": 0, "is_processing": True, "params": {"seed": seed}, "next_token": {"n_decoded": 4}}]


class TestProgressWatchInTheExtractor:
    async def test_a_real_standstill_is_aborted_and_sent_once_more(self):
        client = _HangingStreams(["hang", "answer"], answer={"facts": [_fact("aussteller", "Beispiel GmbH")]})
        extractor = SchichtAExtractor(llm_client=client, progress_source=_Source(client, _standing))
        result = await extractor.extract("Beispiel GmbH", lang="de")
        assert [f.kind for f in result.facts] == ["aussteller"] and result.error is None
        assert extractor.last_run.no_progress_retries == 1 and client.closed == 1
        assert extractor.last_run.window_failures == []
        assert client.seeds[0] != client.seeds[1]              # a fresh call, its own seed

    async def test_a_second_standstill_fails_the_window_with_the_reason(self):
        client = _HangingStreams(["hang", "hang"])
        extractor = SchichtAExtractor(llm_client=client, progress_source=_Source(client, _standing))
        result = await extractor.extract("Beispiel GmbH", lang="de")
        assert result.error is not None and extractor.last_run.no_progress_retries == 1
        [failure] = extractor.last_run.window_failures
        assert (failure["error"], failure["stage"], failure["reason"]) == (
            "NoProgressAbort", "stream", "no_progress_server")
        assert client.closed == 2

    async def test_a_long_queue_is_waited_out(self):
        """Negative control: our request in no slot, every slot busy -- the
        answer arrives after many polls and nothing is aborted."""
        class _SlowAnswer(_HangingStreams):
            async def chat(self, **kwargs):
                gen = await super().chat(**kwargs)

                async def slow():
                    for _ in range(30):
                        await asyncio.sleep(0.002)     # queued: no chunk yet
                    async for chunk in gen:
                        yield chunk
                return slow()

        client = _SlowAnswer(["answer"])
        busy = lambda _seed: [{"id": i, "is_processing": True, "params": {"seed": 1}} for i in range(4)]  # noqa: E731
        extractor = SchichtAExtractor(llm_client=client, progress_source=_Source(client, busy))
        result = await extractor.extract("Beispiel GmbH", lang="de")
        assert result.error is None and extractor.last_run.no_progress_retries == 0

    async def test_an_unidentified_slot_keeps_todays_behaviour_and_is_counted(self):
        client = _HangingStreams(["answer"])
        nobody = lambda _seed: [{"id": 0, "is_processing": False, "params": {"seed": 1}}]  # noqa: E731

        extractor = SchichtAExtractor(llm_client=client, progress_source=_Source(client, nobody))
        original = client.chat

        async def delayed(**kwargs):
            gen = await original(**kwargs)

            async def slow():
                await asyncio.sleep(0.02)
                async for chunk in gen:
                    yield chunk
            return slow()

        client.chat = delayed
        result = await extractor.extract("Beispiel GmbH", lang="de")
        assert result.error is None
        assert extractor.last_run.progress_unknown == 1 and extractor.last_run.no_progress_retries == 0

    async def test_the_watched_call_carries_a_seed_and_no_read_timeout_or_sdk_retries(self):
        client = _HangingStreams(["answer"])
        await SchichtAExtractor(llm_client=client, progress_source=_Source(client)).extract("x y", lang="de")
        [options] = client.request_options
        assert options["max_retries"] == 0 and options["timeout"].read is None
        assert isinstance(client.seeds[0], int)

    async def test_without_a_progress_source_nothing_changes_and_it_is_counted(self):
        """Negative control (the Ollama path): no seed, no request options."""
        client = _HangingStreams(["answer"])
        extractor = SchichtAExtractor(llm_client=client)          # autouse: no default source
        await extractor.extract("x y", lang="de")
        assert client.seeds == [None] and client.request_options == [None]
        assert extractor.last_run.progress_unavailable == 1

    async def test_a_client_without_request_options_gets_none(self):
        client = _HangingStreams(["answer"])
        client.supports_request_options = False
        await SchichtAExtractor(llm_client=client, progress_source=_Source(client)).extract("x y", lang="de")
        assert client.request_options == [None] and isinstance(client.seeds[0], int)


class TestNoEntryStopInTheExtractor:
    async def test_a_runaway_answer_keeps_its_entries_and_is_counted(self):
        text = '{"facts": [' + json.dumps(_fact("aussteller", "Beispiel GmbH")) + ', {"kind": "x", "value": "' \
            + "a" * 50_000 + '"}]}'
        model = _StreamModel([text], piece=200)
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract("Beispiel GmbH", lang="de")
        assert [f.kind for f in result.facts] == ["aussteller"]
        assert extractor.last_run.stalled_no_entry == 1 and extractor.last_run.stalled_windows == 1
        assert model.closed_early == [True]


class _PiecesFail(_FailoverModel):
    """The fail-over model as above, but a piece it accepts fails when
    ``fails(content)`` says so (the server dropping the call)."""

    def __init__(self, *args, fails, **kwargs):
        super().__init__(*args, **kwargs)
        self.fails = fails

    async def chat(self, *, model, messages, stream=False, fallback_answer_tokens=None, **kwargs):
        content = messages[1]["content"]
        inner = await super().chat(model=model, messages=messages, stream=stream,
                                   fallback_answer_tokens=fallback_answer_tokens, **kwargs)
        fits = fallback_answer_tokens is None or len(content) <= self.limit

        async def gen():
            if fits and self.fails(content):
                raise RuntimeError("dropped")
            async for chunk in inner:
                yield chunk

        return gen()


class TestFailoverPieceCounting:
    """A window split for the fail-over counts ONCE in failed_windows; its
    failed pieces count apart (failed_failover_pieces) -- #1742 review."""

    @staticmethod
    def _probe(context):
        async def probe(_model):
            return context
        return probe

    async def test_a_window_whose_pieces_all_fail_counts_once(self):
        big = _text(40_000)
        small = _holding(2_000, "Beispiel GmbH")
        model = _PiecesFail(limit=25_000, context_tokens=16_384, marker="Beispiel GmbH",
                            fact=_fact("aussteller", "Beispiel GmbH"),
                            fails=lambda content: "Beispiel GmbH" not in content)
        extractor = SchichtAExtractor(llm_client=model, context_probe=self._probe(65_536))
        result = await extractor.extract(big + small, lang="de", pages=[big, small])
        run = extractor.last_run
        assert run.windows == 2 and run.fallback_resplit_windows == 1
        assert run.failed_failover_pieces >= 2
        assert run.failed_windows == 1 and result.failed_windows == 1
        assert result.error == ERROR_LLM_PARTIAL
        assert [f.kind for f in result.facts] == ["aussteller"]

    async def test_a_window_with_one_failed_piece_is_partial_not_failed(self):
        text = _text(40_000) + "LETZTE ZEILE Zaehler Z-END\n"
        calls = {"n": 0}

        def fails(content):              # the first piece without the marker fails
            if "LETZTE ZEILE" in content:
                return False
            calls["n"] += 1
            return calls["n"] == 1

        model = _PiecesFail(limit=25_000, context_tokens=16_384, marker="LETZTE ZEILE",
                            fact=_fact("zaehlernummer", "Z-END", "identifier"), fails=fails)
        extractor = SchichtAExtractor(llm_client=model, context_probe=self._probe(65_536))
        result = await extractor.extract(text, lang="de")
        run = extractor.last_run
        assert (run.failed_windows, run.failed_failover_pieces) == (0, 1)
        assert result.error == ERROR_LLM_PARTIAL       # a piece is missing: not fully read
        assert [f.value for f in result.facts] == ["Z-END"]


class TestGroundingOffTheLoop:
    """Grounding normalizes the whole document and searches it per entry --
    seconds of CPU on a long one; it runs in a thread, not on the event loop
    (#1742 review)."""

    async def test_admit_and_the_grounding_text_run_in_a_worker_thread(self, monkeypatch):
        import threading

        from services import schicht_a_extractor as mod

        loop_thread = threading.get_ident()
        seen: dict[str, list[int]] = {"admit": [], "grounding": []}
        real_admit, real_grounding = mod.admit, mod.GroundingText

        def admit_spy(*args, **kwargs):
            seen["admit"].append(threading.get_ident())
            return real_admit(*args, **kwargs)

        def grounding_spy(*args, **kwargs):
            seen["grounding"].append(threading.get_ident())
            return real_grounding(*args, **kwargs)

        monkeypatch.setattr(mod, "admit", admit_spy)
        monkeypatch.setattr(mod, "GroundingText", grounding_spy)
        text = _holding(2_000, "Beispiel GmbH")
        result = await SchichtAExtractor(llm_client=_Model([{"facts": [_fact("aussteller", "Beispiel GmbH")]}])
                                         ).extract(text, lang="de")
        assert [f.kind for f in result.facts] == ["aussteller"]
        assert seen["admit"] and seen["grounding"]
        assert loop_thread not in seen["admit"] + seen["grounding"]


class TestTheFakeModelStreams:
    """The shared fake streams, so the merge/grounding/page tests above run the
    real stream path; one client that answers whole keeps its own branch."""

    async def test_every_call_of_the_default_fake_is_a_stream(self):
        pages = ["Beispiel GmbH Seite eins", "Seite zwei K-1"]
        model = _Model([{"facts": [_fact("aussteller", "Beispiel GmbH")]}, {"facts": []}], piece=7)
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract("\n\n".join(pages), lang="de", pages=pages)
        assert model.streams == len(model.sent) == 2
        assert model.in_flight == 0 and model.max_in_flight == 1     # one stream at a time, each closed
        assert [f.kind for f in result.facts] == ["aussteller"]

    async def test_a_client_answering_whole_despite_stream_is_read(self):
        """The non-streaming branch: no stream, the whole answer is parsed."""
        model = _Model([{"facts": [_fact("aussteller", "Beispiel GmbH")]}], whole=True)
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(_holding(500, "Beispiel GmbH"), lang="de")
        assert model.streams == 0 and len(model.sent) == 1
        assert [f.kind for f in result.facts] == ["aussteller"]
