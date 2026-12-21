"""The two conditional prompt blocks of Schicht A together (#1847 lease, #1848 bank).

Both blocks are switched by their own flag and inserted by ONE function,
``_system_prompt``, in a fixed order (lease, bank), each in front of its anchor
(the language section, so after the meter block and before the JSON schema).
With neither flag on the prompt is the file's ``system`` byte for byte. Proven
on the function and on what the extractor really SENDS, for all four flag
combinations, plus the folding order of the mapping with both on.

The model is a mock; all names and amounts are invented.
"""
from __future__ import annotations

import asyncio
import json
import sys
from unittest.mock import MagicMock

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

from services.schicht_a_extractor import SchichtAExtractor, _facts_from_payload, _system_prompt

_LEASE_FLAG = "services.schicht_a_extractor.settings.schicht_a_lease_facts_enabled"
_BANK_FLAG = "services.schicht_a_extractor.settings.schicht_a_bank_transactions_enabled"
_ANCHOR = {"de": "Sprache des Dokuments:", "en": "Language of the document:"}
_SCHEMA = {"de": "JSON-Schema:", "en": "JSON schema:"}
_COMBINATIONS = [(True, True), (True, False), (False, True), (False, False)]


def _key(key: str, lang: str) -> str:
    from services.prompt_manager import prompt_manager
    return prompt_manager.get("schicht_a_extraction", key, lang=lang)


def _block(key: str, lang: str) -> str:
    return _key(key, lang).rstrip("\n") + "\n\n"


class _Model:
    def __init__(self):
        self.systems: list[str] = []

    async def chat(self, *, model, messages, stream=False, **kwargs):
        await asyncio.sleep(0)
        self.systems.append(messages[0]["content"])
        return MagicMock(message=MagicMock(content=json.dumps({"facts": []})))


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


def _expected(lang: str, lease: bool, bank: bool) -> str:
    """The file's system prompt with the enabled blocks in front of the anchor,
    lease before bank -- built from the YAML keys, independent of the code."""
    raw = _key("system", lang)
    at = raw.index(_ANCHOR[lang])
    blocks = (_block("lease_block", lang) if lease else "") + (_block("bank_block", lang) if bank else "")
    return raw[:at] + blocks + raw[at:]


@pytest.mark.unit
@pytest.mark.parametrize("lang", ["de", "en"])
@pytest.mark.parametrize(("lease", "bank"), _COMBINATIONS)
class TestFourCombinations:
    def test_the_prompt_holds_exactly_the_enabled_blocks(self, lang, lease, bank):
        system = _system_prompt(lang, lease_facts=lease, bank_bookings=bank)
        assert system == _expected(lang, lease, bank)
        assert ('"mietvertrag_partei"' in system) is lease
        assert ('"kind": "buchung"' in system) is bank

    def test_blocks_stand_after_the_meter_block_and_before_the_language_and_schema(self, lang, lease, bank):
        system = _system_prompt(lang, lease_facts=lease, bank_bookings=bank)
        anchor, schema = system.index(_ANCHOR[lang]), system.index(_SCHEMA[lang])
        assert anchor < schema
        positions = [system.index(_key(key, lang)[:40]) for key, on in
                     (("lease_block", lease), ("bank_block", bank)) if on]
        assert positions == sorted(positions)            # lease before bank
        assert all(system.index('"zaehlerstand"') < at < anchor for at in positions)

    def test_prompt_chars_follow_the_same_flags(self, lang, lease, bank):
        off = SchichtAExtractor._prompt_chars(lang, lease_facts=False, bank_bookings=False)
        on = SchichtAExtractor._prompt_chars(lang, lease_facts=lease, bank_bookings=bank)
        assert on - off == len(_expected(lang, lease, bank)) - len(_key("system", lang))

    async def test_the_extractor_sends_what_the_settings_say(self, lang, lease, bank, monkeypatch):
        monkeypatch.setattr(_LEASE_FLAG, lease)
        monkeypatch.setattr(_BANK_FLAG, bank)
        model = _Model()
        extractor = SchichtAExtractor(llm_client=model)
        await extractor.extract("Ein kurzer Text ohne Belang.", lang=lang)
        assert model.systems == [_expected(lang, lease, bank)]
        assert (extractor.last_run.lease_facts, extractor.last_run.bank_bookings) == (lease, bank)


@pytest.mark.unit
@pytest.mark.parametrize("lang", ["de", "en"])
def test_neither_flag_is_the_file_byte_for_byte(lang):
    assert _system_prompt(lang, lease_facts=False, bank_bookings=False) == _key("system", lang)


@pytest.mark.unit
class TestMappingOrder:
    PAYLOAD = {"document_language": "de", "facts": [
        {"category": "other", "kind": "zaehlerstand_neu", "value": "4711", "meter": "Z-1", "excerpt": "4711"},
        {"category": "party", "kind": "vermieter", "value": "Beispiel Wohnbau GmbH", "excerpt": "x"},
        {"category": "amount", "kind": "buchung_1", "value": "850,00 H",
         "amount": {"value": 850.0, "currency": "EUR"}, "excerpt": "x"},
        {"category": "other", "kind": "ein_sehr_langes_freies_label_ueber_zweiunddreissig", "value": "v",
         "excerpt": "x"},
    ]}

    def test_both_on_each_fold_applies_in_order(self):
        stats: dict[str, int] = {}
        facts = _facts_from_payload(self.PAYLOAD, stats=stats, lease_facts=True, bank_bookings=True)
        assert [f.kind for f in facts] == [
            "zaehlerstand", "mietvertrag_partei", "buchung", "ein_sehr_langes_freies_label_ueb"]
        assert facts[1].normalized_value == "role=vermieter"
        assert facts[2].normalized_value is not None and facts[2].amount_value == 850
        assert stats["kind_folded_no_role"] == 1 and stats["lease_folded_mietvertrag_partei"] == 1
        assert stats["booking_folded_numbered"] == 1

    def test_one_flag_folds_only_its_own_labels(self):
        lease_only = _facts_from_payload(self.PAYLOAD, lease_facts=True)
        bank_only = _facts_from_payload(self.PAYLOAD, bank_bookings=True)
        assert [f.kind for f in lease_only][1:3] == ["mietvertrag_partei", "buchung_1"]
        assert [f.kind for f in bank_only][1:3] == ["vermieter", "buchung"]

    def test_neither_flag_maps_exactly_as_before(self):
        assert _facts_from_payload(self.PAYLOAD) == _facts_from_payload(
            self.PAYLOAD, lease_facts=False, bank_bookings=False)
        assert [f.kind for f in _facts_from_payload(self.PAYLOAD)][1:3] == ["vermieter", "buchung_1"]
