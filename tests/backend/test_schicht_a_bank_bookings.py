"""The bank-statement block of Schicht A (#1848): prompt, mapping, grounding, storage.

`SCHICHT_A_BANK_TRANSACTIONS_ENABLED` appends a block to the extraction prompt
that asks, only for a bank statement, for ONE `buchung` fact per booking. Off,
the prompt the model receives and the mapping of its answer are byte-identical
to before -- proven here on what the extractor really SENDS and RETURNS, not on
the YAML. On, every booking of every page becomes a fact with a linkable
normalized form (no count cap), and the parts the text does not hold are dropped.

The model is a mock; all names, banks and amounts are invented.
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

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

from services.bank_facts import (
    BOOKING_KIND,
    PART_AMOUNT_UNGROUNDED,
    PART_COUNTERPARTY_UNGROUNDED,
    SIGN_MODEL,
    SIGN_PRINTED,
    parse_bank_facts,
    parse_normalized_booking,
)
from services.schicht_a_extractor import SchichtAExtractor, _facts_from_payload, _system_prompt

_FLAG = "services.schicht_a_extractor.settings.schicht_a_bank_transactions_enabled"

STATEMENT = """Beispielbank eG — Kontoauszug Nr. 3/2024
Zeitraum 01.03.2024 bis 31.03.2024
01.03.  01.03.  Gutschrift Erika Beispiel Miete Maerz Whg 2 OG   850,00 H
04.03.  04.03.  Lastschrift Stadtwerke Musterstadt Abschlag      120,50 S
15.03.  16.03.  Dauerauftrag Max Muster Nebenkosten              95,00
"""

ANSWER = {
    "facts": [
        {"category": "party", "kind": "aussteller", "value": "Beispielbank eG", "excerpt": "Beispielbank eG"},
        {"category": "amount", "kind": "buchung", "value": "850,00 H",
         "amount": {"value": 850.0, "currency": "EUR"}, "booking_date": "2024-03-01",
         "value_date": "2024-03-01", "counterparty": "Erika Beispiel",
         "purpose": "Miete Maerz Whg 2 OG", "excerpt": "01.03. 01.03. Gutschrift Erika Beispiel"},
        {"category": "identifier", "kind": "buchung_2", "value": "120,50 S",
         "amount": {"value": 120.5, "currency": "EUR"}, "booking_date": "2024-03-04",
         "counterparty": "Erfundene Energie AG", "excerpt": "Lastschrift Stadtwerke Musterstadt"},
        {"category": "amount", "kind": "kontobewegung", "value": "95,00",
         "amount": {"value": -95.0, "currency": "EUR"}, "booking_date": "15.03.2024",
         "value_date": "2024-03-16", "counterparty": "Max Muster", "excerpt": "Dauerauftrag Max Muster"},
        {"category": "amount", "kind": "buchung", "value": "777,77 S",
         "amount": {"value": -777.77, "currency": "EUR"}, "excerpt": "Dauerauftrag Max Muster Nebenkosten"},
    ],
    "document_language": "de",
}


class _Model:
    """Answers each call from ``reply(system, user)``; records both messages."""

    def __init__(self, reply):
        self.reply = reply
        self.systems: list[str] = []
        self.users: list[str] = []

    async def chat(self, *, model, messages, stream=False, **kwargs):
        await asyncio.sleep(0)
        self.systems.append(messages[0]["content"])
        self.users.append(messages[1]["content"])
        content = json.dumps(self.reply(messages[0]["content"], messages[1]["content"]))
        return MagicMock(message=MagicMock(content=content))


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    from services.prompt_manager import prompt_manager

    prompt_manager.reload()
    monkeypatch.setattr("services.schicht_a_extractor.settings.schicht_a_extraction_model", "x")
    monkeypatch.setattr("services.schicht_a_extractor.settings.schicht_a_extraction_num_predict", 0)

    async def _silent_server(_model):
        return None

    monkeypatch.setattr("services.schicht_a_extractor._server_slot_context", _silent_server)
    monkeypatch.setattr("services.schicht_a_extractor._default_progress_source", lambda: None)


def _raw_system(lang: str) -> str:
    from services.prompt_manager import prompt_manager
    return prompt_manager.get("schicht_a_extraction", "system", lang=lang)


def _block(lang: str) -> str:
    from services.prompt_manager import prompt_manager
    return prompt_manager.get("schicht_a_extraction", "bank_block", lang=lang)


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("lang", ["de", "en"])
class TestPrompt:
    def test_flag_off_the_prompt_is_the_system_key_byte_for_byte(self, lang, monkeypatch):
        monkeypatch.setattr(_FLAG, False)
        assert _system_prompt(lang, bank_bookings=False, lease_facts=False) == _raw_system(lang)
        assert '"buchung"' not in _system_prompt(lang, bank_bookings=False, lease_facts=False)

    async def test_flag_off_the_model_receives_exactly_the_old_prompt(self, lang, monkeypatch):
        monkeypatch.setattr(_FLAG, False)
        model = _Model(lambda _s, _u: {"facts": []})
        await SchichtAExtractor(llm_client=model).extract(STATEMENT, lang=lang)
        assert model.systems == [_raw_system(lang)]

    async def test_flag_on_the_block_stands_before_the_language_section_and_is_sent(self, lang, monkeypatch):
        monkeypatch.setattr(_FLAG, True)
        raw = _raw_system(lang)
        anchor = {"de": "Sprache des Dokuments:", "en": "Language of the document:"}[lang]
        at = raw.index(anchor)
        expected = raw[:at] + _block(lang).rstrip("\n") + "\n\n" + raw[at:]
        assert _system_prompt(lang, bank_bookings=True, lease_facts=False) == expected
        schema = {"de": "JSON-Schema:", "en": "JSON schema:"}[lang]
        assert expected.index(_block(lang)[:40]) < expected.index(anchor) < expected.index(schema)
        model = _Model(lambda _s, _u: {"facts": []})
        await SchichtAExtractor(llm_client=model).extract(STATEMENT, lang=lang)
        assert model.systems == [expected]

    def test_window_size_accounts_for_the_block(self, lang, monkeypatch):
        monkeypatch.setattr(_FLAG, False)
        off = SchichtAExtractor._prompt_chars(lang, bank_bookings=False, lease_facts=False)
        monkeypatch.setattr(_FLAG, True)
        on = SchichtAExtractor._prompt_chars(lang, bank_bookings=True, lease_facts=False)
        assert on - off == len(_system_prompt(lang, bank_bookings=True, lease_facts=False)) - len(_raw_system(lang)) > 0

    def test_the_block_names_the_fixed_kind_every_key_and_the_condition(self, lang):
        block = _block(lang)
        assert '"kind": "buchung"' in block
        for key in ('"booking_date"', '"value_date"', '"counterparty"', '"purpose"', '"amount"',
                    '"excerpt"'):
            assert key in block, key
        assert ("NUR wenn das Dokument ein Kontoauszug" in block if lang == "de"
                else "ONLY if the document is a bank statement" in block)
        assert "IBAN" in block       # tells the model NOT to give the other party's IBAN

    def test_the_block_states_the_column_sign_and_does_not_contradict_itself_on_dates(self, lang):
        """Measured on qwen3.6 (2026-12-21): Haben-column credits read as debits,
        and "EXACTLY AS PRINTED" next to "as yyyy-mm-dd" made the model copy
        02/04/2024 verbatim. The block names the column rule and the conversion."""
        block = _block(lang)
        if lang == "de":
            assert "Haben-Spalte POSITIV" in block and "Soll-Spalte NEGATIV" in block
            assert "GENAU WIE GEDRUCKT" not in block and "VOLLSTAENDIG" in block
        else:
            assert "credit column is POSITIVE" in block and "debit column NEGATIVE" in block
            assert "EXACTLY AS PRINTED" not in block and "02/04/2024 is 2024-04-02" in block

    def test_the_json_schema_example_carries_no_booking(self, lang):
        """An example in the schema is what a small model copies into every
        document; the booking shape lives in the conditional block only."""
        assert "buchung" not in _raw_system(lang)

    def test_a_missing_block_leaves_the_prompt_alone(self, lang, monkeypatch):
        from services.prompt_manager import prompt_manager

        monkeypatch.setattr(_FLAG, True)
        original = prompt_manager.get

        def without_block(file, key, default="", lang=None, **kw):
            if key == "bank_block":
                return default
            return original(file, key, default=default, lang=lang, **kw)

        monkeypatch.setattr(prompt_manager, "get", without_block)
        assert _system_prompt(lang, bank_bookings=True, lease_facts=False) == _raw_system(lang)


# ---------------------------------------------------------------------------
# Mapping
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestMapping:
    def test_flag_off_bookings_take_the_generic_path_unchanged(self):
        facts = _facts_from_payload(ANSWER)
        assert _facts_from_payload(ANSWER, bank_bookings=False) == facts
        by_value = {f.value: f for f in facts}
        assert by_value["850,00 H"].kind == "buchung"
        assert by_value["850,00 H"].normalized_value is None
        assert by_value["850,00 H"].amount_value == Decimal("850.0")
        # The model's labels and categories stand as before ...
        assert by_value["120,50 S"].kind == "buchung_2"
        assert by_value["120,50 S"].category == "identifier"
        assert by_value["120,50 S"].normalized_value == "120,50S"
        assert by_value["95,00"].kind == "kontobewegung"
        # ... and the model's unsigned number stays the amount.
        assert by_value["120,50 S"].amount_value == Decimal("120.5")

    def test_flag_on_bookings_carry_the_convention(self):
        stats: dict[str, int] = {}
        facts = _facts_from_payload(ANSWER, bank_bookings=True, stats=stats)
        bookings = [f for f in facts if f.kind == BOOKING_KIND]
        assert len(bookings) == 4
        assert all(f.category == "universal" for f in bookings)
        first, second, third, fourth = bookings
        assert parse_normalized_booking(first.normalized_value) == {
            "amount": Decimal("850.00"), "sign": SIGN_PRINTED, "currency": "EUR",
            "booking_date": date(2024, 3, 1), "value_date": date(2024, 3, 1),
            "counterparty": "Erika Beispiel", "purpose": "Miete Maerz Whg 2 OG"}
        # The print's S wins over the model's unsigned number; amount_value is signed.
        assert second.amount_value == Decimal("-120.50")
        assert parse_normalized_booking(second.normalized_value)["sign"] == SIGN_PRINTED
        # No sign printed: the model's signed number decides; dd.mm.yyyy is read.
        assert third.amount_value == Decimal("-95.00")
        parsed = parse_normalized_booking(third.normalized_value)
        assert parsed["sign"] == SIGN_MODEL and parsed["booking_date"] == date(2024, 3, 15)
        assert fourth.amount_value == Decimal("-777.77")
        assert stats == {"booking_folded_numbered": 1, "booking_folded_synonym": 1,
                         "booking_note_sign_model_disagreed": 1}

    def test_flag_on_a_positive_model_number_is_a_credit(self):
        """A statement with separate debit/credit columns prints no sign: the
        model's number decides, and the form says so (`sign: model`)."""
        facts = _facts_from_payload({"facts": [
            {"category": "amount", "kind": "buchung", "value": "120,50",
             "amount": {"value": 120.5, "currency": "EUR"}, "excerpt": "x"},
        ]}, bank_bookings=True, document_language="de")
        assert parse_normalized_booking(facts[0].normalized_value) == {
            "amount": Decimal("120.50"), "sign": SIGN_MODEL, "currency": "EUR"}
        assert facts[0].amount_value == Decimal("120.50")

    def test_flag_on_an_unreadable_booking_stores_no_model_amount_and_is_counted(self):
        """A booking the convention cannot read keeps its printed value, but not
        the model's number: an amount_value nobody read from the print would be
        summed like a real one."""
        stats: dict[str, int] = {}
        facts = _facts_from_payload({"facts": [
            {"category": "amount", "kind": "buchung", "value": "siehe Anlage",
             "amount": {"value": -12.5, "currency": "EUR"}, "excerpt": "x"},
            {"category": "amount", "kind": "buchung", "value": "120,50", "excerpt": "x"},
            {"category": "amount", "kind": "buchung", "value": "120,50 S",
             "amount": {"value": 120.5, "currency": "EUR"}, "excerpt": "x"},
        ]}, bank_bookings=True, stats=stats, document_language="de")
        assert [f.normalized_value is None for f in facts] == [True, True, False]
        assert [f.amount_value for f in facts] == [None, None, Decimal("-120.50")]
        assert stats == {"booking_malformed_no_digit": 1, "booking_sign_unknown": 1,
                         "booking_note_sign_model_disagreed": 1}

    def test_other_kinds_are_untouched_by_the_flag(self):
        payload = {"facts": [ANSWER["facts"][0],
                             {"category": "other", "kind": "zaehlerstand", "value": "4567",
                              "excerpt": "4567"}]}
        assert _facts_from_payload(payload, bank_bookings=True) == _facts_from_payload(payload)


# ---------------------------------------------------------------------------
# The extractor: grounding, counts, no cap
# ---------------------------------------------------------------------------


def _booking_answer(_system, user):
    return ANSWER if "Kontoauszug" in user else {"facts": []}


@pytest.mark.unit
@pytest.mark.asyncio
class TestExtract:
    async def test_flag_on_grounding_drops_what_the_text_does_not_hold(self, monkeypatch):
        monkeypatch.setattr(_FLAG, True)
        extractor = SchichtAExtractor(llm_client=_Model(_booking_answer))
        result = await extractor.extract(STATEMENT, lang="de")
        run = extractor.last_run
        bookings = [f for f in result.facts if f.kind == BOOKING_KIND]
        # The invented 777,77 booking is admitted by its excerpt (a real line),
        # but that line does not print its amount: no form, and no invented
        # amount stored either.
        assert len(bookings) == 4
        assert [f.normalized_value is not None for f in bookings] == [True, True, True, False]
        assert bookings[3].amount_value is None
        assert Decimal("-777.77") not in {f.amount_value for f in result.facts}
        second = parse_normalized_booking(bookings[1].normalized_value)
        assert "counterparty" not in second              # "Erfundene Energie AG" is not printed
        assert run.bank_bookings is True and run.bookings == 3
        assert run.booking_parts_dropped == {PART_COUNTERPARTY_UNGROUNDED: 1, PART_AMOUNT_UNGROUNDED: 1}
        assert run.booking_kind_folded == {"numbered": 1, "synonym": 1}
        assert run.booking_notes == {"sign_model_disagreed": 1}
        assert run.unreadable_bookings == {}

    async def test_flag_off_nothing_changes_and_nothing_is_counted(self, monkeypatch):
        monkeypatch.setattr(_FLAG, False)
        extractor = SchichtAExtractor(llm_client=_Model(_booking_answer))
        result = await extractor.extract(STATEMENT, lang="de")
        run = extractor.last_run
        assert run.bank_bookings is False and run.bookings == 0 and run.booking_parts_dropped == {}
        kinds = sorted(f.kind for f in result.facts if f.source == "llm")
        assert kinds == ["aussteller", "buchung", "buchung", "buchung_2", "kontobewegung"]
        assert all(f.normalized_value is None for f in result.facts if f.kind == "buchung")

    async def test_unreadable_bookings_are_counted_by_reason(self, monkeypatch):
        monkeypatch.setattr(_FLAG, True)
        answer = {"facts": [
            {"category": "amount", "kind": "buchung", "value": "120,50", "excerpt": "Lastschrift Stadtwerke"},
            {"category": "amount", "kind": "buchung", "value": "-120,50 H",
             "excerpt": "Lastschrift Stadtwerke Musterstadt Abschlag"},
        ], "document_language": "de"}
        extractor = SchichtAExtractor(llm_client=_Model(lambda _s, _u: answer))
        await extractor.extract(STATEMENT, lang="de")
        assert extractor.last_run.unreadable_bookings == {"sign_unknown": 1, "sign_contradiction": 1}
        assert extractor.last_run.bookings == 0

    async def test_an_amount_printed_only_on_another_line_is_no_amount_of_this_booking(self, monkeypatch):
        """The amount the model gives stands in the text, but on ANOTHER booking's
        line: the fact stays (its value is printed), but it carries neither a form
        nor an amount -- a phantom booking would be summed."""
        monkeypatch.setattr(_FLAG, True)
        answer = {"facts": [
            {"category": "amount", "kind": "buchung", "value": "120,50 S",
             "amount": {"value": -120.5, "currency": "EUR"}, "booking_date": "2024-03-01",
             "excerpt": "01.03.  01.03.  Gutschrift Erika Beispiel Miete Maerz Whg 2 OG   850,00 H"},
        ], "document_language": "de"}
        extractor = SchichtAExtractor(llm_client=_Model(lambda _s, _u: answer))
        result = await extractor.extract(STATEMENT, lang="de")
        booking = next(f for f in result.facts if f.kind == BOOKING_KIND)
        assert booking.normalized_value is None and booking.amount_value is None
        assert extractor.last_run.booking_parts_dropped == {PART_AMOUNT_UNGROUNDED: 1}

    async def test_parts_from_other_lines_never_join_a_booking(self, monkeypatch):
        """The amount and the excerpt are the 01.03. line; counterparty, purpose
        and date belong to the 04.03. line. Each is in the text -- but not in
        THIS booking's line, so each is dropped instead of forming a phantom."""
        monkeypatch.setattr(_FLAG, True)
        answer = {"facts": [
            {"category": "amount", "kind": "buchung", "value": "850,00 H",
             "amount": {"value": 850.0, "currency": "EUR"}, "booking_date": "2024-03-04",
             "counterparty": "Stadtwerke Musterstadt", "purpose": "Abschlag",
             "excerpt": "01.03.  01.03.  Gutschrift Erika Beispiel Miete Maerz Whg 2 OG   850,00 H"},
        ], "document_language": "de"}
        extractor = SchichtAExtractor(llm_client=_Model(lambda _s, _u: answer))
        result = await extractor.extract(STATEMENT, lang="de")
        booking = next(f for f in result.facts if f.kind == BOOKING_KIND)
        assert parse_normalized_booking(booking.normalized_value) == {
            "amount": Decimal("850.00"), "sign": SIGN_PRINTED, "currency": "EUR"}
        assert booking.amount_value == Decimal("850.00")
        assert set(extractor.last_run.booking_parts_dropped) == {
            "booking_date_ungrounded", "counterparty_ungrounded", "purpose_ungrounded"}

    async def test_a_year_less_date_takes_the_year_of_the_statement_period(self, monkeypatch):
        """Negative control across the turn of the year: a statement from
        15.12.2024 to 14.01.2025 prints `30.12.` and `02.01.`. The model's year
        does not decide (it said 2025 for both); the period holds 30.12. only in
        2024 and 02.01. only in 2025."""
        monkeypatch.setattr(_FLAG, True)
        text = ("Beispielbank eG Kontoauszug 1/2025\n"
                "Zeitraum 15.12.2024 bis 14.01.2025\n"
                "30.12.  02.01.  Gutschrift Erika Beispiel Miete Januar   850,00 H\n")
        answer = {"facts": [
            {"category": "amount", "kind": "buchung", "value": "850,00 H",
             "amount": {"value": 850.0, "currency": "EUR"},
             "booking_date": "2025-12-30", "value_date": "2025-01-02",
             "excerpt": "30.12.  02.01.  Gutschrift Erika Beispiel Miete Januar   850,00 H"},
        ], "document_language": "de"}
        extractor = SchichtAExtractor(llm_client=_Model(lambda _s, _u: answer))
        result = await extractor.extract(text, lang="de")
        booking = next(f for f in result.facts if f.kind == BOOKING_KIND)
        parsed = parse_normalized_booking(booking.normalized_value)
        assert parsed["booking_date"] == date(2024, 12, 30)
        assert parsed["value_date"] == date(2025, 1, 2)

    async def test_a_carry_over_outside_the_period_gets_no_date(self, monkeypatch):
        """A January statement prints a `30.12.` carry-over: the period
        (01.01.2025 to 31.01.2025) holds no 30.12., so the year is not guessed --
        the booking keeps no booking date (the year-less print as answered)."""
        monkeypatch.setattr(_FLAG, True)
        text = ("Beispielbank eG Kontoauszug 1/2025\n"
                "Zeitraum 01.01.2025 bis 31.01.2025\n"
                "30.12.  02.01.  Gutschrift Erika Beispiel Miete Januar   850,00 H\n")
        answer = {"facts": [
            {"category": "amount", "kind": "buchung", "value": "850,00 H",
             "amount": {"value": 850.0, "currency": "EUR"},
             "booking_date": "30.12.", "value_date": "02.01.",
             "excerpt": "30.12.  02.01.  Gutschrift Erika Beispiel Miete Januar   850,00 H"},
        ], "document_language": "de"}
        extractor = SchichtAExtractor(llm_client=_Model(lambda _s, _u: answer))
        result = await extractor.extract(text, lang="de")
        booking = next(f for f in result.facts if f.kind == BOOKING_KIND)
        parsed = parse_normalized_booking(booking.normalized_value)
        assert "booking_date" not in parsed
        assert parsed["value_date"] == date(2025, 1, 2)
        assert extractor.last_run.booking_parts_dropped == {"booking_date_year_unresolved": 1}

    async def test_no_cap_every_booking_of_every_page_is_kept(self, monkeypatch):
        """Three pages of 120 bookings each: one call per page, 360 facts."""
        monkeypatch.setattr(_FLAG, True)
        pages, n = [], 0
        for page in range(3):
            lines = [f"Beispielbank eG Kontoauszug 4/2024 Seite {page + 1}"]
            if page == 0:
                lines.append("Zeitraum 01.04.2024 bis 30.04.2024")
            for _ in range(120):
                n += 1
                day = 1 + n % 28
                lines.append(f"{day:02d}.04. Gutschrift Mieter {n:04d} Miete {n},{n % 100:02d} H")
            pages.append("\n".join(lines))

        def per_page(_system, user):
            facts = []
            for line in user.splitlines():
                if "Gutschrift Mieter" in line:
                    printed = line.rsplit("Miete ", 1)[1]
                    day = line[:2]
                    facts.append({"category": "amount", "kind": "buchung", "value": printed,
                                  "booking_date": f"2024-04-{day}",
                                  "counterparty": line.split("Gutschrift ", 1)[1].split(" Miete")[0],
                                  "excerpt": line})
            return {"facts": facts, "document_language": "de"}

        model = _Model(per_page)
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract("\n\n".join(pages), lang="de", pages=pages)
        rows = [{"id": i, "document_id": 1, "kind": f.kind, "value": f.value,
                 "normalized_value": f.normalized_value, "excerpt": f.excerpt}
                for i, f in enumerate(result.facts)]
        parsed = parse_bank_facts(rows)
        assert len(model.users) == 3
        assert len(parsed.bookings) == 360 and parsed.skipped == 0
        assert extractor.last_run.bookings == 360
        assert all(b.booking_date is not None and b.counterparty for b in parsed.bookings)
        assert sum(b.amount for b in parsed.bookings) > 0


# ---------------------------------------------------------------------------
# Storage on real Postgres: the hook stores the fixed kind, the read end reads it
# ---------------------------------------------------------------------------


@pytest.fixture
async def bank_engine(monkeypatch, db_session):
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from models.database import Role, User

    engine = db_session.bind
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as db:
        db.add(Role(id=1, name="member", permissions=[]))
        await db.flush()
        db.add(User(id=1, username="vermieterin", password_hash="x", role_id=1))
        db.add(User(id=2, username="nachbar", password_hash="x", role_id=1))
        await db.commit()
    monkeypatch.setattr("services.database.AsyncSessionLocal", maker, raising=False)
    yield maker


async def _seed_document(maker) -> int:
    from models.database import ATOM_TYPE_KB_DOCUMENT, Document
    from services.atom_service import AtomService

    async with maker() as db:
        svc = AtomService(db)
        atom = await svc.create_with_source(atom_type=ATOM_TYPE_KB_DOCUMENT, owner_user_id=1, tier=0)
        doc = Document(filename="auszug.pdf", file_path="/x/auszug.pdf", file_type="pdf",
                       status="completed", atom_id=atom, circle_tier=0)
        db.add(doc)
        await db.flush()
        await svc.finalize_source_id(atom, doc.id)
        await db.commit()
        return doc.id


@pytest.mark.database
@pytest.mark.asyncio
class TestStored:
    async def test_hook_stores_bookings_and_the_owner_reads_them_back(self, bank_engine, monkeypatch):
        from services.document_fact_retrieval import DocumentFactRetrieval
        from services.schicht_a_extractor import schicht_a_post_document_ingest_hook

        maker = bank_engine
        monkeypatch.setattr(_FLAG, True)
        monkeypatch.setattr("services.schicht_a_extractor.settings.schicht_a_extraction_enabled", True)
        # Auth on, as on both instances: the read end applies the circle filter.
        monkeypatch.setattr("services.document_fact_retrieval.settings.auth_enabled", True)
        model = _Model(_booking_answer)
        monkeypatch.setattr("services.schicht_a_extractor.get_default_client", lambda: model)
        monkeypatch.setattr("services.schicht_a_extractor.generate_document_title",
                            AsyncMock(return_value=None))
        doc_id = await _seed_document(maker)

        await schicht_a_post_document_ingest_hook(
            chunks=["x"], document_id=doc_id, user_id=1, field_text=STATEMENT)
        assert model.systems, "the extractor really called the model"

        async with maker() as db:
            owner_facts = await DocumentFactRetrieval(db).facts_for_document(doc_id, asker_id=1)
            other_facts = await DocumentFactRetrieval(db).facts_for_document(doc_id, asker_id=2)
        parsed = parse_bank_facts(owner_facts)
        assert sorted(b.amount for b in parsed.bookings) == [
            Decimal("-120.50"), Decimal("-95.00"), Decimal("850.00")]
        assert parsed.skipped == 1                       # the 777,77 one, stored without a form
        stored = {f["value"]: f for f in owner_facts if f["kind"] == BOOKING_KIND}
        assert stored["777,77 S"]["amount_value"] is None  # the 777,77 one: no model amount
        assert Decimal(str(stored["120,50 S"]["amount_value"])) == Decimal("-120.50")
        assert all(b.fact_id is not None for b in parsed.bookings)
        # A private statement: another household member reads no booking.
        assert parse_bank_facts(other_facts).bookings == []
