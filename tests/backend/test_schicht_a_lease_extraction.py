"""Schicht A with the lease block: prompt, mapping, admission and storage.

The flag ``SCHICHT_A_LEASE_FACTS_ENABLED`` is off by default; off, the prompt
sent to the model and the facts mapped from its answer must be exactly what
they were before the lease block existed. On, the prompt carries the block and
the mapping stores the nine fixed kinds with their normalized form
(services/lease_facts.py), which the read end parses back.

The model is a mock. All names, addresses and values are invented.
"""
from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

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

from services.lease_facts import (
    LEASE_KINDS,
    PART_DATE_UNGROUNDED,
    PART_TEXT_UNGROUNDED,
    UNREAD_NUMBER,
    parse_lease_facts,
)
from services.schicht_a_extractor import SchichtAExtractor, _facts_from_payload, _system_prompt

_PROMPT_FILE = Path(__file__).resolve().parents[2] / "src" / "backend" / "prompts" / "schicht_a_extraction.yaml"
_FLAG = "services.schicht_a_extractor.settings.schicht_a_lease_facts_enabled"
_HEADING = {"de": "Mietvertrag — NUR wenn", "en": "Lease — ONLY if"}
_LANGUAGE_HEADING = {"de": "Sprache des Dokuments:", "en": "Language of the document:"}
_METER_LAST_LINE = {"de": 'die Staende bleiben "zaehlerstand" mit "meter".',
                    "en": 'the readings stay "zaehlerstand" with "meter".'}


@pytest.fixture(autouse=True)
def _prompts_and_model(monkeypatch):
    from services.prompt_manager import prompt_manager
    prompt_manager.reload()
    monkeypatch.setattr("services.schicht_a_extractor.settings.schicht_a_extraction_model", "x")
    monkeypatch.setattr("services.schicht_a_extractor.settings.schicht_a_extraction_num_predict", 0)

    async def _silent_server(_model):
        return None

    monkeypatch.setattr("services.schicht_a_extractor._server_slot_context", _silent_server)
    monkeypatch.setattr("services.schicht_a_extractor._default_progress_source", lambda: None)


def _file_system(lang: str) -> str:
    return yaml.safe_load(_PROMPT_FILE.read_text(encoding="utf-8"))[lang]["system"]


class _Model:
    """Answers each call with the next reply, whole; records the messages."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.messages: list[list[dict]] = []

    async def chat(self, *, model, messages, **kwargs):
        self.messages.append(messages)
        reply = self.replies[len(self.messages) - 1]
        return MagicMock(message=MagicMock(content=json.dumps(reply)))


def _fact(kind, value, category="other", **extra):
    return {"category": category, "kind": kind, "value": value, "excerpt": value, **extra}


LEASE_TEXT = (
    "Mietvertrag über Wohnraum\n"
    "Vermieterin: Erika Beispiel, Musterweg 5, 12345 Beispielstadt\n"
    "Mieter: Max Muster\n"
    "Mietobjekt: Musterweg 5, Wohnung Nr. 3, 2. OG\n"
    "Wohnfläche: 72,5 m²\n"
    "Das Mietverhältnis beginnt am 01.03.2019.\n"
    "Die Wohnung wird von 2 Personen bewohnt.\n"
    "Vorauszahlung Betriebskosten: 150,00 EUR monatlich ab 01.03.2019\n"
    "Umlage: Betriebskosten Nr. 1 bis 3 und 17 nach § 2 BetrKV\n"
    "Heizkosten: 70 % nach Verbrauch\n"
)

LEASE_ANSWER = {"document_language": "de", "facts": [
    _fact("vermieter", "Erika Beispiel", "party"),                         # drift: folded, role implied
    _fact("mietvertrag_partei", "Max Muster", "party", role="mieter"),
    _fact("mietobjekt", "Musterweg 5, Wohnung Nr. 3", unit_label="Nr. 3", floor="2. OG"),
    _fact("wohnflaeche", "72,5 m²", "identifier", area_sqm=72.5, scope="wohnung",
          amount={"value": 72.5, "currency": "EUR"}),                      # a quantity, never money
    _fact("mietbeginn", "01.03.2019", "date", date="2019-03-01"),
    _fact("personenzahl", "2 Personen"),
    _fact("vorauszahlung", "150,00 EUR", "amount", art="betriebskosten", valid_from="2019-03-01",
          amount={"value": 150.0, "currency": "EUR"}),
    _fact("umlage_betriebskosten", "Betriebskosten Nr. 1 bis 3 und 17", scope="liste",
          items=["1-3", 17]),
    _fact("heizkosten_verbrauchsanteil", "70 %", part="heizung"),
    _fact("aussteller", "Erika Beispiel", "party"),
]}


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("lang", ["de", "en"])
class TestPrompt:
    def test_flag_off_the_system_prompt_is_the_file_unchanged(self, lang):
        assert _system_prompt(lang, lease_facts=False, bank_bookings=False) == _file_system(lang)
        assert "mietvertrag_partei" not in _system_prompt(lang, lease_facts=False, bank_bookings=False)

    def test_flag_on_the_block_stands_between_meter_block_and_language(self, lang, monkeypatch):
        monkeypatch.setattr(_FLAG, True)
        system = _system_prompt(lang, lease_facts=True, bank_bookings=False)
        at = system.index(_HEADING[lang])
        assert system.index(_METER_LAST_LINE[lang]) < at < system.index(_LANGUAGE_HEADING[lang])
        # Additive: removing the block gives the file's prompt back, byte for byte.
        block = system[at:system.index(_LANGUAGE_HEADING[lang])]
        assert system.replace(block, "", 1) == _file_system(lang)
        assert block.endswith("\n\n")

    def test_flag_on_every_kind_and_extra_key_is_instructed(self, lang, monkeypatch):
        monkeypatch.setattr(_FLAG, True)
        system = _system_prompt(lang, lease_facts=True, bank_bookings=False)
        block = system[system.index(_HEADING[lang]):system.index(_LANGUAGE_HEADING[lang])]
        for kind in LEASE_KINDS:
            assert f'"{kind}"' in block, kind
        for key in ('"role": "vermieter|mieter"', '"unit_label"', '"floor"', '"area_sqm"',
                    '"scope": "wohnung|nutzflaeche|gesamt"', '"date": "yyyy-mm-dd"',
                    '"art": "betriebskosten|heizkosten|gesamt|pauschale"', '"valid_from": "yyyy-mm-dd"',
                    '"scope": "betrkv_alle|liste|pauschale"', '"items"', '"part": "heizung|warmwasser"'):
            assert key in block, key
        assert "§ 2 BetrKV" in block

    def test_flag_on_the_schema_example_gains_no_lease_entry(self, lang, monkeypatch):
        monkeypatch.setattr(_FLAG, True)
        system = _system_prompt(lang, lease_facts=True, bank_bookings=False)
        schema = system[system.index(_LANGUAGE_HEADING[lang]):]
        assert not any(kind in schema for kind in LEASE_KINDS)

    def test_prompt_length_for_the_window_size_follows_the_flag(self, lang, monkeypatch):
        off = SchichtAExtractor._prompt_chars(lang, lease_facts=False, bank_bookings=False)
        monkeypatch.setattr(_FLAG, True)
        on = SchichtAExtractor._prompt_chars(lang, lease_facts=True, bank_bookings=False)
        assert on - off == len(_system_prompt(lang, lease_facts=True, bank_bookings=False)) - len(_file_system(lang)) > 0


@pytest.mark.unit
def test_block_is_conditional_and_names_the_variants_it_forbids(monkeypatch):
    monkeypatch.setattr(_FLAG, True)
    system = _system_prompt("de", lease_facts=True, bank_bookings=False)
    assert "NUR wenn das Dokument SELBST ein Mietvertrag oder ein Nachtrag dazu ist" in system
    assert "Nebenkostenabrechnung" in system and "ist KEIN" in system
    assert "je PERSON ein eigener Fakt" in system and "KEINE Anschrift" in system
    assert 'Verpaechter = "vermieter", Paechter = "mieter"' in system
    assert "nichts berechnen" in system
    assert "KEINE Varianten wie mietbeginn_datum, vermieter, betriebskostenvorauszahlung" in system


@pytest.mark.unit
def test_a_prompt_file_without_the_anchor_gets_the_block_at_its_end(monkeypatch):
    from services.prompt_manager import prompt_manager
    original = prompt_manager.get

    def no_anchor(file, key, default="", lang=None, **kwargs):
        if key == "lease_block_before":
            return "a line no prompt holds"
        return original(file, key, default=default, lang=lang, **kwargs)

    monkeypatch.setattr(_FLAG, True)
    monkeypatch.setattr(prompt_manager, "get", no_anchor)
    system = _system_prompt("de", lease_facts=True, bank_bookings=False)
    assert system.startswith(_file_system("de").rstrip("\n"))
    assert system.rstrip("\n").endswith("betriebskostenvorauszahlung.")


@pytest.mark.unit
def test_a_prompt_file_without_the_block_sends_the_prompt_unchanged(monkeypatch):
    from services.prompt_manager import prompt_manager
    original = prompt_manager.get

    def no_block(file, key, default="", lang=None, **kwargs):
        if key == "lease_block":
            return default
        return original(file, key, default=default, lang=lang, **kwargs)

    monkeypatch.setattr(_FLAG, True)
    monkeypatch.setattr(prompt_manager, "get", no_block)
    assert _system_prompt("de", lease_facts=True, bank_bookings=False) == _file_system("de")


# ---------------------------------------------------------------------------
# Mapping
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestMapping:
    def test_flag_off_lease_labels_stay_free_labels_exactly_as_before(self):
        facts = _facts_from_payload(LEASE_ANSWER)
        by_kind = {f.kind: f for f in facts}
        assert "vermieter" in by_kind and "mietvertrag_partei" in by_kind
        # Before the lease block: a universal fact carries no normalized form,
        # an identifier its whitespace-collapsed value, an amount whatever the label.
        assert all(f.normalized_value is None for f in facts if f.category == "universal")
        assert by_kind["wohnflaeche"].category == "identifier"
        assert by_kind["wohnflaeche"].normalized_value == "72,5m²"
        assert by_kind["wohnflaeche"].amount_value is not None

    def test_flag_on_fixed_kinds_with_their_normalized_form(self, monkeypatch):
        monkeypatch.setattr(_FLAG, True)
        stats: dict[str, int] = {}
        facts = _facts_from_payload(LEASE_ANSWER, stats=stats, lease_facts=True)
        assert [(f.kind, f.normalized_value) for f in facts] == [
            ("mietvertrag_partei", "role=vermieter"),
            ("mietvertrag_partei", "role=mieter"),
            ("mietobjekt", "unit_label=Nr. 3;floor=2. OG"),
            ("wohnflaeche", "area_sqm=72.5;scope=wohnung"),
            ("mietbeginn", "date=2019-03-01"),
            ("personenzahl", "persons=2"),
            ("vorauszahlung", "amount=150.00;art=betriebskosten;valid_from=2019-03-01"),
            ("umlage_betriebskosten", "scope=liste;items=1,2,3,17"),
            ("heizkosten_verbrauchsanteil", "percent=70;part=heizung"),
            ("aussteller", None),
        ]
        lease = [f for f in facts if f.kind in LEASE_KINDS]
        assert all(f.category == "universal" for f in lease)       # whatever the model's category
        area = next(f for f in facts if f.kind == "wohnflaeche")
        prepayment = next(f for f in facts if f.kind == "vorauszahlung")
        assert area.amount_value is None and stats["amount_dropped_quantity"] == 1
        assert prepayment.amount_value == Decimal("150") and prepayment.amount_currency == "EUR"
        assert stats["lease_folded_mietvertrag_partei"] == 1

    def test_flag_on_unreadable_parts_are_counted_by_reason(self, monkeypatch):
        monkeypatch.setattr(_FLAG, True)
        stats: dict[str, int] = {}
        facts = _facts_from_payload({"facts": [_fact("personenzahl", "2 Erwachsene, 1 Kind")]}, stats=stats,
                                    lease_facts=True)
        assert facts[0].kind == "personenzahl" and facts[0].normalized_value is None
        assert stats == {f"lease_unread_{UNREAD_NUMBER}": 1}

    def test_flag_on_a_meter_label_is_never_folded_as_a_lease_label(self, monkeypatch):
        monkeypatch.setattr(_FLAG, True)
        facts = _facts_from_payload({"document_language": "de",
                                     "facts": [_fact("zaehlerstand_neu", "4711", meter="Z-1")]},
                                    lease_facts=True)
        assert facts[0].kind == "zaehlerstand"


# ---------------------------------------------------------------------------
# The extractor end to end (mock model)
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
class TestExtractor:
    async def test_flag_off_the_model_is_sent_the_file_prompt(self):
        model = _Model([LEASE_ANSWER])
        await SchichtAExtractor(llm_client=model).extract(LEASE_TEXT, lang="de")
        assert model.messages[0][0]["content"] == _file_system("de")

    async def test_flag_on_the_model_is_sent_the_block_and_facts_come_back_grounded(self, monkeypatch):
        monkeypatch.setattr(_FLAG, True)
        answer = json.loads(json.dumps(LEASE_ANSWER))
        answer["facts"].append(_fact("mietobjekt", "Musterweg 5", unit_label="Nr. 9", floor="2. OG"))
        answer["facts"].append(_fact("mietende", "Musterweg 5", date="2025-12-31"))
        model = _Model([answer])
        extractor = SchichtAExtractor(llm_client=model)
        result = await extractor.extract(LEASE_TEXT, lang="de")
        assert _HEADING["de"] in model.messages[0][0]["content"]
        got = [(f.kind, f.normalized_value) for f in result.facts if f.kind in LEASE_KINDS]
        assert ("mietobjekt", "unit_label=Nr. 3;floor=2. OG") in got
        assert ("mietobjekt", "floor=2. OG") in got                  # phantom flat number dropped
        assert ("mietende", None) in got                             # a date the text never prints
        run = extractor.last_run
        assert run.lease_parts_dropped == {PART_TEXT_UNGROUNDED: 1, PART_DATE_UNGROUNDED: 1}
        assert run.lease_folded == {"mietvertrag_partei": 1}
        assert run.lease_unread == {}

    async def test_flag_on_unreadable_part_is_reported_on_the_run(self, monkeypatch):
        monkeypatch.setattr(_FLAG, True)
        model = _Model([{"facts": [_fact("personenzahl", "2 Personen bewohnt 01.03.2019")]}])
        extractor = SchichtAExtractor(llm_client=model)
        await extractor.extract(LEASE_TEXT, lang="de")
        assert extractor.last_run.lease_unread == {UNREAD_NUMBER: 1}

    async def test_flag_off_the_run_reports_no_lease_counters(self):
        model = _Model([LEASE_ANSWER])
        extractor = SchichtAExtractor(llm_client=model)
        await extractor.extract(LEASE_TEXT, lang="de")
        run = extractor.last_run
        assert run.lease_folded == {} and run.lease_unread == {} and run.lease_parts_dropped == {}


# ---------------------------------------------------------------------------
# Stored and read back (real Postgres)
# ---------------------------------------------------------------------------


@pytest.mark.database
@pytest.mark.asyncio
async def test_the_ingest_hook_stores_lease_facts_the_read_end_parses(monkeypatch, db_session):
    """Real hook, real extractor, mock model: the facts land in document_facts
    and come back through the circle-filtered read with the owner as asker."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from models.database import ATOM_TYPE_KB_DOCUMENT, Document, Role, User
    from services.atom_service import AtomService
    from services.document_fact_retrieval import DocumentFactRetrieval
    from services.schicht_a_extractor import schicht_a_post_document_ingest_hook

    maker = async_sessionmaker(db_session.bind, class_=AsyncSession, expire_on_commit=False)
    async with maker() as db:
        db.add(Role(id=1, name="member", permissions=[]))
        await db.flush()
        db.add(User(id=1, username="owner", password_hash="x", role_id=1))
        await db.flush()
        svc = AtomService(db)
        atom = await svc.create_with_source(atom_type=ATOM_TYPE_KB_DOCUMENT, owner_user_id=1, tier=0)
        doc = Document(filename="vertrag.pdf", file_path="/x/vertrag.pdf", file_type="pdf",
                       status="completed", atom_id=atom, circle_tier=0)
        db.add(doc)
        await db.flush()
        await svc.finalize_source_id(atom, doc.id)
        await db.commit()
        doc_id = doc.id

    model = _Model([LEASE_ANSWER])
    monkeypatch.setattr("services.database.AsyncSessionLocal", maker, raising=False)
    monkeypatch.setattr("services.schicht_a_extractor.get_default_client", lambda: model)
    monkeypatch.setattr("services.schicht_a_extractor.generate_document_title", AsyncMock(return_value=None))
    monkeypatch.setattr("services.schicht_a_extractor.settings.schicht_a_extraction_enabled", True)
    monkeypatch.setattr(_FLAG, True)

    await schicht_a_post_document_ingest_hook(
        chunks=["x"], document_id=doc_id, user_id=1, field_text=LEASE_TEXT, lang="de")
    assert len(model.messages) == 1                     # the extraction really ran

    async with maker() as db:
        rows = await DocumentFactRetrieval(db).facts_for_document(doc_id, asker_id=1)
    lease = parse_lease_facts(rows)
    assert sorted((p.name, p.role) for p in lease.parties) == [
        ("Erika Beispiel", "vermieter"), ("Max Muster", "mieter")]
    assert [(o.unit_label, o.floor) for o in lease.objects] == [("Nr. 3", "2. OG")]
    assert [str(a.area_sqm) for a in lease.areas] == ["72.5"]
    assert [s.value.isoformat() for s in lease.starts] == ["2019-03-01"] and lease.ends == []
    assert [p.persons for p in lease.persons] == [2]
    assert [(str(p.amount), p.art, p.valid_from.isoformat()) for p in lease.prepayments] == [
        ("150.00", "betriebskosten", "2019-03-01")]
    assert [(a.scope, a.items) for a in lease.allocations] == [("liste", (1, 2, 3, 17))]
    assert [(str(h.percent), h.part) for h in lease.heating_shares] == [("70", "heizung")]
    assert lease.skipped == 0
    assert any(r["kind"] == "aussteller" for r in rows)  # the open facts are stored as before
