"""Windows over a long text and the merge of their facts (services/schicht_a_windowing.py).

Pure: no model, no database. The facts are stand-ins carrying the attributes
of ``ExtractedFact``. All values are synthetic.
"""
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from services.schicht_a_windowing import merge_window_facts, min_chars_covered, split_windows

pytestmark = [pytest.mark.unit]

SIZE, OVERLAP = 1000, 120


def _split(text, max_windows=1000, size=SIZE, overlap=OVERLAP):
    return split_windows(text, size=size, overlap=overlap, max_windows=max_windows)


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
        assert _split(text) == ([text], length)

    def test_one_character_more_is_two_windows(self):
        """Negative control for the boundary above."""
        text = _lines(40)[:SIZE + 1]
        windows, covered = _split(text)
        assert len(windows) == 2 and covered == len(text)

    def test_windows_cover_the_text_without_a_gap_and_overlap(self):
        text = _lines(200)
        windows, covered = _split(text)
        assert covered == len(text) and len(windows) > 3
        offsets = _offsets(text, windows)
        assert offsets[0] == 0
        assert offsets[-1] + len(windows[-1]) == len(text)
        for i in range(1, len(windows)):
            previous_end = offsets[i - 1] + len(windows[i - 1])
            assert offsets[i] < previous_end                       # overlap, never a gap
            assert previous_end - offsets[i] <= OVERLAP
            assert offsets[i] > offsets[i - 1]                     # progress
        assert all(len(w) <= SIZE for w in windows)

    def test_windows_end_at_a_paragraph_and_start_at_a_line(self):
        text = _lines(200)
        windows, _ = _split(text)
        for w in windows[:-1]:
            assert w.endswith("\n\n")
        for w in windows[1:]:
            assert w.lstrip("\n").startswith("Zeile ")   # a line start (possibly a blank line)

    def test_line_boundary_when_there_is_no_paragraph(self):
        text = "".join(f"Zeile {i:04d} ".ljust(39, "x") + "\n" for i in range(100))
        windows, covered = _split(text)
        assert covered == len(text)
        assert all(w.endswith("\n") for w in windows[:-1])
        assert all(w.startswith("Zeile ") for w in windows[1:])

    def test_text_without_any_boundary_is_cut_hard_and_still_covered(self):
        text = "x" * (SIZE * 3 + 17)
        windows, covered = _split(text)
        assert covered == len(text)
        assert len(windows[0]) == SIZE
        offsets = _offsets_by_length(windows)
        assert offsets[-1] + len(windows[-1]) == len(text)

    def test_every_line_of_the_text_is_whole_in_some_window(self):
        """What the overlap is for: no line exists only as two halves."""
        text = _lines(200)
        windows, _ = _split(text)
        for line in text.split("\n"):
            if line:
                assert any(line in w for w in windows), line

    def test_window_bound_stops_and_reports_what_was_not_read(self):
        text = _lines(400)
        windows, covered = _split(text, max_windows=3)
        assert len(windows) == 3
        assert covered < len(text)
        assert text[:covered].endswith(windows[-1])

    def test_enough_windows_read_everything(self):
        """Negative control for the bound."""
        text = _lines(400)
        _windows, covered = _split(text, max_windows=1000)
        assert covered == len(text)

    def test_production_sizes_reach_the_longest_measured_text_in_the_worst_case(self):
        """12,000 / 1,500 / 8 windows. Worst case: every boundary search finds
        its only line break right at the floor of its slack, every overlap is
        the full one — 10,501 + 7 x 9,001 = 73,508 characters, not the 75,000
        once claimed. Still beyond the longest text measured (~68,000)."""
        floor = min_chars_covered(size=12_000, overlap=1_500, max_windows=8)
        assert floor == 73_508 > 68_000
        chars = ["y"] * 120_000
        for k in range(12):                        # the only line break of each window, at its floor
            chars[10_500 + k * 9_001] = "\n"
        _windows, covered = split_windows("".join(chars), size=12_000, overlap=1_500, max_windows=8)
        assert covered == floor                    # the bound is reached, so it is the minimum
        friendly = "x" * 200_000                   # control: no boundary, nothing given up
        assert split_windows(friendly, size=12_000, overlap=1_500, max_windows=8)[1] == 85_500

    @pytest.mark.parametrize("size,overlap", [(1000, 900), (1000, 875), (0, 0), (100, -1)])
    def test_impossible_sizes_are_refused(self, size, overlap):
        with pytest.raises(ValueError):
            split_windows("x" * 5000, size=size, overlap=overlap, max_windows=4)


def _offsets_by_length(windows):
    """Offsets for a text without boundaries: every window starts ``OVERLAP`` before the last end."""
    offsets, end = [0], len(windows[0])
    for w in windows[1:]:
        offsets.append(end - OVERLAP)
        end = offsets[-1] + len(w)
    return offsets


# --------------------------------------------------------------------------
# merge
# --------------------------------------------------------------------------


def _fact(kind, value, category="universal", normalized=None, **extra):
    return SimpleNamespace(category=category, kind=kind, value=value, normalized_value=normalized,
                           obligation_date=extra.get("due"), amount_value=extra.get("amount"),
                           legal_gate=extra.get("legal_gate", False))


def _reading(value, normalized):
    return _fact("zaehlerstand", value, normalized=normalized)


def _merge(per_window, max_obligations=50, max_open_facts=60, priority_kinds=()):
    return merge_window_facts(per_window, max_obligations=max_obligations,
                              max_open_facts=max_open_facts, priority_kinds=priority_kinds)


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

    def test_caps_hold_across_windows_and_the_drop_is_counted(self):
        windows = [[_fact(f"k{w}_{i}", "v") for i in range(40)] for w in range(3)]
        facts, stats = _merge(windows, max_open_facts=60)
        assert len(facts) == 60 and stats.dropped_facts == 60
        # window by window in turn: no window loses everything
        per_window = [sum(1 for f in facts if f.kind.startswith(f"k{w}_")) for w in range(3)]
        assert per_window == [20, 20, 20]
        # ... and the order is still the order of the windows
        assert [f.kind for f in facts][:2] == ["k0_0", "k0_1"]
        assert facts[-1].kind == "k2_19"

    def test_under_the_cap_nothing_is_dropped(self):
        windows = [[_fact(f"k{w}_{i}", "v") for i in range(20)] for w in range(3)]
        facts, stats = _merge(windows, max_open_facts=60)
        assert len(facts) == 60 and stats.dropped_facts == 0 and stats.dropped_obligations == 0

    def test_priority_kinds_survive_a_cap_on_the_last_window(self):
        windows = [[_fact(f"k{i}", "v") for i in range(60)],
                   [_fact(f"m{i}", "v") for i in range(30)]
                   + [_fact("zaehlernummer", "S-1", "identifier", "S-1"),
                      _reading("500", "meter=S-1;reading=500;role=end")]]
        facts, stats = _merge(windows, max_open_facts=10,
                              priority_kinds=("zaehlernummer", "zaehlerstand"))
        assert stats.dropped_facts == 82
        assert {"zaehlernummer", "zaehlerstand"} <= {f.kind for f in facts}
        without, _ = _merge(windows, max_open_facts=10)
        assert "zaehlerstand" not in {f.kind for f in without}      # control: priority is what kept it

    def test_priority_kinds_never_crowd_out_the_rest(self):
        """Review finding: 60 readings over two windows plus the two facts a
        document's title and date come from. Priority used to take the whole
        cap; it is a reserve of half of it."""
        readings = [_reading(str(i), f"meter=M{i};reading={i};role=unknown") for i in range(60)]
        others = [_fact("rechnungsdatum", "01.02.2026"), _fact("aussteller", "Beispiel GmbH")]
        facts, stats = _merge([others + readings[:30], readings[30:]], max_open_facts=60,
                              priority_kinds=("zaehlernummer", "zaehlerstand"))
        kinds = [f.kind for f in facts]
        assert "rechnungsdatum" in kinds and "aussteller" in kinds
        assert len(facts) == 60 and stats.dropped_facts == 2
        assert kinds.count("zaehlerstand") == 58

    def test_priority_reserve_is_half_the_cap_then_windows_take_turns(self):
        readings = [_reading(str(i), f"meter=M{i};reading={i};role=unknown") for i in range(40)]
        others = [_fact(f"k{i}", "v") for i in range(40)]
        facts, _ = _merge([readings, others], max_open_facts=20,
                          priority_kinds=("zaehlerstand",))
        kinds = [f.kind for f in facts]
        # 10 reserved readings, then 5 more readings (window 1) and 5 others (window 2) in turn
        assert kinds.count("zaehlerstand") == 15 and len(facts) == 20
        assert [k for k in kinds if k != "zaehlerstand"] == ["k0", "k1", "k2", "k3", "k4"]

    def test_obligation_cap_is_separate_from_the_fact_cap(self):
        obligations = [_fact("zahlung", f"o{i}", "obligation", due=date(2025, 1, 1 + i))
                       for i in range(6)]
        facts, stats = _merge([[*obligations[:3], _fact("a", "1")], [*obligations[3:], _fact("b", "2")]],
                              max_obligations=4, max_open_facts=60)
        assert stats.dropped_obligations == 2 and stats.dropped_facts == 0
        assert sum(1 for f in facts if f.category == "obligation") == 4
        assert {"a", "b"} <= {f.kind for f in facts}

    def test_empty_windows(self):
        assert _merge([[], []])[0] == []
        assert _merge([])[0] == []
