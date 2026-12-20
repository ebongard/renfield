"""The Schicht-A extraction prompt carries the meter instructions — and still
carries every instruction it had before.

These tests do not exercise the model. They assert the INSTRUCTION lines the
model needs to see (fixed labels, the condition, the extra fields) and that the
meter block is additive: the pre-existing instructions are untouched and the
JSON schema example gained no meter entry (an example there is what a small
model copies into documents that state no meter).

The block is deliberately short (one shape line per meter kind plus the
fixed-label lines): a measured noise run on short documents lost amounts and
identifiers against the prompt without it, and every line of it is paid by
every document, metered or not. Dropping the fixed-label lines brought the
label drift (zaehlerstand_neu, zaehlernummer_wasser, ...) back.
"""
import pytest

from services.meter_facts import MEDIA, METER_NUMBER_KIND, METER_READING_KIND

pytestmark = [pytest.mark.unit]

_READING_FIELDS = ('"meter"', '"reading_date"', '"unit"', '"role"', '"medium"', '"reading"')


@pytest.fixture(autouse=True)
def _reload_prompts():
    from services.prompt_manager import prompt_manager
    prompt_manager.reload()


def _system(lang: str) -> str:
    from services.prompt_manager import prompt_manager
    return prompt_manager.get("schicht_a_extraction", "system", lang=lang)


_LANGUAGE_HEADING = {"JSON-Schema:": "Sprache des Dokuments:", "JSON schema:": "Language of the document:"}


def _meter_block(system: str, heading: str, schema_heading: str) -> str:
    start = system.index(heading)
    return system[start:system.index(_LANGUAGE_HEADING[schema_heading])]


def _squash(text: str) -> str:
    return " ".join(text.split())


@pytest.mark.parametrize("lang,heading,schema_heading", [
    ("de", "Zaehler (Strom, Gas, Wasser, Waerme)", "JSON-Schema:"),
    ("en", "Meters (electricity, gas, water, heat)", "JSON schema:"),
])
class TestMeterBlock:
    def test_fixed_labels_named_exactly(self, lang, heading, schema_heading):
        block = _meter_block(_system(lang), heading, schema_heading)
        assert f'"kind": "{METER_NUMBER_KIND}"' in block
        assert f'"kind": "{METER_READING_KIND}"' in block
        assert len(METER_NUMBER_KIND) <= 32 and len(METER_READING_KIND) <= 32

    def test_every_reading_field_and_token_is_instructed(self, lang, heading, schema_heading):
        block = _meter_block(_system(lang), heading, schema_heading)
        for key in _READING_FIELDS:
            assert key in block, key
        assert '"role": "start|end"' in block
        for medium in MEDIA:
            assert medium in block, medium
        assert "yyyy-mm-dd" in block

    def test_schema_example_has_no_meter_entry(self, lang, heading, schema_heading):
        system = _system(lang)
        schema = system[system.index(schema_heading):]
        assert "zaehler" not in schema and '"meter"' not in schema


def test_german_block_is_conditional_and_forbids_invention():
    block = _squash(_meter_block(_system("de"), "Zaehler (Strom", "JSON-Schema:"))
    assert "NUR wenn das Dokument einen Zaehler ausdruecklich nennt" in block
    assert "Keinen Stand berechnen" in block
    assert "} je Zaehler" in block and "} je Stand" in block
    assert '"<Nummer woertlich>"' in block and '"<nur der Stand, woertlich>"' in block
    assert "Zusatzfelder nur, wenn gedruckt" in block
    # the fixed labels, said in words: without these lines the label drift came back
    assert '"zaehlerstand" fuer JEDEN Stand, auch Anfangs- und Endstand' in block
    assert "KEINE Varianten wie zaehlerstand_neu, zaehlerstand_start" in block
    assert '"zaehlernummer" auch bei altem/neuem Zaehler' in block
    assert "Ein Fakt je Zaehler, ein Fakt je Stand" in block


def test_english_block_is_conditional_and_forbids_invention():
    block = _squash(_meter_block(_system("en"), "Meters (electricity", "JSON schema:"))
    assert "ONLY if the document explicitly states a meter" in block
    assert "Compute no reading" in block
    assert "} per meter" in block and "} per reading" in block
    assert '"<number verbatim>"' in block and '"<only the reading, verbatim>"' in block
    assert "extra fields only if printed" in block
    # the fixed labels, said in words: without these lines the label drift came back
    assert '"zaehlerstand" for EVERY reading, also the start and the end reading' in block
    assert "NO variants such as zaehlerstand_neu, zaehlerstand_start" in block
    assert '"zaehlernummer" also for an old/new meter' in block
    assert "One fact per meter, one fact per reading" in block


@pytest.mark.parametrize("lang,heading,schema_heading,printed_total,fixed_labels,readings_stay", [
    ("de", "Zaehler (Strom", "JSON-Schema:", "gedruckte Summe", "Genau diese Labels",
     'die Staende bleiben "zaehlerstand" mit "meter"'),
    ("en", "Meters (electricity", "JSON schema:", "printed total", "Exactly these labels",
     'the readings stay "zaehlerstand" with "meter"'),
])
def test_consumption_labels_named(lang, heading, schema_heading, printed_total, fixed_labels,
                                  readings_stay):
    """A meter exchange prints the consumption per meter and their total. With
    no label convention the model wrote the total as `gesamterbrauch` (the "v"
    missing) in 4 of 4 fixture reps, a kind no "Verbrauch" search or keep
    family reaches. The block names `verbrauch_<medium>` with `_alt` / `_neu`
    per meter and `_gesamt` for a total the document prints, and never the
    compound `gesamtverbrauch` the model misspelled.

    The line comes AFTER the fixed-label lines and says the readings stay
    `zaehlerstand` with `meter`: placed in front of them, the `_alt` / `_neu`
    suffixes spilled onto the readings (`zaehlerstand_alt_start` ...) and one
    of two fixture reps dropped the reading's meter."""
    block = _squash(_meter_block(_system(lang), heading, schema_heading))
    for label in ("verbrauch_<medium>", "verbrauch_<medium>_alt",
                  "verbrauch_<medium>_neu", "verbrauch_<medium>_gesamt"):
        assert label in block, label
    assert printed_total in block
    assert "gesamtverbrauch" not in block.casefold()
    assert readings_stay in block
    assert block.index(fixed_labels) < block.index("verbrauch_<medium>_alt")


@pytest.mark.parametrize("lang,heading,schema_heading", [
    ("de", "Zaehler (Strom", "JSON-Schema:"),
    ("en", "Meters (electricity", "JSON schema:"),
])
def test_meter_block_stays_short(lang, heading, schema_heading):
    """Every line of the block is paid by every document. Heading, one shape
    per kind, the consumption line and the fixed-label lines; growing it needs
    a measured reason. (7 lines without the fixed-label lines brought the
    label drift back in the fixture eval, so those three lines are measured,
    not decoration. The consumption line is measured too: without it the
    meter-exchange total came as `gesamterbrauch` in 4 of 4 fixture reps.)"""
    block = _meter_block(_system(lang), heading, schema_heading)
    assert len([line for line in block.splitlines() if line.strip()]) <= 11


@pytest.mark.parametrize("lang,heading,schema_heading,must,additive", [
    ("de", "Zaehler (Strom", "JSON-Schema:",
     "Verbrauch, Preise und Betraege bleiben gewoehnliche Fakten mit eigenem Label",
     "ZUSAETZLICH"),
    ("en", "Meters (electricity", "JSON schema:",
     "consumption, prices and amounts stay ordinary facts with their own label",
     "IN ADDITION"),
])
def test_consumption_and_prices_stay_facts(lang, heading, schema_heading, must, additive):
    """The first wording ("a consumption is NOT a meter reading", "create NONE
    of these facts. Do not infer ... anything") cost the consumption, unit-price
    and base-price facts in a measured run against the production model. The
    block now says positively that they are still extracted, and its only
    prohibitions are scoped to the two meter kinds."""
    block = _squash(_meter_block(_system(lang), heading, schema_heading))
    assert must in block and additive in block
    assert '"kind": "verbrauch_strom"' in block
    # no unscoped prohibition left in the block
    for unscoped in ("KEINEN dieser Fakten", "Nichts ableiten", "Nichts berechnen",
                     "ist KEIN Zaehlerstand", "NONE of these facts", "compute anything",
                     "Compute nothing", "is NOT a meter reading"):
        assert unscoped not in block, unscoped


def test_german_prompt_asks_for_the_language_of_the_document():
    system = _squash(_system("de"))
    assert 'Gib im JSON-Objekt zusaetzlich "document_language" an' in system
    assert "ISO-639-1-Code" in system
    assert "Bestimme sie aus dem Dokumenttext selbst, nicht aus der Sprache dieser Anweisung" in system
    assert ("Lies jede Zahl, jedes Datum und jedes Dezimalzeichen nach den "
            "Gepflogenheiten DIESER Sprache") in system
    schema = system[system.index("JSON-Schema:"):]
    assert schema.startswith('JSON-Schema: { "obligations": [')
    assert schema.endswith('], "document_language": ".." }')


def test_english_prompt_asks_for_the_language_of_the_document():
    system = _squash(_system("en"))
    assert 'Also state "document_language" in the JSON object' in system
    assert "ISO 639-1 code" in system
    assert ("Determine it from the document text itself, not from the language of "
            "these instructions") in system
    assert ("Read every number, date and decimal sign by the conventions of THAT "
            "language") in system
    schema = system[system.index("JSON schema:"):]
    assert schema.startswith('JSON schema: { "obligations": [')
    assert schema.endswith('], "document_language": ".." }')


# Instructions the prompt carried before the meter block, squashed to one line
# each. They must all still be there, in this order — additive means none was
# reworded, dropped or moved.
_PRE_EXISTING = {
    "de": [
        "Gib AUSSCHLIESSLICH ein JSON-Objekt zurueck, keinen Fliesstext.",
        "Extrahiere nur, was im Text steht. Erfinde nichts.",
        "Steuernummer und IBAN werden bereits separat erfasst — NICHT wiederholen.",
        '"date": Datum GENAU WIE GEDRUCKT als ISO yyyy-mm-dd. Rechne nichts um.',
        '"legal_gate": true bei gesetzlichen Fristen (Widerspruch, Einspruch, Klage).',
        'Keine Verpflichtung -> "obligations": [].',
        '"facts" (offene Eckdaten — NICHT auf eine feste Liste beschraenkt):',
        '"category": party | date | amount | identifier | reference | status | other',
        "gesamtbetrag, leistungszeitraum, aussteller), hoechstens 32 Zeichen.",
        '"value": WOERTLICH wie gedruckt.',
        "Lieber zu viele Eckdaten als zu wenige.",
        "JSON-Schema:",
        '{"category": "date", "kind": "rechnungsdatum", "value": "28.10.2024", "excerpt": "..."}',
    ],
    "en": [
        "Return ONLY a JSON object, no prose.",
        "Extract only what the text says. Invent nothing.",
        "Steuernummer and IBAN are already captured separately — do NOT repeat them.",
        '"date": EXACTLY AS PRINTED, ISO yyyy-mm-dd. Do not compute.',
        '"legal_gate": true for statutory deadlines (Widerspruch, appeal, lawsuit).',
        'No obligation -> "obligations": [].',
        '"facts" (OPEN key data — NOT limited to a fixed list):',
        '"category": party | date | amount | identifier | reference | status | other',
        "gesamtbetrag, leistungszeitraum, aussteller), at most 32 chars.",
        '"value": VERBATIM as printed.',
        "Prefer too many key facts over too few.",
        "JSON schema:",
        '{"category": "date", "kind": "invoice_date", "value": "2024-10-28", "excerpt": "..."}',
    ],
}


@pytest.mark.parametrize("lang", ["de", "en"])
def test_pre_existing_instructions_unchanged_and_in_order(lang):
    system = _squash(_system(lang))
    position = 0
    for line in _PRE_EXISTING[lang]:
        found = system.find(line, position)
        assert found >= 0, line
        position = found + len(line)


@pytest.mark.parametrize("lang", ["de", "en"])
def test_user_template_still_carries_the_document(lang):
    from services.prompt_manager import prompt_manager

    user = prompt_manager.get(
        "schicht_a_extraction", "user", lang=lang, document_text="BEISPIELTEXT 4711",
    )
    assert "BEISPIELTEXT 4711" in user
