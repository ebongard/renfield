"""Grounding: a model-extracted fact is admitted when the document text holds it.

This replaces the fixed caps on how many facts a document may keep (60 open
facts, 50 obligations, 120 per document, a meter reserve): a cap cost real
facts of rich documents (a measured long bill: 251 entries -> 76 kept) and
was only ever a guard against a hostile or looping answer. Grounding guards
against that without a number: an entry is kept when its VALUE or its
EXCERPT occurs in the text the model read. A hallucinated or garbage entry
does not occur there; a real one does, however many there are.

Generous on purpose — losing a real fact is the failure to avoid, so the
matcher, not the rule, is loosened when a measurement shows a real fact
dropped. A snippet occurs in the text when, after normalizing both:

- case, Unicode compatibility forms (NFKC), non-breaking and other blanks,
  soft hyphens, typographic quotes and dashes, and a word hyphenated at a
  line end are ignored, and so are all blanks, line breaks and punctuation
  (letter-spaced OCR, an id split over two lines);
- a number matches the same number in either grouping/decimal convention,
  with or without currency, unit or sign (``1.234,50 EUR`` = ``1,234.50`` =
  ``1234.5 €``);
- a date matches the same date in the usual German, English or ISO
  spellings (``31.12.2024`` = ``2024-12-31`` = ``31. Dezember 2024`` =
  ``December 31, 2024``);
- an excerpt the model shortened with an ellipsis matches when every part
  does; a long excerpt matches when at least three quarters of it does (an
  OCR slip the model silently corrected).

Pure: no database, no model, no settings.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation
from functools import cached_property
from typing import Any

# Content-free reasons for a dropped entry (counted, never logged with content).
REASON_UNGROUNDED_NO_EXCERPT = "ungrounded_value_no_excerpt"
REASON_UNGROUNDED = "ungrounded_value_and_excerpt"
# Meter-reading parts that are dropped from the normalized form (the fact stays).
PART_METER_UNGROUNDED = "meter_ungrounded"
PART_UNIT_UNGROUNDED = "unit_ungrounded"

_QUOTES = dict.fromkeys(map(ord, "‘’‚‛′´`"), "'") | dict.fromkeys(
    map(ord, "“”„‟″«»"), '"')
_DASHES = dict.fromkeys(map(ord, "‐‑‒–—―−⁃"), "-")
_INVISIBLE = dict.fromkeys(map(ord, "­​‌‍⁠﻿"), None)
_LINE_END_HYPHEN_RE = re.compile(r"(?<=[^\W\d_])-[ \t]*\r?\n\s*(?=[^\W\d_])")
_NON_ALNUM_RE = re.compile(r"[\W_]+")
# A word: a run of letters or a run of digits, so a layout that glues a date to
# the next word reads like one that does not.
_WORD_RE = re.compile(r"\d+|[^\W\d_]+")

# A blank groups thousands only before exactly three digits ("12 345"), else
# two numbers side by side ("31.12.2024 4.711,99") would read as one.
_NUMBER_RE = re.compile(r"\d+(?:(?:[.,']|\s(?=\d{3}(?!\d)))\d+)*")
_UNIT_WORDS = frozenset({
    "eur", "euro", "euros", "usd", "chf", "gbp", "ct", "cent", "cents", "kwh", "mwh", "wh", "kw", "w",
    "m3", "cbm", "l", "liter", "ltr", "gj", "h", "std", "min", "stk", "st", "qm", "m2", "km", "kg", "t",
    "mon", "monat", "jahr", "pa", "p", "brutto", "netto", "inkl", "zzgl", "mwst", "ust", "ca",
})
_UNIT_SIGNS = "€$£%‰°+-±"

_MONTHS = {
    "januar": 1, "jan": 1, "jänner": 1, "jaenner": 1, "january": 1,
    "februar": 2, "feb": 2, "february": 2, "feber": 2,
    "märz": 3, "maerz": 3, "mrz": 3, "mär": 3, "mar": 3, "march": 3,
    "april": 4, "apr": 4,
    "mai": 5, "may": 5,
    "juni": 6, "jun": 6, "june": 6,
    "juli": 7, "jul": 7, "july": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "oktober": 10, "okt": 10, "oct": 10, "october": 10,
    "november": 11, "nov": 11,
    "dezember": 12, "dez": 12, "dec": 12, "december": 12,
}
_MONTH_ALT = "|".join(sorted(map(re.escape, _MONTHS), key=len, reverse=True))
_ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)")
_NUM_DATE_RE = re.compile(r"(?<!\d)(\d{1,2})\s?([./])\s?(\d{1,2})\s?\2\s?(\d{4}|\d{2})(?!\d)")
_DAY_MONTH_RE = re.compile(rf"(?<!\d)(\d{{1,2}})\.?\s*({_MONTH_ALT})\.?\s*(\d{{4}}|\d{{2}})(?!\d)")
_MONTH_DAY_RE = re.compile(rf"\b({_MONTH_ALT})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})(?!\d)")
# A day and month printed without a year ("15.03." on a bank statement line):
# both dots, no digit around it -- "15.03.2024" and "1.234,56" are no match.
_DAY_MONTH_ONLY_RE = re.compile(r"(?<![\d.,])(\d{1,2})\.(\d{1,2})\.(?![\d,])")

_SHINGLE = 8
_LONG_EXCERPT = 24          # squished characters from which partial coverage counts
_COVERAGE = 0.75


def normalize(text: Any) -> str:
    """Case, NFKC, quotes, dashes, invisible marks, line-end hyphenation and
    blanks normalized; words stay apart by one blank."""
    s = unicodedata.normalize("NFKC", str(text or "")).translate(_INVISIBLE)
    s = _LINE_END_HYPHEN_RE.sub("", s)
    s = s.translate(_QUOTES).translate(_DASHES).casefold()
    return " ".join(s.split())


def words_in(text: Any) -> list[str]:
    """The words (letter runs, digit runs) of the normalized text, in order."""
    return _WORD_RE.findall(normalize(text))


def squish(text: Any) -> str:
    """Only letters and digits of the normalized text."""
    return _NON_ALNUM_RE.sub("", normalize(text))


def number_values(token: str) -> set[Decimal]:
    """Every value a printed number can mean, in either convention."""
    t = token.replace(" ", "").replace("'", "")
    out: set[Decimal] = set()

    def add(s: str) -> None:
        try:
            value = Decimal(s)
        except InvalidOperation:
            return
        if value.is_finite():
            out.add(value)

    dots, commas = t.count("."), t.count(",")
    if dots and commas:
        mark = "." if t.rfind(".") > t.rfind(",") else ","
        other = "," if mark == "." else "."
        integer, _, fraction = t.rpartition(mark)
        add(integer.replace(other, "") + "." + fraction)
    elif dots or commas:
        sep = "." if dots else ","
        if t.count(sep) > 1:
            add(t.replace(sep, ""))
        else:
            add(t.replace(sep, "."))
            add(t.replace(sep, ""))
    else:
        add(t)
    return out


def _numbers_in(text: str) -> set[Decimal]:
    out: set[Decimal] = set()
    for token in _NUMBER_RE.findall(text):
        out |= number_values(token)
    return out


def _year(raw: str) -> int:
    year = int(raw)
    return year + 2000 if year < 100 else year


def _date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def dates_in(text: Any) -> set[date]:
    """Dates in the usual German / English / ISO spellings (normalized text)."""
    s = normalize(text)
    found: set[date | None] = set()
    for y, m, d in _ISO_DATE_RE.findall(s):
        found.add(_date(int(y), int(m), int(d)))
    for a, sep, b, y in _NUM_DATE_RE.findall(s):
        found.add(_date(_year(y), int(b), int(a)))          # day first (de, en-GB)
        if sep == "/":
            found.add(_date(_year(y), int(a), int(b)))      # month first (en-US)
    for d, month, y in _DAY_MONTH_RE.findall(s):
        found.add(_date(_year(y), _MONTHS[month], int(d)))
    for month, d, y in _MONTH_DAY_RE.findall(s):
        found.add(_date(int(y), _MONTHS[month], int(d)))
    found.discard(None)
    return found  # type: ignore[return-value]


def _bare_number(value: str) -> set[Decimal]:
    """The values of a value that is ONLY a number (with currency, unit or
    sign around it); empty when anything else is in it."""
    s = normalize(value)
    tokens = _NUMBER_RE.findall(s)
    if len(tokens) != 1:
        return set()
    rest = s.replace(tokens[0], " ", 1)
    words = [w for w in re.split(r"[\s/.,:;()]+", rest.strip(_UNIT_SIGNS + " ")) if w]
    if any(w.strip(_UNIT_SIGNS) not in _UNIT_WORDS and w.strip(_UNIT_SIGNS) for w in words):
        return set()
    return number_values(tokens[0])


class GroundingText:
    """The text a model read, prepared once for many lookups."""

    def __init__(self, text: str) -> None:
        self._text = text
        self.squished = squish(text)
        self.numbers = _numbers_in(normalize(text))
        self.dates = dates_in(text)

    @cached_property
    def day_months(self) -> set[tuple[int, int]]:
        """(day, month) of every date printed WITHOUT a year ("15.03."), as a
        bank statement prints its booking lines. Computed on first use only."""
        out: set[tuple[int, int]] = set()
        for d, m in _DAY_MONTH_ONLY_RE.findall(normalize(self._text)):
            day, month = int(d), int(m)
            if 1 <= day <= 31 and 1 <= month <= 12:
                out.add((day, month))
        return out

    @property
    def text(self) -> str:
        """The text as given."""
        return self._text

    @cached_property
    def lines(self) -> tuple[str, ...]:
        """The lines of the text as printed (empty ones included, so an index is
        a line number). Computed on first use only."""
        return tuple(self._text.splitlines())

    @cached_property
    def squished_lines(self) -> tuple[str, ...]:
        """:attr:`lines`, each squished. Computed on first use only."""
        return tuple(squish(line) for line in self.lines)

    @cached_property
    def normalized_lines(self) -> str:
        """:attr:`lines`, each normalized, joined by line breaks (so a position
        still tells its line). Computed on first use only."""
        return "\n".join(normalize(line) for line in self.lines)

    @cached_property
    def words(self) -> tuple[tuple[str, int, int], ...]:
        """(word, start, end) in :attr:`normalized_lines`. Computed on first use only."""
        return tuple((m.group(), m.start(), m.end()) for m in _WORD_RE.finditer(self.normalized_lines))

    @cached_property
    def line_words(self) -> tuple[Counter[str], ...]:
        """The words of each of :attr:`lines`, counted. Computed on first use only."""
        return tuple(Counter(words_in(line)) for line in self.normalized_lines.split("\n"))

    def holds(self, snippet: Any) -> bool:
        """The snippet occurs verbatim (blanks, punctuation, case ignored)."""
        s = squish(snippet)
        return bool(s) and s in self.squished

    def holds_value(self, value: Any) -> bool:
        if isinstance(value, bool) or value is None:
            return False
        if isinstance(value, (int, float, Decimal)):
            return self.holds_number(value)
        if self.holds(value):
            return True
        numbers = _bare_number(str(value))
        if numbers and numbers & self.numbers:
            return True
        in_value = dates_in(value)
        return bool(in_value) and in_value <= self.dates

    def holds_number(self, number: Any) -> bool:
        if isinstance(number, bool) or number is None:
            return False
        try:
            return Decimal(str(number)) in self.numbers
        except InvalidOperation:
            return False

    def holds_excerpt(self, excerpt: Any) -> bool:
        if self.holds(excerpt):
            return True
        text = str(excerpt or "")
        parts = [squish(p) for p in re.split(r"\.\.\.|…|\[\.\.\.\]", text)]
        parts = [p for p in parts if p]
        if len(parts) > 1 and all(p in self.squished for p in parts):
            return True
        whole = squish(text)
        if len(whole) < _LONG_EXCERPT:
            return False
        shingles = [whole[i:i + _SHINGLE] for i in range(0, len(whole) - _SHINGLE + 1, _SHINGLE)]
        hits = sum(1 for sh in shingles if sh in self.squished)
        return hits >= _COVERAGE * len(shingles)


def admit(fact: Any, text: GroundingText, *, reading_value: Decimal | None = None,
          obligation_date: date | None = None, amount: Any = None) -> str | None:
    """None when the fact is grounded, else the content-free reason it is not.

    Grounded = its value, its excerpt, its amount, its obligation date, or (a
    meter reading) the number its normalized form carries occurs in the text."""
    value = getattr(fact, "value", None)
    excerpt = getattr(fact, "excerpt", None)
    if text.holds_value(value) or (excerpt and text.holds_excerpt(excerpt)):
        return None
    if amount is not None and text.holds_number(amount):
        return None
    if reading_value is not None and text.holds_number(reading_value):
        return None
    if obligation_date is not None and obligation_date in text.dates:
        return None
    return REASON_UNGROUNDED if excerpt else REASON_UNGROUNDED_NO_EXCERPT
