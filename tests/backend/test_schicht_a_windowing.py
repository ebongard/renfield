"""Windows over a long text and the merge of their facts (services/schicht_a_windowing.py).

Pure: no model, no database. The facts are stand-ins carrying the attributes
of ``ExtractedFact``. All values are synthetic.
"""
import ast
from datetime import date
from decimal import Decimal
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.schicht_a_windowing import (
    CHARS_PER_TOKEN,
    MIN_ANSWER_TOKENS,
    MIN_WINDOW_CHARS,
    TEXT_LAYER_MARKER,
    compose_pages,
    looks_like_table,
    merge_window_facts,
    num_ctx_from_show,
    page_window_plan,
    page_windows,
    slot_context_from_props,
    split_windows,
    window_chars_for_context,
)

pytestmark = [pytest.mark.unit]

SIZE = 1000


def _split(text, size=SIZE):
    return split_windows(text, size=size)


def _lines(n, width=39):
    """n numbered lines of ``width`` characters + newline; every 2nd is followed by a blank one."""
    out = []
    for i in range(n):
        out.append(f"Zeile {i:04d} ".ljust(width, "x") + "\n")
        if i % 2 == 1:
            out.append("\n")
    return "".join(out)


def _offsets(text, windows):
    """Start offset of every window (each window is a slice of the text)."""
    offsets, cursor = [], 0
    for w in windows:
        at = text.index(w, cursor)
        offsets.append(at)
        cursor = at + 1
    return offsets


class TestSplitWindows:
    @pytest.mark.parametrize("length", [0, 1, SIZE - 1, SIZE])
    def test_text_within_one_window_is_one_window_unchanged(self, length):
        text = ("ab\n" * SIZE)[:length]
        assert _split(text) == [text]

    def test_one_character_more_is_two_windows(self):
        """Negative control for the boundary above."""
        text = _lines(40)[:SIZE + 1]
        assert len(_split(text)) == 2

    def test_windows_cover_the_whole_text_without_a_gap(self):
        text = _lines(2000)                                  # ~ 90 windows: no bound on their number
        windows = _split(text)
        assert len(windows) > 50
        offsets = _offsets(text, windows)
        assert offsets[0] == 0 and offsets[-1] + len(windows[-1]) == len(text)
        for i in range(1, len(windows)):
            previous_end = offsets[i - 1] + len(windows[i - 1])
            assert offsets[i] < previous_end                       # overlap, never a gap
            assert offsets[i] > offsets[i - 1]                     # progress
        assert all(len(w) <= SIZE for w in windows)

    def test_the_overlap_is_the_last_paragraph_of_the_previous_window(self):
        text = _lines(200)
        windows = _split(text)
        for previous, current in pairwise(windows):
            last_paragraph = previous.rstrip("\n").split("\n\n")[-1]
            assert current.startswith(last_paragraph)

    def test_windows_end_at_a_paragraph_and_start_at_a_line(self):
        windows = _split(_lines(200))
        assert all(w.endswith("\n\n") for w in windows[:-1])
        assert all(w.startswith("Zeile ") for w in windows[1:])

    def test_a_cut_never_splits_a_line(self):
        text = "".join(f"Zeile {i:04d} ".ljust(39 + i % 23, "x") + "\n" for i in range(400))
        lines = set(text.split("\n"))
        windows = _split(text)
        assert all(w.endswith("\n") for w in windows[:-1])
        assert all(line in lines for w in windows for line in w.split("\n"))

    def test_a_long_paragraph_gives_way_to_the_last_line(self):
        text = "".join(f"Zeile {i:04d} ".ljust(39, "x") + "\n" for i in range(100))   # no paragraph
        windows = _split(text)
        for previous, current in pairwise(windows):
            assert current.startswith(previous.rstrip("\n").split("\n")[-1] + "\n")

    def test_text_without_any_boundary_is_cut_hard_and_still_covered(self):
        text = "x" * (SIZE * 3 + 17)
        windows = _split(text)
        assert "".join(windows) == text and len(windows[0]) == SIZE   # no line, so no overlap

    def test_every_line_of_the_text_is_whole_in_some_window(self):
        text = _lines(200)
        windows = _split(text)
        for line in text.split("\n"):
            if line:
                assert any(line in w for w in windows), line

    @pytest.mark.parametrize("size", [0, -1])
    def test_impossible_sizes_are_refused(self, size):
        with pytest.raises(ValueError):
            split_windows("x" * 5000, size=size)


class TestWindowSize:
    def test_window_from_context_prompt_and_answer_room(self):
        prompt_chars = 5_000                                   # 2,000 tokens
        size = window_chars_for_context(65_536, prompt_chars)
        available = 65_536 - 2_000
        assert size == int((available - available // 2) * CHARS_PER_TOKEN)

    def test_the_answer_keeps_its_minimum_room_on_a_small_context(self):
        size = window_chars_for_context(16_384, 5_000)
        assert size == int((16_384 - 2_000 - MIN_ANSWER_TOKENS) * CHARS_PER_TOKEN)

    def test_a_tiny_context_still_reads_in_minimal_windows(self):
        assert window_chars_for_context(4_096, 5_000) == MIN_WINDOW_CHARS

    def test_a_larger_context_is_a_larger_window(self):
        assert window_chars_for_context(65_536, 5_000) > window_chars_for_context(32_768, 5_000)

    @pytest.mark.parametrize("props, expected", [
        ({"default_generation_settings": {"n_ctx": 65_536}, "total_slots": 4}, 65_536),   # per slot
        # the production shape: unified KV cache, 4 slots, each slot may use 262,144
        ({"default_generation_settings": {"n_ctx": 262_144}, "total_slots": 4, "n_ctx": 262_144}, 262_144),
        ({"n_ctx": 262_144, "total_slots": 4}, 65_536),                                     # total / slots
        ({"n_ctx": 32_768}, 32_768),
        ({"default_generation_settings": {"n_ctx": 0}, "n_ctx": 8_192, "total_slots": 2}, 4_096),
        ({}, None), ({"n_ctx": "viel"}, None), ([], None), (None, None), ({"n_ctx": True}, None),
    ])
    def test_slot_context_from_props(self, props, expected):
        assert slot_context_from_props(props) == expected

    @pytest.mark.parametrize("show, expected", [
        ({"parameters": "stop \"<|im_end|>\"\nnum_ctx                        32768\ntemperature 0.7"}, 32_768),
        ({"parameters": "temperature 0.7"}, None),
        ({}, None), ({"parameters": 5}, None), (None, None),
    ])
    def test_num_ctx_from_show(self, show, expected):
        assert num_ctx_from_show(show) == expected


# --------------------------------------------------------------------------
# merge
# --------------------------------------------------------------------------


def _fact(kind, value, category="universal", normalized=None, **extra):
    return SimpleNamespace(category=category, kind=kind, value=value, normalized_value=normalized,
                           obligation_date=extra.get("due"), amount_value=extra.get("amount"),
                           legal_gate=extra.get("legal_gate", False))


def _reading(value, normalized):
    return _fact("zaehlerstand", value, normalized=normalized)


def _merge(per_window):
    return merge_window_facts(per_window)


class TestMerge:
    def test_same_fact_in_two_windows_is_kept_once_first_wins(self):
        first = _fact("aussteller", "Beispiel Energie GmbH")
        again = _fact("aussteller", "Beispiel  Energie GmbH")       # spacing differs only
        facts, stats = _merge([[first], [again, _fact("kundennummer", "K-1")]])
        assert facts[0] is first and [f.kind for f in facts] == ["aussteller", "kundennummer"]
        assert stats.duplicates == 1

    def test_different_value_kind_or_category_is_not_a_duplicate(self):
        """Negative control: only category + kind + normalized value together."""
        facts, stats = _merge([
            [_fact("betrag", "10,00"), _fact("kundennummer", "K-1", "identifier", "K-1")],
            [_fact("betrag", "11,00"), _fact("vertragskonto", "K-1", "identifier", "K-1"),
             _fact("kundennummer", "K-1", "universal")],
        ])
        assert len(facts) == 5 and stats.duplicates == 0

    def test_identifier_is_matched_on_its_normalized_value(self):
        facts, stats = _merge([
            [_fact("zaehlernummer", "1 EMH 00", "identifier", "1EMH00")],
            [_fact("zaehlernummer", "1EMH00", "identifier", "1EMH00")],
        ])
        assert len(facts) == 1 and stats.duplicates == 1

    def test_equal_facts_within_one_window_both_stay(self):
        """Negative control: a single answer is never deduplicated — only the
        overlap between two windows is. The single-call path keeps both too."""
        one = [_fact("aussteller", "Beispiel Energie GmbH"), _fact("aussteller", "Beispiel Energie GmbH")]
        facts, stats = _merge([one, []])
        assert facts == one and stats.duplicates == 0

    def test_one_kept_fact_absorbs_one_fact_per_later_window(self):
        a = _fact("abschlag", "98,00")
        facts, stats = _merge([[a], [_fact("abschlag", "98,00"), _fact("abschlag", "98,00")],
                               [_fact("abschlag", "98,00")]])
        # window 2 stated it twice: one is the overlap's copy, the other stays;
        # window 3's single copy is absorbed by the first again.
        assert len(facts) == 2 and stats.duplicates == 2 and facts[0] is a

    def test_dated_obligation_quoted_from_the_same_passage_is_one(self):
        """The overlap is read twice and the excerpt is cut differently."""
        a = _fact("zahlung", "Bitte zahlen Sie den Betrag von 80,00 EUR bis 15.01.2025", "obligation",
                  due=date(2025, 1, 15), amount=Decimal("80.00"))
        b = _fact("zahlung", "zahlen Sie den Betrag von 80,00 EUR bis 15.01.2025 ohne Abzug.", "obligation",
                  due=date(2025, 1, 15), amount=Decimal("80.00"), legal_gate=True)
        facts, stats = _merge([[a], [b]])
        assert facts == [a] and stats.duplicates == 1
        assert a.legal_gate is True              # either window stating it is enough

    def test_two_appointments_on_one_day_survive(self):
        """Negative control (review finding): same kind, same date, no amount —
        but two passages. Within one window and across two."""
        a = _fact("termin", "Zahnarzt 9:00", "obligation", due=date(2027, 1, 15))
        b = _fact("termin", "Elternabend 19:00", "obligation", due=date(2027, 1, 15))
        assert _merge([[a, b], []])[0] == [a, b]
        facts, stats = _merge([[a], [b]])
        assert facts == [a, b] and stats.duplicates == 0
        for kind in ("frist", "ablauf"):
            x = _fact(kind, "Widerspruch gegen den Bescheid vom 02.01.", "obligation", due=date(2027, 2, 1))
            y = _fact(kind, "Abgabe der Erklaerung beim Amt", "obligation", due=date(2027, 2, 1))
            assert len(_merge([[x], [y]])[0]) == 2

    def test_obligations_with_another_date_amount_or_kind_stay_apart(self):
        base = dict(category="obligation")
        passage = "Bitte zahlen Sie den Betrag bis zum genannten Termin"
        facts, stats = _merge([
            [_fact("zahlung", passage, due=date(2025, 1, 15), amount=Decimal("80"), **base)],
            [_fact("zahlung", passage, due=date(2025, 2, 15), amount=Decimal("80"), **base),
             _fact("zahlung", passage, due=date(2025, 1, 15), amount=Decimal("90"), **base),
             _fact("kuendigung", passage, due=date(2025, 1, 15), amount=Decimal("80"), **base)],
        ])
        assert len(facts) == 4 and stats.duplicates == 0

    def test_undated_obligation_needs_the_same_text(self):
        a = _fact("kuendigung", "Kuendigung drei Monate zum Jahresende", "obligation")
        facts, stats = _merge([[a], [_fact("kuendigung", "Kuendigung  drei Monate zum Jahresende", "obligation"),
                                     _fact("kuendigung", "Sonderkuendigung bei Preisaenderung", "obligation")]])
        assert len(facts) == 2 and stats.duplicates == 1

    def test_reading_seen_twice_keeps_the_one_that_states_more(self):
        poor = _reading("500", "meter=S-1;reading=500;role=unknown")
        rich = _reading("500 kWh", "meter=S-1;reading=500;unit=kWh;date=2024-12-31;role=end")
        other = _fact("aussteller", "Beispiel Energie GmbH")
        facts, stats = _merge([[poor, other], [rich]])
        assert facts == [rich, other]            # at the first one's position
        assert stats.duplicates == 1

    def test_readings_of_two_meters_or_two_registers_stay_apart(self):
        """Negative control: same date and role, another meter or another value
        (two tariff registers of one meter) are different readings."""
        facts, stats = _merge([
            [_reading("500", "meter=S-1;reading=500;date=2024-12-31;role=end"),
             _reading("500", "meter=W-2;reading=500;date=2024-12-31;role=end")],
            [_reading("700", "meter=S-1;reading=700;date=2024-12-31;role=end")],
        ])
        assert len(facts) == 3 and stats.duplicates == 0

    def test_same_meter_and_value_with_other_date_or_role_stay_apart(self):
        facts, stats = _merge([
            [_reading("500", "meter=S-1;reading=500;date=2024-01-01;role=end")],
            [_reading("500", "meter=S-1;reading=500;date=2024-12-31;role=end")],
            [_reading("500", "meter=S-1;reading=500;date=2024-12-31;role=start")],
        ])
        assert len(facts) == 3 and stats.duplicates == 0

    def test_meterless_readings_of_another_unit_or_medium_stay_apart(self):
        """Review finding: `1234` kWh of electricity and `1234` m3 of gas are
        not one reading because neither names its meter."""
        strom = _reading("1234", "reading=1234;unit=kWh;role=unknown;medium=strom")
        gas = _reading("1234", "reading=1234;unit=m3;role=unknown;medium=gas")
        facts, stats = _merge([[strom], [gas]])
        assert facts == [strom, gas] and stats.duplicates == 0
        only_unit = _reading("1234", "reading=1234;unit=m3;role=unknown")
        assert len(_merge([[strom], [only_unit]])[0]) == 2          # the unit alone separates
        only_medium = _reading("1234", "reading=1234;role=unknown;medium=gas")
        assert len(_merge([[strom], [only_medium]])[0]) == 2        # ... and so does the medium

    def test_meterless_reading_stating_less_is_still_the_same_one(self):
        """Control for the finding above: what only ONE copy states does not
        separate them, and unit case does not either."""
        strom = _reading("1234", "reading=1234;unit=kWh;role=unknown;medium=strom")
        bare = _reading("1234", "reading=1234;role=unknown")
        other_case = _reading("1234", "reading=1234;unit=KWH;role=end;medium=strom")
        facts, stats = _merge([[strom], [bare], [other_case]])
        assert stats.duplicates == 2 and facts == [other_case]     # the richest copy, first position

    def test_equal_readings_within_one_window_both_stay(self):
        one = [_reading("500", "meter=S-1;reading=500;role=end"),
               _reading("500", "meter=S-1;reading=500;role=end")]
        facts, stats = _merge([one])
        assert facts == one and stats.duplicates == 0

    def test_reading_without_normalized_form_falls_back_to_its_value(self):
        facts, stats = _merge([[_reading("12.345", None)], [_reading("12.345", None)],
                               [_reading("12.346", None)]])
        assert len(facts) == 2 and stats.duplicates == 1

    def test_no_cap_every_distinct_fact_of_every_window_stays(self):
        """No count cap: the merge removes only overlap duplicates (the old cap
        of 60 kept 60 of these 120)."""
        windows = [[_fact(f"k{w}_{i}", "v") for i in range(40)] for w in range(3)]
        facts, stats = _merge(windows)
        assert len(facts) == 120 and stats.duplicates == 0
        assert [f.kind for f in facts][:2] == ["k0_0", "k0_1"] and facts[-1].kind == "k2_39"

    def test_many_obligations_and_readings_all_stay(self):
        obligations = [_fact("zahlung", f"o{i}", "obligation", due=date(2025, 1, 1 + i)) for i in range(28)]
        readings = [_reading(str(i), f"meter=M{i};reading={i};role=unknown") for i in range(90)]
        facts, _ = _merge([[*obligations[:14], *readings[:45]], [*obligations[14:], *readings[45:]]])
        assert sum(1 for f in facts if f.category == "obligation") == 28
        assert sum(1 for f in facts if f.kind == "zaehlerstand") == 90

    def test_two_tenants_of_one_role_on_two_pages_both_stay(self):
        """A lease kind's normalized form holds no identity (``role=mieter``):
        two different tenants, one per window, are two facts, not one."""
        first = _fact("mietvertrag_partei", "Erika Beispiel", "party", "role=mieter")
        second = _fact("mietvertrag_partei", "Max Muster", "party", "role=mieter")
        facts, stats = _merge([[first], [second]])
        assert facts == [first, second] and stats.duplicates == 0

    def test_two_flats_or_head_counts_on_two_pages_both_stay(self):
        facts, stats = _merge([
            [_fact("mietobjekt", "Gartenweg 1, Wohnung Nr. 3", "other", "unit_label=Nr. 3"),
             _fact("personenzahl", "2 Personen (Wohnung links)", "other", "persons=2")],
            [_fact("mietobjekt", "Gartenweg 5, Wohnung Nr. 3", "other", "unit_label=Nr. 3"),
             _fact("personenzahl", "2 Personen (Wohnung rechts)", "other", "persons=2")],
        ])
        assert len(facts) == 4 and stats.duplicates == 0

    def test_the_same_tenant_read_twice_by_the_overlap_is_one(self):
        """Negative control: the overlap's copy of the SAME party still merges."""
        first = _fact("mietvertrag_partei", "Erika Beispiel", "party", "role=mieter")
        again = _fact("mietvertrag_partei", "Erika  Beispiel", "party", "role=mieter")
        facts, stats = _merge([[first], [again]])
        assert facts == [first] and stats.duplicates == 1

    def test_empty_windows(self):
        assert _merge([[], []])[0] == []
        assert _merge([])[0] == []


# ---------------------------------------------------------------------------
# One window per page
# ---------------------------------------------------------------------------


class TestPageWindows:
    def test_one_window_per_page_opening_with_the_last_paragraph_before(self):
        pages = ["Kopf\n\nAbsatz eins A\nzweite Zeile A", "Seite zwei\n\nEnde B", "Seite drei"]
        windows = page_windows(pages, size=SIZE)
        assert len(windows) == 3
        assert windows[0] == pages[0]
        assert windows[1] == "Absatz eins A\nzweite Zeile A\n\n" + pages[1]
        assert windows[2] == "Ende B\n\nSeite drei"
        assert "Kopf" not in windows[1]                    # only the LAST paragraph carries over

    def test_a_table_split_by_a_page_break_is_whole_in_exactly_one_window(self):
        rows = [f"| Zaehler Z-{i} | {i}000,5 | kWh |" for i in range(4)]
        page1 = "Rechnung\n\nVerbrauchstabelle\n" + "\n".join(rows[:2])
        page2 = "\n".join(rows[2:]) + "\n\nSumme 99,00 EUR"
        windows = page_windows([page1, page2], size=SIZE)
        whole = [w for w in windows if all(r in w for r in rows)]
        assert len(whole) == 1 and "Verbrauchstabelle" in whole[0]

    def test_short_pages_are_not_merged_and_empty_pages_skipped(self):
        pages = ["A eins", "  \n\n ", "", "B zwei", "C drei"]
        windows = page_windows(pages, size=SIZE)
        assert len(windows) == 3
        assert windows[1] == "A eins\n\nB zwei"           # the overlap jumps the empty pages

    def test_an_overlong_last_paragraph_carries_only_its_last_line(self):
        long_para = "\n".join(f"Zeile {i:03d} " + "x" * 30 for i in range(40))
        windows = page_windows([long_para, "Seite zwei"], size=SIZE)
        assert windows[-1] == "Zeile 039 " + "x" * 30 + "\n\nSeite zwei"

    def test_a_page_longer_than_the_window_is_cut_further(self):
        giant = _lines(80) + "SEITENENDE"
        windows = page_windows(["Seite eins", giant, "Seite drei"], size=SIZE)
        assert len(windows) > 3
        assert windows[0] == "Seite eins" and windows[-1].endswith("Seite drei")
        assert any("SEITENENDE" in w for w in windows[1:-1])
        assert all(len(w) <= SIZE for w in windows)

    def test_text_layer_part_gets_its_own_overlap(self):
        pages = compose_pages({1: "ocr eins\n\nOCR-ENDE", 2: "ocr zwei"},
                              {1: "layer eins\n\nLAYER-ENDE", 2: "layer zwei"})
        windows = page_windows(pages, size=SIZE)
        assert windows[1] == ("OCR-ENDE\n\nocr zwei" + TEXT_LAYER_MARKER + "LAYER-ENDE\n\nlayer zwei")


class TestComposePages:
    def test_main_and_layer_side_by_side_per_page_number(self):
        assert compose_pages({1: "a", 2: "b"}, {1: "x", 3: "z"}) == [
            "a" + TEXT_LAYER_MARKER + "x", "b" + TEXT_LAYER_MARKER, TEXT_LAYER_MARKER + "z"]

    def test_one_source_alone_has_no_marker(self):
        assert compose_pages({2: "b", 1: "a"}, {}) == ["a", "b"]
        assert compose_pages({}, {1: "x"}) == ["x"]


# ---------------------------------------------------------------------------
# Every caller passes the page info
# ---------------------------------------------------------------------------

_REPO = Path(__file__).resolve().parents[2]


def _calls_without_pages(source: str) -> tuple[int, list[int]]:
    """(calls found, line numbers lacking page info) for: the extractor entry
    points (`.extract(` on a SchichtAExtractor, `._extract_llm(`) without a
    `pages=` keyword; a hook dispatch or result dict carrying `field_text`
    without `field_pages`."""
    tree = ast.parse(source)
    other = {name for node in ast.walk(tree) if isinstance(node, ast.Assign)
             and isinstance(node.value, ast.Call)
             and not ast.unparse(node.value.func).endswith("SchichtAExtractor")
             for t in node.targets if isinstance(t, ast.Name) for name in [t.id]}
    def entry_point(call: ast.Call) -> bool:
        if not isinstance(call.func, ast.Attribute):
            return False
        receiver = call.func.value
        return call.func.attr == "_extract_llm" or (call.func.attr == "extract" and (
            (isinstance(receiver, ast.Call) and ast.unparse(receiver.func).endswith("SchichtAExtractor"))
            or (isinstance(receiver, ast.Name) and receiver.id == "extractor" and receiver.id not in other)))

    found, missing = 0, []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            keywords = {k.arg for k in node.keywords}
            if entry_point(node):
                wanted = "pages"
            elif "field_text" in keywords:
                wanted = "field_pages"
            else:
                continue
            found += 1
            if wanted not in keywords:
                missing.append(node.lineno)
        elif isinstance(node, ast.Dict):
            keys = {k.value for k in node.keys if isinstance(k, ast.Constant)}
            if "field_text" in keys:
                found += 1
                if "field_pages" not in keys:
                    missing.append(node.lineno)
    return found, sorted(missing)


class TestEveryCallerPassesPages:
    """The page is the extraction unit only if the page texts reach the
    extractor on every path: processor result -> hook dispatch -> hook ->
    extract -> _extract_llm, and every script that runs the extractor."""

    def test_every_extractor_caller_passes_page_info(self):
        files = [p for p in [*(_REPO / "src/backend").rglob("*.py"), *(_REPO / "bin").glob("*.py")]
                 if "SchichtAExtractor" in (text := p.read_text(encoding="utf-8")) or "field_text" in text]
        total, offenders = 0, []
        for path in files:
            found, missing = _calls_without_pages(path.read_text(encoding="utf-8"))
            total += found
            offenders += [f"{path.relative_to(_REPO)}:{line}" for line in missing]
        assert offenders == []
        # hook->extract, extract->_extract_llm, the processor dict, the
        # rag_service dispatch, the live script and both fixture evals.
        assert total >= 7

    def test_negative_control_a_caller_without_pages_is_reported(self):
        source = (
            "async def f(field_text, other):\n"
            "    await SchichtAExtractor().extract(field_text, lang='de')\n"
            "    extractor = SchichtAExtractor()\n"
            "    await extractor._extract_llm(field_text, lang='de')\n"
            "    await run_hooks('post_document_ingest', field_text=field_text)\n"
            "    x = {'field_text': field_text}\n"
            "    extractor = Other()\n"
            "    await extractor.extract(field_text)\n"
        )
        assert _calls_without_pages(source) == (4, [2, 4, 5, 6])
        fixed = (source.replace("lang='de')", "lang='de', pages=None)")
                 .replace("field_text=field_text)", "field_text=field_text, field_pages=None)")
                 .replace("{'field_text': field_text}", "{'field_text': field_text, 'field_pages': None}"))
        assert _calls_without_pages(fixed) == (4, [])


class TestPageWindowPlan:
    def test_plan_names_page_previous_page_and_carried_block(self):
        plan = page_window_plan(["A eins\n\nENDE A", "", "B zwei"], size=SIZE)
        assert [(w.page, w.previous, w.overlap) for w in plan] == [(0, -1, ""), (2, 0, "ENDE A")]
        assert [w.text for w in plan] == page_windows(["A eins\n\nENDE A", "", "B zwei"], size=SIZE)

    def test_only_the_first_piece_of_a_cut_page_carries_the_block(self):
        plan = page_window_plan(["Kopf\n\nENDE", _lines(80)], size=SIZE)
        assert plan[1].overlap == "ENDE" and len(plan) > 2
        assert all(w.overlap == "" and w.page == 1 for w in plan[2:])


class TestLooksLikeTable:
    @pytest.mark.parametrize("block", ["| a | 1 |\n| b | 2 |", "Zaehler   Stand   Datum\nZ-1   100   01.01."])
    def test_table_rows(self, block):
        assert looks_like_table(block) is True

    @pytest.mark.parametrize("block", ["", "| a | 1 |", "Ein Absatz\nmit zwei Zeilen", "a   b\nc   d"])
    def test_not_a_table(self, block):
        assert looks_like_table(block) is False
