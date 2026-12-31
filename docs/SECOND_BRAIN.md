# Second Brain — Persönliches Wissenssystem in Renfield

Renfield pflegt für jeden Nutzer ein persönliches Wissensnetz: ein „zweites Gehirn", aufgebaut aus vier Informationsarten, die unterschiedlich gewonnen und gespeichert werden, aber über eine gemeinsame Identitäts- und Zugriffsschicht als ein einziges Gedächtnis ansprechbar sind. Nichts davon wird in eine Cloud ausgelagert — Ingestion, Embedding, Indizierung, Retrieval laufen vollständig lokal.

Dieses Dokument beschreibt das Zusammenspiel. Für die einzelnen Subsysteme existieren dedizierte Abschnitte in [`FEATURES.md`](FEATURES.md); für die Zugriffslogik siehe [`CIRCLES.md`](CIRCLES.md).

---

## Die vier Informationsarten

| Typ | Quelle | Extraktion | Persistenz |
|---|---|---|---|
| **Dokument-Chunks** (RAG) | Datei-Uploads (PDF, DOCX, TXT, Markdown, Bilder mit OCR) | Parsing + Chunking + Embedding | `document_chunks` (pgvector) |
| **Conversation Memories** (Langzeit) | Chat- und Sprach-Turns | LLM-Extraktion nach Relevanz-Gate | `conversation_memories` (pgvector) |
| **KG-Entities** | Dokumente **und** Konversationen | LLM-Extraktion (strukturiertes JSON) | `kg_entities` (pgvector + Graph-Kanten) |
| **KG-Relations** | Entity-Kontexte | LLM im KG-Extraction-Step | `kg_relations` (gerichtet) |

Jede dieser Zeilen trägt zwei denormalisierte Spalten: `atom_id` (Verweis auf die polymorphe Registry) und `circle_tier`. Das lässt ein Retrieval in einem einzigen SQL-Statement sowohl joinen als auch zugriffskontrollieren.

> **Der Satz ist inzwischen größer als „vier".** Der polymorphe RRF-Store fusioniert heute weitere strukturierte Atom-Quellen: **Schicht-A-Fakten** (`document_facts`, `atom_type='document_fact'`), **prozedurale Skills** (`procedural_skills`), und — Phase 4B — handgeschriebene **Notizen** (`notes`, `atom_type='note'`) als erstklassiger, kreis-getierter Atom mit `[[bidirektionalen Verlinkungen]]` auf dem KG-Substrat (Notiz ↔ `kg_entities`, Link ↔ `kg_relations`). Siehe `docs/design/notes-atom.md` + `docs/FEATURES.md`. Das Grundprinzip — je eine Quelltabelle, gehoben über `atom_id` + `circle_tier` in eine gemeinsame zugriffskontrollierte Retrieval-Ebene — bleibt für alle identisch.

---

## Gemeinsame Identität — der Atoms-Layer

Die vier Informationsarten leben in verschiedenen Tabellen mit verschiedenen Schemata. Die `atoms`-Registry hebt sie auf eine gemeinsame Ebene:

```
                                 ┌──────────────────────┐
                                 │   atoms (registry)   │
                                 ├──────────────────────┤
                                 │  atom_id  (UUID)     │
                                 │  atom_type           │
                                 │  source_table        │
                                 │  source_id           │
                                 │  owner_user_id       │
                                 │  policy (JSON)       │
                                 └──────────────────────┘
                                            ▲
             ┌──────────────────┬───────────┼────────────────┐
             │                  │           │                │
 ┌───────────┴─────────┐ ┌──────┴──────┐ ┌──┴───────────┐ ┌──┴──────────────┐
 │   documents         │ │ kg_entities │ │ kg_relations │ │ conversation_   │
 │   (atom_id FK,      │ │ (atom_id,   │ │ (atom_id,    │ │ memories        │
 │    circle_tier;     │ │ circle_tier)│ │ circle_tier) │ │ (atom_id,       │
 │    chunks: Kopie)   │ │             │ │              │ │  circle_tier)   │
 └─────────────────────┘ └─────────────┘ └──────────────┘ └─────────────────┘
```

Jeder Schreibzugriff auf eine der Quell-Tabellen läuft über `services/atom_service.py::upsert_atom`. Direkte `INSERT`s sind durch Code-Review + einen CI-Lint verboten. Die Invariante: `atoms.policy` ist die Wahrheit, die denormalisierten Spalten sind der Performance-Schatten.

---

## Retrieval — Cross-Source mit Rang-Fusion

Wenn ein Nutzer fragt *„Was weiß ich über Am Birkenhain 20?"*, will er keine Treffer-Liste pro Subsystem — er will **eine** Antwort, in der alle vier Informationsarten vertreten sein können.

`services/polymorphic_atom_store.py` löst das per **Reciprocal Rank Fusion (RRF)**:

1. Suche gegen alle Quell-Tabellen über **zwei komplementäre Retrieval-Pfade**:
   - **Dense** — Vektorsuche mit der Query-Embedding (semantische Nähe).
   - **Lexical** (`services/lexical_retrieval.py`) — Postgres-FTS mit `ts_rank` (Keyword- und Eigennamen-Treffer). Schließt die Recall-Lücke bei Einzeltoken-Queries wie *„Erika"*, deren Embedding-Ähnlichkeit zur passenden Stelle unter der Threshold liegen kann.
2. Jeder Pfad liefert sein Top-*k* unter Berücksichtigung des Circle-Filters (`services/circle_sql.py`, je Quelle ein `*_circles_filter`).
3. RRF berechnet einen kombinierten Rang-Score pro Atom anhand der Position in allen Ergebnislisten. Ein Atom, das sowohl semantisch als auch lexikalisch trifft, bekommt den Doppel-Boost — exakt das gewünschte Verhalten für „beides".
4. Die fusionierte Top-*n*-Liste wandert zurück zum Aufrufer, angereichert mit Source-Metadaten (Dokumenttitel, Entity-Label, Memory-Kategorie).

🛑 **Ob die acht Quellen gleichzeitig laufen, entscheidet die SITZUNG, nicht das `asyncio.gather`.** Eine
`AsyncSession` hält eine Verbindung; gleichzeitige Abfragen auf ihr unterstützt SQLAlchemy nicht. Gemessen
am 2026-10-29 gegen echtes Postgres (`bin/probe-atom-store-sessions.py`), acht Abrufe à ~50 ms reine SQL-Zeit:

| Sitzung | geliefert | Dauer |
|---|---|---|
| eine, **kalt** | **1 von 8** | 52 ms |
| eine, vorgewärmt | 8 von 8 | **408 ms** (reihum) |
| je Quelle eine eigene | 8 von 8 | 56 ms |

Daraus folgen zwei Betriebsarten, die der AUFRUFER über den Konstruktor wählt:

- **Föderiert** (`federation_query_responder._retrieve`): die Sitzung ist frisch, also fasst keine Quelle sie
  an (`PolymorphicAtomStore(session, source_sessions=…)`). Jede Quelle bekommt einen `SourceReader`; jede
  einzelne ANWEISUNG darauf läuft in einer eigenen Sitzung, die genau so lange lebt wie die Anweisung. Bis
  zum 2026-11-15 fächerte dieser Pfad auf der einen kalten Sitzung — live stand bei jeder eingehenden Anfrage
  „2/8 sources delivered, 3 crashed", und die Antwort an die Gegenseite war fast leer. Vorwärmen wäre keine
  Reparatur gewesen: es beseitigt die Meldung, indem es die Nebenläufigkeit beseitigt.
- **Lokal** (`GET /api/atoms`): unverändert eine Sitzung, reihum. Sie ist warm, weil die
  Anmelde-Abhängigkeit dieselbe Sitzung vor dem Routenrumpf benutzt hat. Bewusst nicht umgestellt: die
  SQL-Zeit ist dort nicht der bestimmende Anteil, acht Verbindungen je Suche wären es im Pool aber sehr wohl.

🛑 **Gedeckelt ist die Anweisung, nicht die Quelle:** höchstens `SOURCE_SESSION_LIMIT` (8) Anweisungen —
und damit Verbindungen — zugleich im ganzen Prozess, gleichgültig wie viele Anfragen eingehen: 8 von 30
Pool-Verbindungen (`db_pool_size` 10 + `db_max_overflow` 20). Zwischen zwei Anweisungen hält eine Quelle
nichts. Das ist der Punkt, weil fünf der acht Quellen dazwischen einen Modellserver fragen (`kg` vor der
ersten Anweisung ein LLM, Lesefrist 300 s): hielte die Quelle ihren Platz über den ganzen Aufruf, belegten
wartende Modellaufrufe alle Plätze ohne eine einzige Verbindung, und das SQL jeder anderen Anfrage stünde
dahinter an. Die Schranke gilt nur, weil der Responder EINE `SourceSessions`-Instanz für alle Abrufe hält.
Dazu hat jede Quelle dort eine Frist (`ATOM_FANOUT_SOURCE_TIMEOUT`, 20 s): wer sie überschreitet, wird
abgebrochen und als abgestürzt gezählt, die übrigen tragen die Antwort. Der GANZE Abrufschritt des
Responders steht zusätzlich unter einer abgeleiteten Frist (60 s Anfragefenster −
`FEDERATION_SYNTHESIS_TIMEOUT` − 5 s Reserve, Standard 25 s); der Abruf selbst bekommt davon ein Budget, das
1 s früher endet (`federation_retrieve_budget`). Was an dieser Grenze geschieht, hängt davon ab, WAS gerade
läuft: Die Quellen sind die Antwort — werden sie im Budget nicht fertig, endet die Anfrage als fehlgeschlagen,
mit einem Grund, der Schritt und Frist nennt (`RetrievalDeadlineExceeded`). Die Graph-Erweiterung danach ist
eine Anreicherung — sie bekommt, was die Quellen vom Budget übrig lassen; reicht das nicht, wird sie
abgebrochen, und die Antwort entsteht aus dem NICHT erweiterten Ergebnis (WARNING `UNEXPANDED`, in der
Protokollzeile der Code `graph_expansion_skipped`). Nur die EIGENE Frist zählt als „Budget aufgebraucht“: Ein Abbruch von außen (Herunterfahren, abgebrochene Anfrage) beendet den Abruf — auch wenn er eintrifft, während die Erweiterung sich nach ihrer Frist noch abwickelt (#1563, `_within_budget`). Eine Quelle, die ihre Frist ausschöpft, kostet die übrigen
sieben also nicht mehr ihr Ergebnis. Dass die Quellenfrist ins Budget passt, prüft der Start
(`docs/ENVIRONMENT_VARIABLES.md`).

🛑 **Ein föderierter Abruf ist ein reiner Lesevorgang — und das folgt der ANGABE des Aufrufers
(`query(federated=True)`), nicht dem Sitzungsregime.** Zwei Quellen schreiben sonst, und beide sind für einen
föderierten Aufruf ausdrücklich abgeschaltet: der Zugriffszähler der Erinnerungen (`access_count`,
`last_accessed_at`; `track_access=False`) und das Schattenprotokoll der Fertigkeiten
(`record_shadow_log=False`) — letzteres legte bei einer gemappten Anfrage Kuratorzeilen unter dem
verknüpften lokalen Konto an. Die Frage einer Gegenseite ist kein Zug einer lokalen Person, gleich auf
welcher Sitzung sie läuft. Die umgekehrte Kombination — ein LOKALER Aufruf auf eigenen Sitzungen — wird
abgelehnt (`ValueError`): er verlöre beide Schreibvorgänge stillschweigend. Der `SourceReader` kann nicht
schreiben, und zwar doppelt: er hat kein `add`, `flush`, `commit`, und jede Anweisung läuft in einer
READ-ONLY-Transaktion, sodass Postgres auch ein `UPDATE … RETURNING` oder `SELECT … FOR UPDATE` über
`execute` zurückweist — eine Quelle, die es versucht, fällt sichtbar aus. Der Geltungsbereich (`asker_id`,
`PeerScope`) ist in beiden Betriebsarten derselbe — eine eigene Sitzung ändert, über welche Verbindung eine
Quelle liest, nie, was sie lesen darf. `query` protokolliert je Durchlauf eine Zeile (geliefert / leer /
abgestürzt, Dauer, Pfad).

Der API-Endpunkt `/api/atoms` und die `/brain`-Frontend-Seite exponieren genau diesen Weg.

**Mehrsprachigkeit im Lexical-Pfad:** `conversation_memories.search_vector` (Migration `pc20260528`), `document_chunks.search_vector` (Migration `pc20260529`) und `document_facts.search_vector` (Migration `pc20260602`) sind `GENERATED STORED`-Spalten, deren Ausdruck `to_tsvector`-Aufrufe über alle in `services/fts_languages.FTS_LANGUAGES` aufgeführten Configs (DE / EN / FR / IT / ES / NL) unioniert. Die Query-Seite unioniert `websearch_to_tsquery` über dieselbe Menge. So matcht ein französisches Memory oder Dokument eine deutsche Anfrage und umgekehrt — wichtig für mehrsprachige Haushalte. Alle drei Spalten pflegen sich serverseitig — App-Code schreibt nicht mehr in `search_vector` (Postgres würde mit `cannot insert a non-DEFAULT value into column "search_vector"` antworten). Eine vierte solche Spalte, `documents.search_vector` (Migration `pc20260829_documents_fts`, über `generated_title || title || filename`), trägt die **Dokumentsuche nach Name**: `GET /api/knowledge/documents?q=` ist eine rang-gewichtete Hybridsuche (Name-FTS + Schicht-A-Fakten + semantische Chunks, RRF-fusioniert), sodass ein Dokument über Name/Fakten/Inhalt auffindbar ist statt nur in den 100 neuesten der Liste zu erscheinen; ein einziges Circle-Gate auf die fusionierten IDs ist die alleinige Sicht-Grenze (die Namens-FTS ist für sich nicht kreis-gefiltert). Code: `services/document_search.py`.

**Schicht-A-Fakten als Retrieval-Quelle:** Aus Dokumenten extrahierte strukturierte Fakten (`document_facts`) waren bis dato *write-only*: nichts las sie. Die Extraktion ist **offen/generisch** — ein deterministischer Pass sichert Identifikatoren (Steuernummer, IBAN), ein LLM-Pass liefert Verpflichtungen plus eine freie `facts[]`-Liste, sodass jeder Dokumenttyp seine eigenen Eckdaten (Rechnungsdatum, Vertragskonto, Leistungszeitraum, Guthaben, Beträge, Aussteller …) statt einer festen Feldauswahl trägt; gespeichert wird in zwei Kübeln (`identifier` / `universal`) plus die typisierten `obligation`-Fakten. `services/document_fact_retrieval.py` macht sie abfragbar und fusioniert `document_fact` als weitere Quelle in dieselbe RRF (grünes „Fakt"-Badge unter `/brain`). Keyword-FTS über `search_vector` plus ein Identifier-`ILIKE`-Zweig auf `normalized_value` (Postgres tokenisiert `114/5876/5293` unzuverlässig — der ILIKE-Zweig ist die verlässliche Exakt-Identifier-Suche, nur bei identifier-förmigen Query-Tokens aktiv). Fakten erben die Circle-Tier-Policy ihres Eltern-Dokuments. Zwei weitere Lesepfade tragen die UI: `facts_for_document(doc_id)` (alle Fakten eines Dokuments) speist die inline **Fakten**-Panel auf jeder `/knowledge`-Dokumentkarte, und `obligations(due_before, offset)` speist die Verpflichtungs-Agenda unter `/brain/fristen` (Rechnungen + Behörden-Fristen, nach Dringlichkeit gruppiert, nächste Frist zuerst) — das eigentlich tragende Versprechen gegen die „stiller-Archiv"-Narbe. Beide Flächen rendern Herkunft (`✓` deterministisch / `~` Modell-Vorschlag) und Tier; rechtliche Fristen (`legal_gate`) sind als `⚑ rechtlich` markiert. Das Bestätigen einer Frist ist serverseitig im Quittungs-Ledger (`obligation_acknowledgements`) verankert (`POST/DELETE /api/atoms/obligations/{id}/confirm`, pro Nutzer) — geräteübergreifend und zugleich das Signal, das den **Fristen-Notifier** stoppt. Der Notifier (`OBLIGATION_NOTIFIER_ENABLED`, täglicher besitzer-adressierter Scan über `obligation_date`, restart-fest via Ledger) macht aus den Fristen *ankommende* Erinnerungen — die andere Hälfte des Versprechens gegen die „stiller-Archiv"-Narbe; rechtliche Fristen werden gemeldet, aber human-gated über `/brain/review`.

Die spezialisierten Retrieval-Pfade bleiben daneben erhalten:

- **RAG** (`services/rag_retrieval.py`) — wenn der Agent explizit nach Dokumenten sucht
- **KG** (`services/kg_retrieval.py`) — wenn Entity-Resolution nötig ist
- **Memory** (`services/memory_retrieval.py` / `ConversationMemoryService.retrieve`) — im Chat-Handler als Prompt-Kontext

Alle drei nutzen dieselbe Klausel aus `circle_sql.circles_filter_clause` (über die Wrapper je Tabelle), sodass Circle-Reichweite in jedem Pfad identisch angewendet wird.

---

## Ingestion — wie Wissen entsteht

```
┌─────────────┐    ┌────────────────┐     ┌──────────────────┐
│  Datei      │───▶│ chat_upload    │────▶│ Redis-Stream →   │
│  (Paperclip)│    │ (+ ChatUpload) │     │ document-worker  │
└─────────────┘    └────────────────┘     │ (Docling/OCR)    │
                                          └────────┬─────────┘
                                                   ▼
                                          ┌───────────────────┐
                                          │ RAGService        │
                                          │ .process_existing_│─┐
                                          │ document          │ │
                                          └───────────────────┘ │
                                                                ▼
                                          ┌──────────────────────────┐
                                          │ atoms + documents +      │
                                          │ document_chunks          │
                                          │ (mit circle_tier)        │
                                          └──────────────────────────┘
                                                   │
                                                   ▼
                                          ┌──────────────────────────┐
                                          │ Hook: post_document_     │
                                          │ ingest                   │
                                          │  └─▶ KG-Extraction       │
                                          │  └─▶ Schicht-A-Fakten    │
                                          │  └─▶ Paperless-Ablage    │
                                          │  └─▶ Custom Plugins      │
                                          └──────────────────────────┘
```

**Konversations-Memory** läuft analog, aber als Hintergrund-Task, nachdem die Antwort beim Nutzer ist (`extract_memories_background` in `services/turn_extraction.py`). Eine mehrstufige Gate-Kette (Stage 1–4) entscheidet, ob eine Konversation memorable Fakten enthielt; wenn ja, extrahiert ein LLM-Call die Fakten und legt sie als `conversation_memories` an — wieder mit Atom-Registrierung und Tier-Zuweisung.

Dieser Seam gehört **nicht dem Browser allein**: sowohl der Chat-WebSocket (`chat_handler`, nach dem `done`-Frame) als auch der Satelliten-Sprachpfad (`satellite_handler._spawn_satellite_extraction`, nach dem Persistieren des Turns) planen dieselbe Extraktion ein — vorher wurde ein gesprochener Turn zwar beantwortet und gespeichert, aber nie extrahiert, also sofort wieder vergessen. Beide Pfade teilen sich auch die Skip-Regeln (Flags aus / leere Antwort / fehlgeschlagene Tool-Aktion). **Gesprochene Turns werden nur bei erkanntem Sprecher extrahiert**: ohne Speaker→User-Zuordnung (`User.speaker_id`) läuft weder Memory-Extraktion noch der `post_message`-Hook — eine unzugeordnete Stimme im Raum darf nicht zum Gedächtnis einer Person werden. Ein Turn ohne Konversations-`session_id` (also nicht persistiert) wird ebenfalls nicht extrahiert.

**KG-Extraktion** läuft sowohl bei Dokument-Ingest (als Hook) als auch bei Chat-Memory-Ingest. Derselbe LLM-Prompt, unterschiedliche Quell-Kontexte. Entity-Deduplizierung per Cosine-Similarity (Embedding-basiert) verhindert das Anlegen von `Max van den Muster` und `Max` als zwei Entitäten.

**Ingest-Audit (`document_processing_history`).** Jeder Lauf durch `RAGService.process_existing_document` schreibt eine Zeile in eine reine Audit-Tabelle: `started_at`, `finished_at`, `status` (`processing`/`completed`/`failed`), `force_ocr`, `ocr_engine` (`docling`/`docling_full_page_ocr`), `chunks_produced`, `chunks_dropped_low_quality`, `trigger` (`initial_ingest`/`user_reindex`/`script_purge`/`startup_sweep`), `error_message`. Geschrieben durch den Single-Writer `DocumentProcessingHistoryService.track()` Async-Context-Manager — die Ingest-Funktion belegt die Metriken auf einem Handle, der Manager schließt die Zeile beim Verlassen. Verwendet vom Cleanup-Skript `bin/purge_low_quality_chunks.py` (Re-OCR von Altbestand mit OCR-Garbage): `has_force_ocr_succeeded(doc_id)` filtert über einen Partial-Index Dokumente, die bereits per `force_ocr=True` neu eingelesen wurden — macht das Skript über mehrere Läufe idempotent.

---

## Tier-Defaults und Tier-Review

Neue Atome erhalten einen **Default-Tier** — Stand 2026-12-08: Dokumente die `default_circle_tier` ihrer KB (Spaltenstandard `0`, self; Ordner-Ingest `FOLDER_INGEST_DEFAULT_TIER`, Standard `0`), Chat-Memories `0` (self), KG-Entities aus Chat-Memories die Stufe der Memory, Besprechungen `2` (household). Die Defaults sind bewusst einschränkend: was nicht ausdrücklich geteilt wurde, bleibt beim Eigentümer.

`/brain/review` listet Atome, die der Eigentümer neu klassifizieren sollte — neue Uploads, Entities mit Tier-Konflikten zwischen Relationen, Memories die ein Gate knapp passiert haben. Der Eigentümer kann dort batch-weise Tiers setzen; die Tier-Cascade propagiert auf incidente Relationen.

## Strukturiertes Memory — Kanonisierung & Subjekt

Damit das Gedächtnis nicht nur „flacher Text" ist, traegt jeder konversationelle Fakt ein **Subjekt** (`subject_name` / `subject_entity_id`): über WEN er handelt. Das Retrieval reicht das Subjekt mit und taggt den injizierten Kontext (`- [FACT · <Name>] …`), sodass Fakten über verschiedene Personen strukturell nicht mehr vermischt werden. Das Etikett allein reicht aber nicht: ohne eigenen Namen im Prompt hielt das Modell einen getaggten fremden Namen für den des Nutzers (#1692). Darum nennt der Speicherabschnitt den Nutzer aus seinem **Konto** — nie aus einer Erinnerung — und sagt, dass eine Zeile mit Namen diese Person betrifft. Der Name steht dort aber nur, wenn der Zug ihn braucht (#1801): bei vorhandenen Erinnerungen immer und vor ihnen, ohne Erinnerungen nur bei einer Frage nach dem eigenen Namen — sonst begrüßte die Antwort den Nutzer mit Namen und änderte ihre Länge.

Auf der KG-Seite werden Entitäten **kanonisiert**: Schreibvarianten sammeln sich als `surface_forms` auf der kanonischen Zeile, eine Entität kann mehrere Rollen tragen (`entity_types`, z. B. Person + Musiker), und Relationen halten die Provenienz (`stated_by_user_id` — wer hat es gesagt). Ein periodischer **Reconciler** führt nachträglich entstandene Dubletten zusammen: same-tier mit hoher Ähnlichkeit automatisch, Cross-Tier/Grauzone/Schreibvariante eines Personennamens (`name_typo`, ein Edit innerhalb eines Tokens) als **Merge-Vorschlag** zur Owner-Review (`/brain/review`); ein abgelehnter Vorschlag wird nicht erneut gestellt. Zwei Riegel halten den Abgleicher ehrlich, weil die Einbettung sie nicht sehen kann: Personen mit unverwandten Namen werden gar nicht erst vorgeschlagen, und Entitäten **verschiedener Art** (ein Ort und die dort ansässige Firma stehen im selben Briefkopf und ähneln sich entsprechend) nur dann, wenn die Namen verwandt sind — dann als Vorschlag `cross_type`, nie als stille Faltung. Eine Verschmelzung erhöht nie die Sichtbarkeit (Tier = MIN) — Details in [`CIRCLES.md`](CIRCLES.md#merge-invariante-structured-memory).

---

## Federation — Zweite Gehirne, die sich begegnen

Zwei paarweise verbundene Renfield-Instanzen können Queries über die Circle-Grenze schicken: Nutzer A auf Maschine M1 fragt, Nutzer B auf M2 antwortet aus seinem Second Brain — aber nur mit Atomen, für die B's Circles den Leseranger A enthalten. Details siehe [`FEDERATION_MULTI_PEER.md`](FEDERATION_MULTI_PEER.md). Der Circle-Filter läuft dabei **auf der Responder-Seite** — A bekommt nie zu sehen, was er nicht sehen darf, nicht weil M1 filtert, sondern weil M2 gar nichts anderes zurückgibt.

**Peer-Scope — der Responder-Filter gilt IMMER, auch bei `AUTH_ENABLED=false`.** Der Responder reicht eine `PeerScope(owner_id, tier)` an `PolymorphicAtomStore.query`. Das schaltet den Single-User-Bypass ab (eine `auth_enabled=false`-Instanz „sieht" lokal alles — ein föderierter Peer ist aber nie der lokale Single-User) **und** lässt die Zweige „Owner-Gleichheit" und „expliziter Grant" weg; übrig bleibt `(public) ODER (dieser Eigentümer UND seine bei der Paarung gewährte Stufe)`. Jeder nicht-föderierte Aufrufer übergibt `peer=None` → byte-identisch wie zuvor. Siehe `services/circle_sql.py` (`PeerScope`) + `services/polymorphic_atom_store.py`. 🛑 Hier stand bis 2026-10-27, die `asker_id` des Peers stamme aus `PeerUser.remote_user_id` und kollidiere „in einem Single-User-Haushalt" mit der Owner-ID. Der Haushalt ist seit dem 2026-09-23 auth-on, und die Kollision war nicht hypothetisch, sondern hat am 2026-10-27 die erste echte Paarung zerrissen (F-ID-3 / BL-0135). Im peer-bezogenen Zweig entsteht jetzt gar keine `asker_id` mehr.

---

## Daten-Besitz

Atome gehören immer **genau einem** `owner_user_id`. Es gibt keine geteilten Atome ohne expliziten Grant — das Modell kennt keinen „shared folder" mit Eigentum-am-Ordner. Das hält die Verantwortlichkeit scharf: wer ein Atom löscht, löscht *sein* Atom; was Mitglieder niedrigerer Tiers davon sehen, war nie *ihres*.

**Wem ein eingeliefertes Dokument gehört (#1850).** Ein Dokument aus Ordner, Scanner oder Postfach gehört dem Menschen, an den es ADRESSIERT ist (`INGEST_ADDRESSEE_OWNERSHIP_ENABLED`: Code-Vorgabe aus, in allen Instanzen an): nach Schicht A werden die Empfänger-Fakten exakt gegen Vor- und Nachname der Personen und gegen die Aliasse geprüft, die ein Admin je Person pflegt (Benutzerdialog, z. B. „Familie Muster“ — ein Haushaltsname gilt NUR als Alias, nie aus dem Nachnamen geraten); der erste Adressat wird Eigentümer, weitere erhalten einen Grant; ohne Treffer behält es ein ausdrücklich eingetragener Eigentümer des Zugangs oder Postfachs, nur bei einem Zugang ohne Eigentümer gehört es dem Admin-Konto. Ist der Adressat mehrdeutig (eine Zeile nennt zwei Personen, ein Name/Alias passt auf zwei), bleibt es ebenso dort und ein Admin wählt die Person auf `/brain/review` („Adressat unklar“); die Wahl ordnet das Dokument um und gilt für jeden späteren Lauf. Wissensgraph und Kontaktdaten werden erst NACH der Regel abgeleitet, also beim richtigen Eigentümer. Jeder `admin` erreicht diese Dokumente samt Fakten über einen rollenfolgenden Grant (`atom_permission_grants`, zur Abfragezeit ausgewertet — wer die Rolle verliert, verliert den Zugriff). Ein Ingest-Zugang ohne Eigentümer legt (Auth an) mit aktiver Regel vorläufig beim Admin-Konto ab, mit Admin-Grant ab dem Anlegen; ohne Regel wird er abgewiesen (`no_owner`). 🛑 Haushalt UND xidra setzen `INGEST_ADDRESSEE_OWNERSHIP_ENABLED=true` in ihrer ConfigMap — sonst wird jede Einlieferung eines Zugangs ohne Eigentümer mit `no_owner` abgewiesen (der Haushalts-Scanner hat keinen). Langform: `docs/CIRCLES.md` → *Addressee ownership*.

Konsequenz: bei User-Löschung werden alle Atome des Nutzers kaskadierend gelöscht. `AtomExplicitGrant`-Einträge zu anderen Nutzern ebenso. Dort wo KG-Relations auf gelöschte Entitäten zeigen, werden sie mit-abgeräumt.

---

## Ein Ort für alles — der Wissens-Workspace

Die vier Informationsarten haben historisch je eine eigene Seite (`/knowledge`, `/brain`, `/memory`, `/knowledge-graph`, plus die Fristen-Agenda und die Review-Queue). Hinter dem Flag `wissen_workspace_enabled` (standardmäßig aus) verschmelzen sie zu **einem** `/wissen`-Workspace — denn es ist *ein* Korpus, betrachtet durch verschiedene Linsen:

- **Lens-Leiste** statt sechs Navigationspunkte: Übersicht · Dokumente · Graph · Erinnerungen · Fristen · Prüfen. Jede Linse ist die bestehende Seite, eingebettet (Doppel-Header/Breite entfallen via `LensFrame` + Kontext); Sichtbarkeit pro Linse über dieselben Permission-/Feature-Gates.
- **Lens-bezogene Omnisuche** als Dreh- und Angelpunkt: `scope=lens` lässt die aktive Linse ihre *eigene* Inline-Suche fahren (Dokument-Chunk-Suche, Entity-Tabellenfilter), `scope=everything` legt ein Cross-Source-RRF-Overlay über die `/api/atoms`-Fusion (genau der Weg aus dem Retrieval-Abschnitt oben).
- **Universeller Detail-Drawer**: Klick auf ein beliebiges Ergebnis öffnet typ-spezifischen Inhalt (Dokument→Fakten, Fakt→ObligationRow+Herkunft, Memory→Text, Entity→Name/Typ, Kante→Triple) samt Tier-Edit. Damit Graph-Entities einzeln adressierbar sind, liefert das Retrieval nun **pro-Entity-`kg_node`-/pro-Relation-`kg_edge`-Atome** (statt eines aggregierten Blocks); der String-Kontext für den Agenten bleibt unverändert.

Alte URLs leiten (mit `?search`/`#hash`) in die Linsen um; ist das Flag aus, bleibt die flache Navigation unverändert. Code-Detail: Abschnitt „Unified Wissen workspace" in `CLAUDE.md`.

---

## Siehe auch

- [CIRCLES.md](CIRCLES.md) — Zugriffsebenen-Modell, Datentabellen und Retrieval-Filter im Detail
- [FEATURES.md](FEATURES.md) — Einzel-Feature-Beschreibungen (RAG, Memory, KG)
- [ACCESS_CONTROL.md](ACCESS_CONTROL.md) — RPBAC-Schicht darunter (Authentifizierung + Rollen)
- [FEDERATION_MULTI_PEER.md](FEDERATION_MULTI_PEER.md) — Cross-Instance-Queries über die Circle-Grenze

---

## Background moved from CLAUDE.md (2026-09-20)

Developer-facing detail that used to live in the `CLAUDE.md` section "Circles v1 (access tiers)". The invariants for
editing this code are in `.claude/rules/documents-facts.md` and `.claude/rules/obligations.md`; this section keeps the
history, the tooling and the frontend wiring.

### Generated document titles

- `services/schicht_a_extractor.generate_document_title(facts)` synthesizes a short human title (issuer + type + date,
  inferring the doc type from context) via one LLM call. It is stored in `documents.generated_title` (migration
  `pc20260611`).
- The Schicht A ingest hook sets it best-effort after the facts commit. No facts means no title AND no document
  date; the hook then logs `Schicht A: doc N produced no facts (error=…)` (counts only) and there is NO automatic
  retry — the document stays untitled until it is re-extracted (reindex). Until 2026-10-31 that exit was silent
  (xidra doc 669 could not be traced).
- `GET /api/knowledge/documents` returns `display_name = generated_title → title → filename`; the `/wissen/dokumente`
  (+ `/knowledge`) list renders it.
- Existing documents are titled by `bin/backfill_document_titles.py` (`--dry-run` / `--commit`; works off stored
  facts, no re-OCR). The hook is gated by `schicht_a_extraction_enabled`; the backfill only needs a chat model.

### Document date — why the derivation is this strict

- `documents.document_date` (Date, migration `pc20260831`) is the document's OWN date (invoice / letter date),
  distinct from `created_at` (the import). It is derived at Schicht-A extraction by
  `services/document_date.derive_document_date` and is always a full date.
- Before 2026-09-15 the derivation took the first parsable date out of ANY fact. That dated household documents up
  to a year ahead (an obligation's excerpt, a validity end, next year's instalment period) and silently mis-dated
  others with a past deadline.
- The kind sets come from the kinds the extractor actually emits, including the date kinds the first cut left
  unranked (both instances measured, names/counts only).
- The Simba booking period (`simba_ingest_review._document_period`) uses the same helper.
- A Simba upload without an answer (timeout, broken connection) is not a failure: the proposal stays `uploading`, cannot be sent again, and the task "Simba-Übertragungen ohne Antwort klären" (`services/simba_upload_outcome.py`, every 2 minutes) looks it up in the portal. Found = uploaded; not found proves nothing (the portal's list may not have loaded) and stays open for the next run. After 15 minutes the owner can settle it on `/brain/review`: in Simba, or not in Simba and therefore pending again.
- Ranking: explicit document-date kinds (`rechnungsdatum`, then `belegdatum`/`dokumentdatum`/`ausstellungsdatum`)
  are trusted even AHEAD of the import (a pre-dated invoice); event/period kinds (`leistungsdatum`/
  `transaktionsdatum`/`leistungszeitraum` …) and the title's date only up to `created_at` + 7 days, below the
  shortest common payment term.
- The canonical key (`_canonical_kind`) drops separators, strips a trailing 1–2 digit enumeration (a 4-digit year
  tail like `rechnungsdatum_2024` stays a different fact), folds `datum_X`→`Xdatum`, `X_vom`→`Xdatum` and a linking
  `s` before `datum` — so `Rechnungs-Datum`/`rechnung_datum`/`datum_rechnung`/`rechnung_vom` keep their rank.
  Deliberately not folded: `_am` (`faellig_am` is a deadline; document-date `_am` forms are explicit entries);
  `zahlungsdatum`/`payment_date` and bare `stichtag` stay unlisted (the import-relative limit cannot tell an old
  document's due/debit date from a real date).
- What counts as a date (`parse_full_date`): ISO, numeric D.M.YYYY, or a day with a German/English month name, full
  or abbreviated ("15. Dezember 2026", "15-Dez-2026", "December 15, 2026"; #1837 — before, such explicit facts were
  skipped and the document stayed undated). A numeric date in the same string wins, so every string the old parser
  read keeps its result. A month without a day ("Dezember 2026") is no date: it falls through, never to the 1st.
  Month-name dates in titles meet the same 7-day limit, so a due date written that way is still rejected.

### Document-date backfill tooling

- `bin/backfill_document_dates.py` fills NULL dates.
- `--rederive` (core: `services/document_date_backfill.py`) re-derives documents that already have a date:
  - `--scope future` (default) — documents dated more than the tolerance after import;
  - `--scope all` — every dated document; this also repairs a past deadline that was taken as the date.
  - It writes only where the result differs (idempotent), is a dry run unless `--commit`, and prints ids plus
    `unchanged` / `changed_earlier` / `changed_later` / `cleared`.
- `--paperless-ids-out FILE` writes the Paperless ids of CHANGED documents for the follow-up
  `bin/backfill_paperless_metadata.py --mode created-date`.
  - **Cleared** documents (date now NULL) are listed separately and must not be handed to that follow-up: it sources
    `created` from `document_date` and skips NULL, so Paperless keeps its current date.
  - Caveat: the follow-up only PATCHes where Paperless `created` still equals `added`. A document whose `created` an
    earlier run already set to the old wrong date is reported `skipped_not_consume_date`, not corrected.

### List sort + integration icons

- `GET /api/knowledge/documents` takes `sort` (`name`|`imported`|`document_date`) + `order`. The recency branch sorts
  the full set in SQL (`rag_service.list_documents`, `NULLS LAST`); the `q`-search branch page-sorts the returned
  relevance page. Under auth without `kb.all` and without a KB id the recency branch lists only the documents the
  caller may reach (the search gate's document filter, applied before pagination; `docs/CIRCLES.md`).
- The response also carries `document_date` and `in_paperless` (`paperless_document_id` present OR
  `paperless_state='done'`). `paperless_url` (built from the Paperless id) is served under auth only to a caller
  with `mcp.paperless.read` (`services/paperless_visibility.py`); `in_paperless` is a status without the id and
  stays for everyone who sees the document. `paperless_link_withheld` (no id) is true when the document is filed
  but the link was withheld — so the client does not mistake it for a duplicate without an id.
- Frontend `/wissen/dokumente` (`pages/KnowledgePage.tsx`): a sort-button bar (Name / Importdatum / Dokumentdatum; the
  active arrow toggles asc/desc) plus per-row integration status icons (`Archive` = Paperless, green = present /
  muted = absent).

### Document search by name/content

- `GET /api/knowledge/documents?q=` is a ranked hybrid document search — always-on, no flag, a bare `q` param on the
  existing list route. A document is reachable by its NAME (incl. the synthesized `generated_title`), its Schicht-A
  FACTS or its CONTENT, regardless of the 100-newest recency window the plain list shows.
- The concrete gap it closed: a re-ingested document dedups against an old KB copy that sits far down the id order
  and was otherwise unreachable in the UI.
- `services/document_search.py::search_documents` runs three candidate signals — NAME (`documents.search_vector` FTS
  via `ts_rank` + an ILIKE partial-token fallback), FACTS (`DocumentFactRetrieval`), CHUNKS (`RAGRetrieval`) —
  RRF-fuses them (`rag_hybrid_rrf_k`) and applies ONE circle-visibility gate on the fused ids (D2 —
  `document_chunks_circles_filter`). With `gate_available = not enforce_circles or postgres`, a leak is structurally
  impossible even in an unsupported auth-on-against-sqlite config. 🛑 `enforce_circles` carries **no default** since
  2026-10-28 — the route passes `settings.auth_enabled`, and omitting it raises instead of silently enforcing: when
  F-ID-3 dropped the argument, the inherited `True` reduced every auth-off result to the public rung. It means only
  "apply the circle filter at all" and is NOT the federation switch of the same name (that is `circle_sql.PeerScope`).
- Migration `pc20260829_documents_fts` adds the GENERATED multilingual `documents.search_vector`
  (`build_generated_tsvector_expression` over `generated_title || title || filename`) + a GIN index built
  `CONCURRENTLY`.
- Frontend: the `/knowledge` (+ `/wissen/dokumente`) search box drives it debounced
  (`useKnowledgeDocumentsQuery({q})`), suppressed only under the unified workspace's `everything` omniscope.
- **PR2 (deferred):** federated document search across Paperless.

### Per-fact tier override — UI and scope

- A `document_fact` can carry a tier independent of its parent document (e.g. a public issuer on an
  otherwise-private document).
- The Wissen detail drawer's TierPicker sets the override and surfaces a reset action
  (`AtomService.reset_fact_tier`, `POST /api/atoms/documents/facts/{id}/reset-tier`, owner-only); `FaktenPanel` shows
  a read-only override marker.
- Carry-over across re-extraction needed no new column (it reuses `tier_overridden`); before it, a re-ingest /
  re-OCR silently reset a deliberate override to the document tier.
- The addressee rule's move to the person a document is addressed to (#1850) keeps overrides sticky
  (`rehome_document(reset_fact_overrides=False)`); only a manual cross-owner move resets them (#1460).
- The per-document advisory lock (`_reindex_lock`, NS `0x5341`) exists so two overlapping re-extractions of one
  document cannot both leave their new set behind (duplicate facts).
- The hook holds NO database session while the model reads the document (minutes, one call per page): it reads
  the document (and checks it has an owner), commits and gives the connection back, and opens a fresh session for the
  storage, which re-reads the document and takes tier and owner from THAT read — a document made private meanwhile
  gets facts no more visible than itself. A document deleted meanwhile stores nothing (INFO line, counter
  `HOOK_COUNTERS["document_deleted_during_extraction"]`).
  Before (#1742 review), the session sat idle in a transaction for the whole extraction.
- Every fact is fitted to its `document_facts` row before it is written (`fit_fact_columns`, in `_store_fact`): an
  amount `Numeric(14,2)` cannot hold (an IBAN or reference read as a sum) is dropped and the fact kept
  (`amount_out_of_range`), a string longer than its column is cut (`column_clipped`), a NUL character (Postgres
  refuses it in text) is removed from every string field (`nul_stripped`); all counted in
  `HOOK_COUNTERS`, INFO line without content. Before, one such fact failed the flush and the document kept no facts.
- A re-extraction whose LLM step failed (`SchichtAResult.error`: outage / timeout) holds only the deterministic
  subset. Since 2026-10-31 the hook then KEEPS the prior fact set, generated title and document date (WARNING
  `Schicht A: doc N re-extraction incomplete; kept the existing K fact(s)…`, id and count only) instead of replacing
  them with that subset; before, a reindex during an outage downgraded the document for good. A FIRST extraction
  with an LLM error still stores the deterministic facts (nothing to keep). The next successful reindex refreshes.
- Since 2026-11-01 that keep is limited to the LLM facts, title and date: the deterministic layer DID run on the new
  text (a reindex after audit re-OCR / VLM fallback exists to get cleaner text), so the prior `source='deterministic'`
  facts are replaced by the fresh ones (`_refresh_deterministic_facts`). A fresh fact with the same
  `_fact_identity_key` as a prior one keeps that ROW unchanged (id, atom, tier, per-fact override) instead of
  delete + insert; an unmatched fresh fact is written at the document tier, an unmatched prior one purged after the
  commit. WARNING `… kept N LLM fact(s), title and document date; deterministic facts: K kept, A added, R removed`
  (id and counts only). An EMPTY fresh deterministic set keeps everything, like a successful run with zero facts
  (owner decision 2026-11-01): WARNING `… re-extraction incomplete and found no deterministic facts; kept the existing
  K fact(s), title and document date`. Before, the old regex identifiers from the possibly garbled text survived even
  when the new text read different ones, and a document whose LLM step always failed stayed frozen.

### Meter facts — fixed labels and a linkable value (#1742)

- **Why:** the extraction left the label to the model, so the same datum arrived as `zaehlerstand`,
  `zaehlerstand_neu`, `zaehlerstand_ende`, `ablesung_beginn` … (household, 2026-12: 9 of 363 documents carried
  meter-like facts, under 14 different labels), and a fact row has no column that ties a reading to its meter and
  its date. A consumer would have had to re-read the document.
- **Convention, no schema change** (`services/meter_facts.py`, both ends in one module):

  | kind | bucket | `value` | `normalized_value` |
  |---|---|---|---|
  | `zaehlernummer` | `identifier` | the number as printed, e.g. `1 EMH 00 1234` | whitespace-collapsed: `1EMH001234` |
  | `zaehlerstand` | `universal` | the reading as printed, e.g. `12.345,6 kWh` | `meter=1EMH001234;reading=12345.6;unit=kWh;date=2024-12-31;role=end;medium=strom` |

  `reading` (plain decimal) and `role` (`start` \| `end` \| `unknown`) are always present; `meter`, `unit`, `date`
  (ISO) and `medium` (`strom` \| `gas` \| `wasser` \| `waerme`) only when the document states them. Fields are
  `;`-separated in that fixed order. One fact per reading — several meters and several readings are several rows.
- **Who writes it:** the prompt (`prompts/schicht_a_extraction.yaml`, block „Zaehler") asks for the two fixed kinds
  only when the document explicitly states a meter, and for the extra keys `meter`, `reading_date`, `unit`, `role`,
  `medium`, `reading` on a reading; consumption, prices, costs and amounts stay ordinary facts and the block says
  so (measured, see below). The model never writes the normalized string: `_facts_from_payload` builds it with
  `compose_reading` and fixes the bucket of both kinds. Every other kind is mapped as before. The JSON schema example
  carries no meter entry on purpose (an example there is what a small model copies into documents without a meter).
  The block is short on purpose — the condition, the "stay ordinary facts" sentence, one shape line per kind and
  the fixed labels in words ("zaehlerstand" for every reading incl. start/end, no variants; "zaehlernummer" for
  old/new meters and every medium; one fact per meter / per reading — without these three lines the fixture eval
  had the label drift back and missed the readings of three fixtures) —
  and `document_language` is the LAST key of the schema, so the answer starts with obligations and facts as before:
  every document pays for the block, and a noise run on short documents (3 reps) had the 23-line block below the
  old prompt on amounts and identifiers in 2 of 3 reps. A test caps the block at 11 lines (the eleventh is the
  consumption line, below).
  No feature flag (owner decision 2026-12-15): this is how the extractor works.
- **Who reads it:** `parse_meter_facts(facts)` returns `Meter` / `MeterReading` records plus a `skipped` count. It
  takes the facts the caller fetched with `DocumentFactRetrieval.facts_for_document(document_id, asker_id=…)` and
  never queries on its own, so it cannot show more than the asker may read. Facts of two documents raise.
- **The document's language decides how a number is read.** The prompt language (`lang`, the instance default) says
  nothing about the document, so the model states `document_language` (ISO 639-1, determined from the document text)
  in its answer. A printed number whose single separator is followed by exactly three digits (`12.345`, `1,234`) can
  be a decimal or a thousands mark:
  - `de` (also `de-AT`, `de-CH`): `.` groups, `,` is the decimal sign — `12.345` is 12345.
  - `en`: the reverse — `12.345` is 12.345, `12,345` is 12345.
  - any other or no language: the strict rule — normalized only when the model's numeric `reading` equals one of
    the two readings of it.
  - language rule and the model's `reading` contradict each other: stored verbatim, `normalized_value` NULL, counted.
  An unambiguous print (`12.345,6`, `12,345.6`, `123.4`) is read as it stands in every language. The language is not
  stored: it is used during the mapping only (see „open points").
- **Nothing is guessed.** A reading that names no meter stays without one, even when the document has exactly one
  meter. A meter number containing `;` or `=`, a unit with a blank, an unknown medium are dropped, not repaired.
  Every reading left without a normalized form is logged as a count by reason
  (`reading_ambiguous` / `reading_contradiction` / `reading_split_number` / `reading_several_numbers`, and one
  `reading_malformed_<branch>` per branch that finds no number: `not_text`, `no_digit`, `sign`, `date_like`
  (d.m.yyyy), `grouping`), never with its content (`ExtractionRun.unreadable_readings`). A number that WAS read
  with text behind it that is no unit is counted as a note, not a reason (`read_with_trailing_text` /
  `read_with_trailing_digits`, `ExtractionRun.reading_notes`) — the value stands; the counters exist to see
  what the model sends along before any parsing is loosened or tightened.
- **A unit is no meter number.** A `meter` that holds only a unit token (`m3`, `m³`, `kWh`, `MWh`, `Wh`, `l`,
  `Liter`, `cbm`, `GJ` — case, blanks and the superscript ignored) is taken as no meter, and as the unit when the
  reading has none of its own; counted as `read_with_meter_is_unit`. The fixture eval had the model put `m3` into
  `meter`, which tied both readings to a phantom meter "m3". An id that merely starts like a unit (`M3-4471`)
  stays a meter.
- **Drifted labels are folded back** (`fold_meter_kind`, in the mapping, so before grounding, the sole-meter rule
  and the merge — a folded copy collapses with its fixed-label twin): only `^zaehler(nummer|stand)_(suffix)$` with
  the closed suffixes `alt neu start anfang anfangsstand ende end endstand vorjahr aktuell` (the de and en prompts
  use the same German keys; nothing else is folded — `zaehlerstandsdifferenz`, `zaehlernummer_xyz`, `verbrauch`
  stay). The suffix sets the role only when unambiguous (`start`/`anfang`/`anfangsstand` → start,
  `ende`/`end`/`endstand` → end) and only when the model gave none; `alt`/`neu`/`vorjahr`/`aktuell` decide no role —
  on a meter exchange `zaehlerstand_alt` is usually the OLD meter's final reading, an end. **Compound labels**
  (fixture eval, meter exchange: all four readings came as `zaehlerstand_alt_start` … `zaehlerstand_neu_ende`)
  fold too: exactly one era part (`alt neu vorjahr aktuell`) and one boundary part (the start/end suffixes), in
  either order; the boundary part sets the role (model role still wins), the era part is only counted.
  `zaehlerstand_alt_neu`, `zaehlerstand_alt_xyz`, `zaehlerstand_ende_differenz` stay. The kind is read up to 64
  characters, folded, then clipped to the stored 32, so `zaehlerstand_vorjahr_anfangsstand` folds as well.
  Counted per suffix class (`ExtractionRun.kind_folded`: `start` / `end` / `no_role` / `compound`;
  `kind_folded_*` in the live run).
- **Consumption and meter facts carry no money amount** (#1812, `is_quantity_kind`): the model sometimes put
  `{"currency": "EUR"}` on a `verbrauch_strom` (fixture eval for the meter exchange), and EUR is a valid code, so
  2.720,5 kWh would have been stored and shown as 2.720,50 €. The mapping drops the amount (value and currency) on
  `zaehlerstand`, `zaehlernummer` and every consumption label — any kind containing `verbrauch`, `consumption` or
  `usage` (so drift like `gesamtverbrauch_kwh` or `stromverbrauch` too) that names no money (`kosten`, `betrag`,
  `preis`, `gebuehr`, `abschlag`, `cost`, `charge`, `fee` …) — unless the printed value itself names a currency
  (`33,82 €` under `verbrauch_strom` stays money). The printed value always stays. Counted as
  `amount_dropped_quantity`. Rows stored before the fix keep their amount until the document is re-extracted.
- **Consumption: a label convention, not a fixed kind.** Consumption stays an ordinary fact; the block names its
  label `verbrauch_<medium>`, on a meter exchange one per meter as `verbrauch_<medium>_alt` /
  `verbrauch_<medium>_neu`, and a total the document prints as `verbrauch_<medium>_gesamt` — never the compound
  `gesamtverbrauch`. Why: without the line the fixture eval had the meter-exchange total as `gesamterbrauch` (the
  "v" missing) in 4 of 4 reps — a kind no "Verbrauch" search reaches (`search_vector` covers the kind) — while the
  per-meter consumption came under drifting labels (`verbrauch_alt` / `verbrauch_strom_alt`). The `verbrauch_`
  prefix keeps every consumption fact in one family. `_alt` / `_neu` are for an exchange only; several meters of one
  medium side by side keep free labels. **No fold:** a misspelled label is not corrected (that is either a fuzzy
  guess or a list of the one typo seen). **No derivation** (end minus start): it is not exact — a converter meter
  multiplies by its Wandlerfaktor, gas is billed in kWh = m³ × Zustandszahl × Brennwert, a rollover meter goes
  negative, a reading may be estimated — and a derived fact has no verbatim excerpt to ground it. The printed value
  is the fact; the fixture `zaehlerwechsel` pins the total and both per-meter values. **Placement is measured:**
  the line stands AFTER the fixed-label lines and ends with "the readings stay `zaehlerstand` with `meter`". In front
  of them, the `_alt` / `_neu` suffixes spilled onto the readings (`zaehlerstand_alt_start` …, 2 of 2 reps) and one
  rep dropped every reading's `meter` (readings 0/4). After the move (2 reps, all fixtures): total and both
  per-meter values 2/2, readings 4/4 with meter, date, role and unit, no other fixture lost a keep family. Those
  runs checked the VALUES only (the keep match is a label substring); the labels themselves are checked since the
  fixture names each family's convention `kind` (`misnamed`, a trailing `!` in the keep column): 2026-12-20, 3
  reps on the production model, all three under `verbrauch_strom_gesamt` / `_alt` / `_neu`, keep 6/6 without `!`. The era
  suffixes on the meter kinds of an exchange (`zaehlernummer_alt`, `zaehlerstand_alt_start`) still come in part and
  are folded back by `fold_meter_kind` (below).
- **A reading without a meter takes the document's ONLY meter** (`assign_sole_meter`, before the merge across
  windows): only when the document names exactly one distinct meter — its `zaehlernummer` facts plus every meter a
  reading names, all admitted by grounding — and the reading's medium and unit do not contradict that meter's
  medium (known when the readings naming it agree on one; `kWh` measures no water, `m3` no electricity). With no
  meter or two, nothing is assigned. Counted as `reading_meter_inferred` (`meter_inferred` in the live run). Why:
  the fixture `geschaetzter-stand` lost both readings' meter in two of two reps once the unit was (correctly) no
  longer taken as one.
- **Which number is the reading.** The value starts with it, or carries a label in front of its ONLY number
  (`Stand: 4567`, `Zählerstand neu 12.345,6 kWh` — the model often sends the label along). A label with several
  numbers (`Stand 2024: 12.345`, a date in front) is `several_numbers`; a blank used as thousands mark
  (`12 345,6`, 1–3 digits, blank, exactly 3 digits) is `split_number` — it used to be read as 12, silently. A
  sign in front makes it no reading. The model's numeric `reading` is a hint only: a value that is unambiguous
  on its own is normalized without it.
- **Limits:**
  - Only NEWLY extracted documents follow the convention. Existing facts keep their old labels until the document is
    re-extracted; the existing path for that is the per-document reindex (`POST /api/knowledge/documents/{id}/reindex`,
    the `user_reindex` worker task — rebuild including Schicht A; the new chunks replace the old ones in one transaction, a failed run keeps them). For a list of documents, code that acts for a person (a plugin)
    calls `services.fact_reextraction.request_fact_reextraction(db, user_id, document_ids)` (#1849, see "Re-extraction
    seam" below); there is no user-facing bulk button. `internal.reindex_documents` only covers documents without a
    searchable chunk. Older `zaehlernummer` facts are
    read as they are; older reading labels are not.
  - A local model may still miss a reading, use another label, attach a reading to the wrong meter or state the
    wrong language. The mapping checks the form, not the truth; `excerpt` remains the trust anchor, and a consumer
    should present these values as a pre-fill to confirm, not as a record. Whether the model honours the block is
    MEASURED, not assumed: `bin/measure-meter-facts.py` (below).
  - Whether a reading was estimated has no field. A meter's medium comes from its readings and only when they
    agree; a `zaehlernummer` fact alone carries none.
- **Open points:** `document_language` is not persisted. A column on `documents` would let the amount parser, the
  document date and the search use it and would make a wrong language visible in the UI; it needs a migration and
  was left out on purpose. `_parse_amount` still reads a STRING amount with one mark and three digits (`"1.234"`)
  as 1.234 — the prompt asks for a JSON number there, so a string is ambiguous between the print and the JSON form.

### Lease facts — fixed labels behind a flag (#1847)

- **Why:** the rental plugin assembles a utility-cost statement draft from documents. A lease left to the open
  extraction arrives under drifting labels (`mietbeginn`, `beginn_mietverhaeltnis`, `vertragsbeginn` …) and with
  the numbers a draft needs (area, prepayment, consumption share) only as printed text. As for meters, the core
  fixes the labels and folds the data into `normalized_value`; the plugin never reads document text.
- **Flag:** `SCHICHT_A_LEASE_FACTS_ENABLED` (default `false`). Off, the system prompt is the file's `system` key
  byte for byte and the mapping is untouched — lease labels stay free labels. On, `_system_prompt` inserts the
  file's `lease_block` in front of the line `lease_block_before` names (right after the meter block, before the
  language section) and the mapping applies the convention below. The block is conditional in its wording ("only if
  the document is a lease or an amendment to one"): the MODEL decides, there is no keyword pre-gate. Every document
  pays for the block's characters (`bin/measure-lease-facts.py` prints how many), so it is measured before an
  instance switches it on. Documents extracted before carry no lease kinds until they are re-extracted.
- **Re-extraction seam for plugins** (`services/fact_reextraction.py`, #1849). `request_fact_reextraction(db, user_id,
  document_ids)` enqueues the same `user_reindex` task as the reindex route for every listed document that `user_id`
  may WRITE (`knowledge.check_document_access(..., "write")`: atom owner, KB owner, KB share with write, `kb.all`;
  auth off: all). The caller injects `user_id` from the session or turn, never from a model parameter. Result per id,
  input order, a repeated id counted once, each id in exactly one list: `enqueued`, `already_queued` (already
  `pending`/`processing`), `not_reindexable` (writable but owned by a PDF split), `refused` (no write access OR no
  such document: indistinguishable), `failed` (the enqueue failed; the document stays as it was). The status check
  and the flip to `pending` run under `SELECT … FOR UPDATE` held across the XADD, so concurrent callers enqueue a
  document once; enqueue-then-flip leaves nothing stranded `pending`. No cap: the ids go through in batches of
  `BATCH_SIZE` (100) per locked transaction, and the function COMMITS the caller's session once per batch. No worker
  heartbeat → `DocumentWorkerUnavailableError` before any document is looked at. An error inside a batch rolls that
  batch back and raises `FactReextractionInterrupted` (a `RuntimeError`, original error as `__cause__`) whose
  `result` keeps the earlier batches' lists; an id of the failing batch already queued counts as `enqueued` (the worker
  runs a queued task whatever the row says), every id not handled yet as `failed`. Logs carry ids and counts only. No
  flag of its own: nothing in the core calls it; a plugin gates its own caller — and calls it only while the fact flag
  the re-extraction is for is ON (`SCHICHT_A_LEASE_FACTS_ENABLED` / `SCHICHT_A_BANK_TRANSACTIONS_ENABLED`): the reindex
  rebuilds chunks and re-runs the whole post-ingest chain regardless, so with the flag off it pays a full reindex per
  document for no new fact.
- **Convention, no schema change** (`services/lease_facts.py`, both ends in one module). All nine kinds go to the
  `universal` bucket whatever category the model picked; parts are `;`-separated in this fixed order and present
  only when known:

  | kind | `normalized_value` |
  |---|---|
  | `mietvertrag_partei` | `role=vermieter\|mieter` |
  | `mietobjekt` | `unit_label=<as printed>;floor=<as printed>` |
  | `wohnflaeche` | `area_sqm=<decimal>;scope=wohnung\|nutzflaeche\|gesamt` |
  | `mietbeginn` / `mietende` | `date=<yyyy-mm-dd>` |
  | `personenzahl` | `persons=<integer>` |
  | `vorauszahlung` | `amount=<decimal>;art=betriebskosten\|heizkosten\|gesamt\|pauschale;valid_from=<yyyy-mm-dd>` |
  | `umlage_betriebskosten` | `scope=betrkv_alle\|liste\|pauschale;items=<n,n,…>` (§ 2 BetrKV numbers 1–17) |
  | `heizkosten_verbrauchsanteil` | `percent=<decimal>;part=heizung\|warmwasser` |

  The `amount` column of a `vorauszahlung` keeps the model's amount as for any fact; a money amount on an area, a
  person count or a percentage is dropped (`amount_dropped_quantity`).
- **Nothing is guessed** (`compose_lease_fact`): a number only when the printed value holds ONE number, or the
  model's own number equals the reading of exactly one of several (`2 Erwachsene, 1 Kind` gives no person count;
  `150,00 EUR ab 01.01.2024` gives 150.00 only with the model's amount); `1.250` by the document language as for
  meters. A start/end date the model states must be the date printed in the value; a printed date alone needs a
  four-digit year (`01.03.98` is no 2098). Tokens outside the closed lists are dropped; an item list with one entry
  that is no § 2 BetrKV number is dropped whole. Counted by reason (`ExtractionRun.lease_unread`, content-free).
- **Grounding of parts** (`ground_lease_parts`, at admission): a `unit_label` / `floor` must occur in the text, a
  `date` / `valid_from` must be a date printed in it — so a lease is never tied to a phantom flat or a computed
  date (`ExtractionRun.lease_parts_dropped`).
- **Drift:** `fold_lease_kind` folds a CLOSED list of variants (`vermieter` → party with `role=vermieter`,
  `mietbeginn_datum`, `betriebskostenvorauszahlung` → `art=betriebskosten`, umlaut spellings …); a label implies a key
  only where unambiguous (`nebenkostenvorauszahlung` names no `art`). Generic contract labels (`vertragsbeginn`,
  `vertragspartei`) stay. The model's own key wins. Counted per target kind (`ExtractionRun.lease_folded`).
- **Identity:** a lease kind's normalized form is no identity (`role=mieter` for every tenant, `unit_label=Nr. 3`
  for two houses). The window merge and the tier-override carry-over therefore key a lease fact on its normalized
  form AND its printed value (`lease_facts.identity_text`): two tenants on two pages stay two facts, and an override
  of one party is never carried to the other. A value quoted differently on a second reading stays a second fact —
  a visible duplicate instead of a silently lost party.
- **Lease kinds ≠ a lease:** with the flag on, lease kinds also appear on documents that are no lease — a utility
  statement prints the prepayment (`vorauszahlung`), the area, the persons, and drifted labels such as `vermieter`
  are folded whatever the document is. "This document has lease kinds" never means "this document is a lease".
  The prompt says so explicitly (a Betriebskosten-/Nebenkostenabrechnung, an invoice or a letter that mentions a
  lease is NO lease), but qwen3.6 still answered the utility-statement control with `vorauszahlung`,
  `umlage_betriebskosten` and `wohnflaeche` in 3 of 3 reps (2026-12-21). So the READ end decides:
  `parse_lease_facts` yields records only when the document's facts carry a lease's own anchor — a `mietbeginn`, a
  `mietobjekt` or a party of any role or none (an amendment or rent increase may name only the tenant; a generic
  label such as `mietvertragspartei` folds to a party without role) — the same rule the rental plugin's draft
  applies; otherwise it returns empty lists and counts the readable lease-kind facts in `LeaseFacts.not_a_lease`.
  Prepayment, area, persons and cost list alone never anchor: a utility statement prints them too. (A first
  version demanded a start or both roles and dropped real amendments naming only the tenant — review of c96b7702.)
- **Pacht is a lease:** a commercial lease (Pachtvertrag, e.g. a Gaststaette) uses the same kinds — the prompt
  says Verpaechter = `vermieter`, Paechter = `mieter`, Pachtbeginn = `mietbeginn`, and the Pachtzins (like the
  rent) is no `vorauszahlung`; the role words `verpaechter(in)` / `paechter(in)` and the labels `verpaechter`,
  `paechter`, `pachtbeginn`, `pachtende`, `pachtobjekt`, `pachtsache` fold to the lease roles and kinds. The
  fixture `pachtvertrag-gaststaette` measures it.
- **Who reads it:** `parse_lease_facts(facts)` over facts the caller fetched with
  `DocumentFactRetrieval.facts_for_document(document_id, asker_id=…)` — it never queries. Every record is kept
  (two printed start dates are two records; which applies is the caller's question); a lease-kind fact without the
  datum its kind needs is counted in `skipped`, the records of a document without a lease anchor in
  `not_a_lease`. Facts of two documents raise.
- **Parties:** the prompt asks for ONLY the name, one fact per person — qwen3.6 had appended the address
  ("Erika Beispiel, Musterweg 5, …") and joined two tenants into one entry ("Max Muster und Moritz Muster, bisher
  wohnhaft …"), 1 of 9 parties found.
- **Measuring:** `bin/measure-lease-facts.py` (same conventions as the meter script: `--url` / `--model` without
  default, `--dry-run`, `--json-out`) runs the real extractor on invented documents
  (`bin/extraction-cases/lease-documents.json`: a lease, an amendment raising the prepayment, and two negative
  controls — a utility statement and an electricity bill that must yield NO lease record) with the flag on and off,
  and prints found/expected per lease class, lease records on the controls, drifted labels and the non-lease `keep`
  families against the flag-off run, plus `gated`: lease-kind facts the read end refused for want of an anchor.
  **Measured 2026-12-21 on qwen3.6, 3 reps:** before the fix, parties 1/9 on the lease (address appended, two
  tenants joined) and 2–3 lease records on the utility-statement control in every rep. After it: parties 3/3 and
  2/2 in every rep, all other classes complete, no lease record on either control (the model still emits 2–3 lease
  kinds on the utility statement; the read end gates them), `keep` equal to the flag-off run. With the widened
  anchor and the Pacht fixture (final run, 3 reps): lease 3/3 parties, amendment 2/2, Pachtvertrag 2/2 parties,
  area, start, end, both prepayments and the cost list in every rep, both controls 0 lease records, `keep` equal
  to flag off. Seen in between: the amendment's contract date (`Mietvertrag vom 15.01.2019`) as `mietbeginn` in 1
  of 3 reps (not in the final run), and an invented item list 1–7 next to `betrkv_alle` on the Pachtvertrag —
  `betrkv_alle` now carries no item list (it means every cost type).

### Bank bookings — one fixed-kind fact per booking of a statement (#1848)

- **Why:** a utility-cost statement needs the prepayments a tenant actually PAID, and those stand on the
  landlord's bank statements. An open extraction answered a Kontoauszug with free facts (`umsatz_1`,
  `gutschrift_maerz` …) that no code can sum. Owner decision 2026-12-20: in scope, from **PDF statements only**
  (no CAMT/CSV import).
- **Dark by default:** `SCHICHT_A_BANK_TRANSACTIONS_ENABLED=false`. The block is a separate key `bank_block` in
  `prompts/schicht_a_extraction.yaml` that `services/schicht_a_extractor.py::_system_prompt` inserts in front of the
  line `bank_block_before` names (the language section, after the lease block when both are on) only with the flag
  on — off, the prompt the model receives is the `system` key byte for byte, and the mapping takes the generic path
  exactly as before (a `buchung` the model offers on its own stays a free fact). The window size counts the block
  (`_prompt_chars`).
- **One prompt function for both blocks:** `_system_prompt(lang, lease_facts=…, bank_bookings=…)` collects the
  enabled blocks in a fixed order (lease, bank), each in front of its anchor, both before the JSON schema; with
  neither on it returns `system` unchanged. The flags are read ONCE per document into `ExtractionRun.lease_facts` /
  `bank_bookings` and passed to the prompt, the window size and the mapping (`_facts_from_payload`), so one document
  never sees two flag states. Mapping order: meter fold, lease fold (only for a label the meter fold left alone), bank
  fold, then the 32-character column width.
- **Convention, no schema change** (`services/bank_facts.py`, both ends in one module):

  | kind | category | `value` | `amount_value` | `normalized_value` |
  |---|---|---|---|---|
  | `buchung` | `universal` | the amount as printed, e.g. `120,50 S` | signed: `-120.50` | `{"amount":"-120.50","booking_date":"2024-03-04","counterparty":"Stadtwerke Musterstadt","currency":"EUR","purpose":"Abschlag","sign":"printed","value_date":"2024-03-04"}` |

  Compact JSON with sorted keys — not `key=value;…` like the meter form, because a counterparty or a purpose is
  free text holding any separator. `amount` and `sign` are always present; `sign` says where the sign came from:
  `printed` (a `-`/`+` in front of or behind the number, `S`/`H`, `Soll`/`Haben`, `DR`/`CR`), `column` (the debit
  or credit column the amount stands in, read from the layout at grounding) or `model` (the model's signed number). No counterparty IBAN is asked for
  or stored.
- **Nothing is guessed:** the magnitude comes from the PRINT (an ambiguous `1.234` by the document language, as for
  meter readings); a print with a debit AND a credit mark (`sign_contradiction`), no sign anywhere
  (`sign_unknown`) or a zero amount leave no normalized form (counted as `booking_<reason>`). The print's sign wins
  over the model's number, counted as `sign_model_disagreed`.
- **Grounding of the parts — in the booking's OWN line** (`ground_booking_parts`, in the extractor's `_admit`): the
  fact itself is admitted as every fact (value or excerpt in the text; the amount unsigned). A statement lists many
  bookings, so a part found ANYWHERE in it may belong to another one (amount of one line, counterparty of the next =
  a phantom booking). The parts are therefore grounded against the booking's own line(s): the smallest run of
  consecutive lines that holds the verbatim excerpt (the prompt asks for the booking line); of several such runs
  (a standing order printed every month) the one holding the amount and most parts. The amount must stand there —
  as a number, or as the verbatim print (a column layout like `Ref 03      180,00 H` collapses to `03 180,00`,
  which the number matcher reads as 3180) — or the whole form goes AND the fact loses its `amount_value` (the fact
  stays, as printed and admitted; a number nobody read from this booking's line is never summed). Dates,
  counterparty and purpose (purpose by the excerpt rules: ellipsis, three-quarter coverage) not in that line are
  dropped. An excerpt that quotes a booking with its parts in another order, or leaves a word out, is no verbatim run;
  then (`_reordered_places`) the place is ONE line that holds all its words and no amount or date beyond the quoted
  ones, or a stretch (over several lines, or inside a table cell listing many bookings) that prints EXACTLY its
  words — a word in between that the excerpt does not quote may be where the next booking begins. There the column
  layout decides the sign only for a line that is wholly this booking's, and only if all places say the same
  (one without a sign decides against it). Anything else
  (paraphrased, missing, without the amount) leaves the line unknown: the amount is grounded against the whole text and every other part goes (`line_not_found`). Counted by
  `ExtractionRun.booking_parts_dropped`.
- **Dates as printed, the year from the statement period:** the prompt asks for each date exactly as printed —
  `yyyy-mm-dd` with a year, `dd.mm.` without; the model never adds a year (it used to be told to take the
  statement's, which dates a `30.12.` carry-over on a January statement a year off). The write end keeps a year-less
  date open (`--mm-dd`, ISO 8601's year-less form, `read_booking_date`); grounding fixes it: a date the line prints
  in full stands (a two-digit year too, `15.03.24` — written without blanks and with no dot behind it, so
  `30.12. 02.01.` stays two year-less dates; never used for the period); a day and month the line prints without a year get the year from the
  statement period (`statement_period`: the printed period, `01.03.2024 bis 31.03.2024`; with none, the span of the full dates the
  text prints with a four-digit year) — only when the period holds that day and month EXACTLY once
  (`resolve_year`), and also when the line prints a full date of the same day besides (a due date a year earlier), else the date is left out (`booking_date_year_unresolved` / `value_date_year_unresolved`). The
  model's own year never decides a year-less print. A stored form holds full dates only (`--mm-dd` is never read).
- **Slash dates by the statement's own order:** `02/04/2024` is 2 April in a British statement and 4 February in
  an American one. `slash_day_first` reads the order from the SAME text — a slash date that fits one way only
  (`19/04/2024` → day first); none, or both kinds, leave the order unknown. The model's ISO answer stands only when
  it is the line's date under that order; a slash date the model copied verbatim is held open (`dd/dd/yyyy`) and
  read the same way at grounding; with the order unknown and both readings real, the date is left out
  (`booking_date_order_unresolved` / `value_date_order_unresolved`). Before (#1848 measurement 2026-12-21) a
  slash line grounded NO date at all — the full-date matcher knew only `dd.mm.yyyy` and ISO — so `statement-en`
  scored 0/9 whatever the model answered. The prompt no longer says "EXACTLY AS PRINTED" next to "as yyyy-mm-dd".
- **Separate debit/credit columns — the layout decides** (`column_sign`, at grounding): qwen3.6 read the Haben
  credits of `kontoauszug-spalten` as debits in 3 of 3 reps, and kept doing so (and inverted the debits) when
  the prompt spelled out the column rule and asked it to name the column — a model does not read plain-text
  column geometry. So when the booking's own line prints the magnitude once, with no sign or S/H mark of its own,
  under a header line holding exactly one debit heading (`Soll`, `Belastung`, `Ausgang`, `Debit`, `Paid out` …)
  and one credit heading (`Haben`, `Gutschrift`, `Eingang`, `Credit`, `Paid in` …), the heading whose centre is
  nearer the amount's centre sets the sign (`sign: "column"`), overriding the model's number; a tie, a second
  occurrence or a missing header decide nothing. `amount_value` follows the grounded form. The prompt still states
  the rule and asks for `value` verbatim (an appended `S`/`H` broke the verbatim fallback of `amount_grounded`).
- **`amount_value`:** a `buchung` under the convention carries the signed amount read from its PRINT, or none —
  never the model's number (an unreadable booking such as `sign_unknown` stores no amount).
- **Drifted labels** are folded back from closed lists (`fold_bank_kind`): `buchung_<n>`, `buchung_<soll|haben|
  gutschrift|lastschrift|eingang|ausgang|ueberweisung|dauerauftrag>`, `kontobewegung`, `kontoumsatz`,
  `bank_booking`, `bank_transaction`. `buchungsdatum`, `umsatz`, `transaction` stay as they are.
- **No count cap:** a statement with hundreds of bookings yields hundreds of facts (one window per page, every
  window read; tested with 360 bookings on three pages). Two equal bookings on one page stay two (the merge only
  removes what the page OVERLAP duplicated).
- **Who reads it:** `parse_bank_facts(facts)` over facts the caller already fetched with
  `facts_for_document(document_id, asker_id=…)` — it never queries, so it cannot widen what the asker sees. The
  rental plugin's bank importer (plugin phase P4) is the first consumer.
- **Measured before switching on:** `bin/measure-bank-facts.py` on invented statements
  (`bin/extraction-cases/bank-statements.json`: S/H marks, minus signs with Valuta, separate debit/credit columns, an
  English statement, 240 generated bookings on four pages, and an invoice that must yield NO booking). It compares
  every run with a run with the flag off (the production prompt) so a lost non-booking fact shows.
  **Measured 2026-12-21 on qwen3.6:** before the fix `kontoauszug-spalten` 0/4 (credits read as debits) and
  `statement-en` 0/9 (no date on a slash line). After it (3 reps, `grosser-auszug` 1 rep): S/H 6/6, minus signs 4/4,
  columns 4/4, English 3/3 — all with sign 0 and every counterparty; 240/240 on the large statement; the invoice
  control 0 bookings; `keep` equal to the flag-off run everywhere. The large statement takes 785 s for four
  60-booking pages (~200 s a page, on a shared model server). The block MOVED when it was merged with the lease block — from the end of the
  prompt to the front of the language section, before the JSON schema — so any number taken before that is void:
  re-run `bin/measure-bank-facts.py` (and, for an instance with both flags on, `bin/measure-lease-facts.py`).
- **Limits:** only newly extracted documents carry the kind (re-extraction per document, see the meter limits). A
  booking seen on two pages with differing parts (one page's copy lost its purpose) stays two facts. A statement
  that prints no period and no full date (`Kontoauszug 3/2024` only) gives year-less bookings no date; a purpose
  wrapped onto a line the excerpt does not cover is dropped (both: recall, measured, never a guess). Whether the
  model recognises a statement and reads every line is measured, not assumed.

### Long texts — windows instead of a cut at 12,000 characters (#1742)

- **Before:** the model saw `field_text[:12000]` and nothing else, silently. Household 2026-12 (text lengths only):
  58 of 364 documents are longer, 26 longer than 24,000, the longest ~68,000 — the long supplier and metering
  statements, whose meter table sits at the end.
- **Now** (`services/schicht_a_windowing.py`, pure; called from `SchichtAExtractor._extract_llm`):
  - **Window size from the model, not a constant:** the extractor asks the server for the context of ONE slot —
    llama-server `/props` (`default_generation_settings.n_ctx`, else `n_ctx / total_slots`; in production a slot
    may use 262,144 with a unified KV cache), Ollama the model's `num_ctx` from `/api/show` — once per DOCUMENT,
    never cached (a server restarted with a smaller context gets windows cut for the new size; until #1742's review
    the answer was cached per process). The PRIMARY alone decides: the Ollama fail-over is an emergency mode and
    never shrinks the window. When a call fails over and the window does not fit the fallback's context
    (`ollama_num_ctx` minus 8,192 answer tokens), the fail-over client raises `FallbackContextTooSmall` instead
    of sending it middle-cut (opt-in `fallback_answer_tokens`, only the extractor passes it — every other caller
    keeps the middle-cut), and the extractor splits THAT window at fallback size with the same boundary rules and
    sends every piece (`_window_payloads`; counted `fallback_resplit_windows`). Nothing is lost while the primary
    is down. A failed piece counts in `failed_failover_pieces` (and makes the result `llm_extraction_partial`); the window
    counts in `failed_windows` once, and only when none of its pieces answered. Window = what the
    prompt without the document leaves, minus room for the answer (half of it, at least 8,192 tokens), at a low
    2.5 characters per token so a window always fits (`window_chars_for_context`). A server that cannot tell →
    12,000 characters (the size one call was proven with), counted as `window_size_fallback` on `ExtractionRun`,
    logged, and in both measuring scripts. A larger context means fewer, longer windows.
  - **One window per PAGE** (`page_windows`): the processor returns, next to `field_text` (unchanged), the same
    text page by page as `field_pages` (`DocumentProcessor._field_pages`): Docling's items grouped by their
    provenance page (`_docling_pages`, as the chunks get `page_number`), the VLM transcription's pages, and the
    raw text layer split at pdftotext's form feeds (`\f`) — per page the Docling/OCR part and the text-layer part
    joined like `field_text` (`TEXT_LAYER_MARKER`); built in the executor (`_page_texts`), like `export_to_text` —
    the walk touches every item. `RAGService` passes them to `post_document_ingest`
    (`field_pages=`), the hook to `extract(pages=…)`; ingest and reindex are the same path. Each window opens with
    the last complete paragraph of the previous page (per part; its last line when that paragraph is longer than
    half a window), so a table split by a page break is read whole once. An empty page is skipped, short pages are
    NOT merged, a page longer than the window is cut further by the rules below. Why: measured on 7 real bills
    with context-sized windows (every bill ONE call): 489 facts against 769 with 12,000-character windows
    (`zaehlerstand` 26 vs 43, `frist` 19 vs 48) — a call yields a bounded number of facts whatever its input
    length, so the page, not the context, is the unit.
  - **No page info** (plain text, the pages do not cover the Docling text to 98 % of its letters and digits — an
    item without a page would go unread —, a multi-page document whose text layer has no form feeds, a script
    without pages): the text is cut at the context size as below, counted `page_info_missing` on
    `ExtractionRun` and in the live run. A text that fits one window is then ONE call, the text itself.
  - A longer text is cut at boundaries: a window ends at the last paragraph break in its second half, else at its
    last line break (a line is never split while one is in reach), else at a blank; only a single line longer than
    the window is cut inside a word. The next window starts at the beginning of the LAST complete paragraph of the
    previous one (a table block, a heading with its row), or its last line when that paragraph is longer than half
    the window — the overlap is that boundary context, not a character count. Windows never leave a gap.
  - **Every window is read** — no bound on their number (it used to be 8, ~73,000 characters, the rest silently
    unread). One model call per window, strictly one after the other, so a document never holds more than one of
    the server's slots, however long it is.
  - The document language is decided once, by the first window that states it, and applies to every window.
- **Measured, hence pages:** a whole long bill in one window lost facts (above). The live run prints
  `window-size` and per document `windows`, `pages`, `page_info_missing`; file mode passes the processor's
  `field_pages` exactly as the ingest hook does, the database mode has none (counted).
- **Merge** (`merge_window_facts`) removes only what the OVERLAP duplicated: a fact is a duplicate when an EARLIER
  window already yielded the same one. Two equal facts in ONE window's answer both stay, exactly as a single call
  keeps them, and one kept fact absorbs at most one fact per later window. First occurrence wins.
  - Same fact = same category + kind + normalized value (the value where there is none); a lease kind also needs
    the same value (`lease_facts.identity_text`: `role=mieter` alone is every tenant).
  - A dated obligation = kind + date + amount AND the same passage: its value is an excerpt the model cuts
    differently in every window, so equality is too strict — but two appointments on one day are two facts. Same
    passage = one excerpt contains the other, or they share one run of at least 8 characters that is at least half
    of the shorter one. If either copy says `legal_gate`, the kept one does.
  - A meter reading = meter + value, unless the two state different dates, roles, units or media (what only ONE
    copy states does not separate them); the copy that states more is kept. Value is part of the key on purpose:
    two tariff registers of one meter have the same date and role.
- **Grounding instead of counting** (`services/fact_grounding.py`; the `GroundingText` build and every `_admit` run
  in a worker thread via `asyncio.to_thread` — seconds of CPU on a long document): there is NO cap on how many facts or
  obligations a document keeps (the former 60 open facts / 50 obligations per answer and per document, the 120 per
  document and the meter reserve are gone — a long real bill yielded 251 entries of which the caps kept 76). A model
  entry is admitted when the text the model read holds it: its value, or its excerpt (a summary value passes by its
  excerpt), or its amount, obligation date or — a meter reading — the number of its normalized form. Generous so no
  real fact is lost: case, NFKC, soft hyphens, non-breaking spaces, typographic quotes and dashes, hyphenation at a
  line end, all blanks and punctuation are ignored; a number matches in either grouping/decimal convention with or
  without currency, unit or sign; a date in the usual German, English or ISO spellings; an excerpt shortened with
  an ellipsis by its parts, a long one at 75 % coverage. A meter id or unit the text does not hold is removed from
  the reading's normalized form (the reading stays, never tied to a phantom meter); no length rule for either.
  Every drop is counted content-free by reason (`ungrounded_value_and_excerpt`, `ungrounded_value_no_excerpt`;
  `meter_ungrounded`, `unit_ungrounded` for reading parts) on `ExtractionRun` and in the live run per family. If a
  measurement shows a real fact dropped, the MATCHER is loosened, not the rule. Applied per window answer against
  the whole field_text, before the merge. The title prompt reads the first 120 facts (`_MAX_TITLE_FACTS`, a prompt
  bound, nothing is dropped); the title itself is cut to 160 characters for display.
- **A failing window** (call failed, answer unusable) is logged and skipped; the facts of the others stay. The result
  then carries `error='llm_extraction_partial'`: a FIRST extraction stores what there is, a RE-extraction keeps the
  prior model facts, title and date and refreshes only the deterministic ones — the same rule as for a failed
  extraction, so an incomplete run never replaces a complete set. If no window answers it is
  `llm_extraction_failed`, as before. The hook names the document, counts only:
  `Schicht A: doc D NOT fully read (llm_extraction_partial): F of W window(s) failed; N fact(s) from the windows
  that answered` — the line to search for after a model-server restart or a run of timeouts; such a document is
  completed by reindexing it.
- **Why a window failed** (`ExtractionRun.window_failures`, logged, content-free): the exception class, the stage —
  `open` (no chunk yet: request, queue for a server slot, prompt processing), `stream` (after at least one chunk),
  `parse` (the complete answer unusable) —, seconds since the call started and since the last chunk, chunks and
  characters streamed, and for an abort the reason (`no_progress_server`, `silence_progress_unknown`). Chunks
  without characters would show a model streaming nothing visible.
- **Progress watch, not a time limit** (`services/schicht_a_progress.py`, wired in `SchichtAExtractor._consume`):
  while a window call is open, the extractor asks llama-server itself every 10 s how far it is with OUR request.
  The call carries a `seed` unique to it; the slot of `/slots` whose `params.seed` matches (exactly one) is ours.
  Our slot idle while our stream is open → no progress; while it processes, ANY moving counter is progress —
  `n_decoded` (summed over `next_token`, a LIST on the real server), `n_prompt_tokens` (grows while decoding too),
  `n_prompt_tokens_processed` (constant while decoding after a prompt-cache hit), or the chunks we received — and
  only all of them standing still is a standstill (real slot keys, 2026-12: `id, id_task, is_processing, n_ctx,
  n_prompt_tokens, n_prompt_tokens_cache, n_prompt_tokens_processed, next_token, params, speculative`; no
  `n_past`). Nothing decoded, no chunk and no prompt counter shown: a prefill is never judged; our request in no slot while every slot is busy or requests are deferred (`/metrics`)
  → queued, never counts — but only while our request never showed (no slot match, no chunk). Identified earlier and
  now in no slot → no progress (a dropped request on a busy server otherwise waited forever). Whenever our slot is
  not in view (never identified, `/metrics` alone, the Ollama fail-over streaming while the primary answers), chunks
  that grew since the last poll are progress; chunks standing still with the slot never seen → unknown (600 s
  silence). `/metrics` alone: nothing processing, nothing deferred, no new chunk → no progress. Abort only
  after 6 consecutive polls without progress (a minute of the server reporting standstill): these two numbers fix
  how a standstill is measured, not how long a progressing call may run. An abort closes the stream (the server
  frees the slot; both `_chat_stream`s — fail-over wrapper and `OpenAICompatibleClient` — close their inner stream in
  a `finally`, so the close reaches the openai `AsyncStream` and its HTTP response) and the window is sent ONCE more, fresh, with a new seed (`no_progress_retries`); a second
  standstill fails it (`window_failures`, reason `no_progress_server`). For this call only the client sets no read
  timeout and no SDK retries (`OpenAICompatibleClient.chat(request_options=…)`, opt-in, `AsyncOpenAI.with_options`;
  the fail-over wrapper hands it to the primary only, never to Ollama; every other caller keeps the SDK defaults),
  so neither 600 s of silence nor a silent re-send of the window decides. Our slot not identified (none or several
  matches, nothing queued): today's behaviour — abort after 600 s without a chunk, the read timeout the watch
  replaces (`silence_progress_unknown`, counted `progress_unknown`). No llama-server at all (the Ollama path) or
  neither endpoint answers: no watch, counted `progress_unavailable`, the client's own timeouts as before.
  Before this, a call was bounded only by the openai SDK default (600 s per read, 5 s connect, two silent retries on
  a timeout before the response starts) and llama-server's default `--timeout` (600 s), never by progress.
- **Stall stop, not a length cap** (`services/schicht_a_stream.py`): the answer is STREAMED and read entry by entry
  (`AnswerWatch`). It is stopped only when the model demonstrably stopped producing new information: the last
  entries are ALL repeats of entries this answer already emitted (same label + value, squished), and that run is at
  least twice the number of distinct entries it cycles through and at least 20 long. One new entry resets the run,
  so a long answer of distinct facts always runs to its end and a fact revisited now and then never stops it. On a
  stop the stream is closed (the server frees its slot), the text up to the last NEW entry goes through the usual
  salvage, and the window counts as answered: `ExtractionRun.stalled_windows`, logged as a count. Why: one window
  answer of a real bill held ~1,100 entries of which 63 were distinct, another call ran 31 minutes and failed —
  `schicht_a_extraction_num_predict` stays 0 (off), because every length cap cut real facts. A client that answers
  whole despite `stream=True` is read as before (no stop possible); a stream gets no mid-stream fail-over.
  **No completed entry:** an answer that keeps streaming without completing an entry (one runaway value, endless
  blanks) stops once the characters since the end of the last completed entry exceed 20 times the longest entry
  this answer completed so far (`NO_ENTRY_RATIO`, relative to the answer's own entries, never a fixed length); it
  needs one completed entry first, and every completed entry — new or repeated — resets it, so it never fires
  while entries arrive. Kept: everything up to that last completed entry. Counted `stalled_no_entry` (also in
  `stalled_windows`).
- **Amounts:** `_parse_amount` reads exactly one form differently than before — a number with comma groups and a
  decimal point (`1,234.56`, formerly 1.23456). Only the number token decides; a dot in what follows it
  (`12,50 EUR.`, `85,00 p.a.`) is not a decimal sign.
- **Unchanged:** the deterministic identifiers always ran over the whole text; title, document date, contact points
  work on the merged list as they did on the single one; every admitted fact is stored.
- **Cost:** one call per window, in sequence, in the worker: one per non-empty page (more for a page longer than
  the context); without page info as many as the context size gives (at the 12,000-character fallback a
  68,000-character document is 7 calls).

### Measuring the meter block against a real model

`bin/measure-meter-facts.py` (same conventions as `bin/measure-extraction.py`: `--url` / `--model` without default,
`--dry-run`, `--json-out` with every raw answer) runs the real extractor on eight invented documents
(`bin/extraction-cases/meter-documents.json`: two meters, a meter table behind 12,000 characters, an English bill,
`12.345` in German, no meter at all, an estimated reading, a meter exchange, a consumption without a reading) and
prints expected vs. found meters and readings per fixture. A second run per fixture sends the system prompt as it
was before the meter block (`bin/extraction-cases/meter-baseline-prompt.json`, kept for this comparison only) and
compares the non-meter facts. It extracts only: nothing is stored and no database is opened.

The column that guards the REST of the extraction is `keep`: per fixture a list of non-meter fact families that must
survive the meter block (consumption per medium and per meter on a meter exchange, unit and base price where
printed, total amount, date, issuer), matched leniently — a label substring in the kind plus the printed value — and
printed as found/expected next to what the old prompt found. A family may also name its exact convention `kind`;
found only under another label it is listed as `misnamed` and the keep column gets a trailing `!` (a swapped
`_alt` / `_neu` or a `gesamtverbrauch` still counts as found, so values and labels are reported apart). It exists because the first wording of the block ("a consumption is NOT a meter reading")
was read as "do not extract consumption": a first run against the production model found every meter and reading
and lost the consumption, unit-price and base-price facts in both repetitions (56 of 78 families, the old prompt 74).
The block now states positively that these stay ordinary facts and scopes its only prohibitions to the two meter
kinds. A prompt change to this block is not done until `keep` is back at the old prompt's number.

```bash
docker exec -w /<copy>/src/backend -e PYTHONPATH=/<copy>/src/backend renfield-backend \
    python /<copy>/bin/measure-meter-facts.py --url http://gpu-server.local:8080/v1 --model <model> --reps 2
```

### Measuring on real documents — without printing any content

`bin/measure-meter-facts-live.py` is the counterpart for the documents an instance really holds. It runs INSIDE a
backend or worker pod from a scratch copy of the checkout (so the checkout's extractor and prompt meet the pod's own
database and model settings), runs `SchichtAExtractor._extract_llm` per document and stores nothing.

- **It prints no content.** A report line is built by one writer (`Out.line`) that accepts only integers, booleans,
  the fixed strings of the script, a language code from a fixed list (else `other`), a fact FAMILY from a fixed list
  (`zaehlernummer`, `zaehlerstand`, `verbrauch`, `preis`, `betrag`, `datum`, `aussteller`, `frist`, `identifier`,
  `other` — every model-produced kind is mapped by fixed substring rules) and the class name of an exception.
  Anything else raises. Every other channel — stdout, stderr, both file descriptors, loguru, `logging`, warnings,
  the exception hook — is pointed at the null device for the run. No `--json-out`, no file output. Documents appear
  as running numbers in a shuffled order plus a length bucket.
- **It cannot write.** One read-only transaction (`SET TRANSACTION READ ONLY`, SELECTs, rollback) loads the
  selection, the texts and the stored facts; afterwards the session factory is replaced by one that raises. The
  ingest hook, the only writer of facts, is not on the call path.
- **Text:** the stored top-level chunks joined (`document_contact_points.document_text`). The ingest hook itself
  sees the processor's `field_text`, which is not stored — the chunks are the closest stored form.
- **File mode** (`--files-dir DIR --filenames-file <file>`): documents that were never ingested. Exactly the listed
  files of DIR in the listed order (group `F`, `doc=1` = first line; a name that is not a plain file in DIR matches
  0 and is not processed). The text is what ingest hands the extractor: `DocumentProcessor().process_document(path)`
  (built as `RAGService` builds it) and its `field_text`; the prompt language `detect_document_language(field_text,
  settings.default_language)`. No database at all: the session factory is replaced by one that raises before
  anything runs, so every `stored` column is 0. Per file: found 1/0, page count, `field_text` length bucket,
  processing seconds, and a failure as exception class or one of the processor's fixed error codes (else `other`).
  Docling processes as at ingest — it may fill its model caches and the OCR engine uses temp files; it writes
  nothing next to the input.
- **Selection** (`--limit`, default 24; `--seed`): A = documents with a stored meter-like fact (at most 12), B = the
  longest texts over 12,000 characters (at most 6), C = random others. `--max-windows-total` (default 120) is the
  SCRIPT's own budget of model calls of BOTH arms, counted at the window size the extractor will use (printed as
  `window-size`); the extractor itself has no window bound; `--dry-run` prints group sizes and length buckets only. `--reps N` runs the selection N
  times (both arms each time) and prints per family in how many reps new < old — a loss in every rep is real, one in
  some is the noise of the model; `--group A|B|C` runs one group of the same selection. `--filenames-file <file>`
  replaces the selection by the documents the owner names (one filename per line, group `U`, `doc=1` is the first
  line); the names are read inside the pod and never printed — the report shows only how many documents matched
  each line, so the owner maps `doc=N` back to the N-th name.
- **Two arms on the same text.** `stored` alone cannot say what a prompt change cost: it mixes the old prompt, the
  processor's text and the model of the ingest day. So each document runs twice, same client and options: `new` =
  the extractor as it is, `old` = the system prompt of `origin/main` (`bin/extraction-cases/meter-baseline-prompt.json`),
  one call over the first 12,000 characters. Families print as `stored/old/new`; the verdict compares new against old.
- **Per window** (`window` lines, from `ExtractionRun.window_stats`, before the sole-meter rule): page, characters
  carried over from the previous page and whether that block looked like a table (`looks_like_table`: two Markdown
  or layout rows), failed, meters, readings, readings without a meter, readings whose meter stands on the previous
  page but not on their own (a meter table cut by a page break), and of those with a meter how many had it in the
  carried block; summed per document in the `page-breaks` section. Per failed call a `window-failed` line (class,
  stage, abort reason, seconds, idle seconds, chunks, characters); a `progress` section with `stalled_no_entry`,
  `no_progress_retries`, `progress_unknown`, `progress_unavailable`.
- **What it counts:** per document windows, pages given, `page_info_missing`, failed windows, the language the PROMPT was sent in
  (`detect_document_language`, as at ingest) next to the one the model stated (mismatches counted), seconds in total
  and of the slowest call. Per arm: facts, obligations, windows whose answer looped and was stopped (`stalled`;
  the answer is streamed and counted when it ends, also when stopped); a `grounding` line (kept facts, model
  entries not admitted by reason, reading parts removed) and a `dropped-by-family` line (per family
  `value_and_excerpt/no_excerpt`), so what grounding would lose is visible per family; and per model answer whether it was JSON as sent, salvaged
  by the parser, empty or unusable, and how many entries it held. For the new arm: meters and readings, readings
  without normalized form BY REASON (the extractor's own counters from `ExtractionRun.unreadable_readings`, each
  `reading_malformed_<branch>` in its own column, plus the `read_with_*` notes); from the raw answer, readings sent
  without `meter`, without `reading`, with `value` as a JSON number instead of a string, and with `reading` but an
  empty `value` (the mapping drops the last two without a trace); the GROUNDING — meter ids and printed reading values that occur verbatim in the text
  (whitespace and case ignored), reading dates found as ISO or dd.mm.yyyy (a lower bound). LIKE-FOR-LIKE: meter
  numbers and reading-like facts of BOTH arms counted by family whatever the label, and how many are grounded.
  STORED METERS: found again by either arm; a missed one split by whether its value is still in today's text (if
  not, the text differs from ingest and the miss is not the prompt's); a new id split by grounded and by equal to a
  stored one once only letters and digits remain.
- **The closing line** (`DECIDES`): ungrounded meters and readings of the new arm, families where new < old, documents
  where new is empty and old is not, and the grounded meter numbers of old and new side by side.

```bash
kubectl exec -n <namespace> <backend-pod> -- sh -c \
    'cd /tmp/<copy>/src/backend && PYTHONPATH=/tmp/<copy>/src/backend \
     python /tmp/<copy>/bin/measure-meter-facts-live.py --limit 24 --seed 1'
```

### Obligation notifier + weekly digest — background

- Design follows the cross-model learning `schicht-a-obligations-source-of-truth`: obligations ARE the scheduling
  source of truth — no `Reminder` rows, no reuse of the chat-reminder loop.
- The notifier was originally scheduled by `_schedule_obligation_deadline_notifier`, the digest by
  `_schedule_obligation_digest` and the calendar sync by `_schedule_obligation_calendar_sync`; all three have since
  moved onto the Scheduled-Tasks engine (`docs/design/scheduled-tasks.md`), each re-asserting its gate in-handler.
- Notifier (`OBLIGATION_NOTIFIER_ENABLED`, also needs `PROACTIVE_ENABLED`): one daily idempotent, owner-targeted scan,
  `run_at_boot`, per-user advisory lock. `current_milestone(days_until)` returns the single current bucket
  (`14d`/`7d`/`3d`/`1d`/`due`/`overdue`); each fires once via
  `NotificationService.process_webhook(target_user_id, privacy="personal")`. Scan window
  `[today − OBLIGATION_NOTIFIER_OVERDUE_GRACE_DAYS, today + 14d]`.
- Digest (`OBLIGATION_DIGEST_ENABLED`, also needs `PROACTIVE_ENABLED`; `services/obligation_digest.py`, weekly,
  `run_at_boot`, per-user advisory lock ns `0x4F44`): deduped by a `(user, period_key)` row in
  `obligation_digest_log`. The title carries the ISO week (`Wochenübersicht (KW nn): …`), so two weeks' digests in
  the notification list stay apart.
- Notifier and digest send with `process_webhook(dedup=False)` (#1754). Their own ledger (per fact and milestone, per
  user and week) plus the per-user lock already give exactly-once; the notification service's content dedup on top
  refused the second of two same-worded reminders, which was then recorded as sent and never came. A reminder the
  user's own feedback rule suppresses is still recorded, so it is not retried on every scan.
  Known: two fact rows of ONE obligation (the same letter ingested twice, duplicate not yet resolved) yield one
  reminder each.
- Calendar auto-push: see `docs/OBLIGATION_CALENDAR_SYNC.md`.
- **Bundled per document** (#1742, owner decision "Je Dokument bündeln"; `services/obligation_bundles.py`): an
  auto-ingested bill or contract can carry hundreds of obligations, and one reminder / event / digest line each
  flooded the owner. The notifier sends ONE reminder per document and scan for the obligations that reached a new
  milestone (title `Fristen: N aus einem Dokument`; payload content-free: document id, fact ids, milestones,
  earliest date, count). Owner decision "Kurz mit Verweis": the text NAMES the next three by date
  (`NAMED_PER_DOCUMENT`) and ends with `und N weitere Fristen in „<display name>“ — alle in der Fristen-Ansicht.`; the
  bell links to `/brain/fristen#frist-<next fact id>` (`api/routes/notifications._notification_link`, built from the
  payload ids; the deadlines view has no document filter, its `#frist-` anchor scrolls to and highlights that row;
  label `notifications.bell.openDeadlines`). TTS speaks only `Nächste Frist: „…“ … und N weitere Fristen.`
  (`process_webhook(tts_message=…)`, a transient attribute the ha_glue TTS reads — never stored). Up to three due
  obligations read as before (all named, no short spoken form); one keeps the old message and payload byte-identical.
  The ledger stays per obligation and milestone. The digest shows ONE entry per document, same shape: next three by
  date + `und N weitere in „<display name>“` (`_MAX_LISTED` now counts entries; the summary counts obligations; the
  overflow line says `aus N Dokumenten` only when every unnamed entry is a document, else `aus N Einträgen` — a plugin
  obligation is an entry of its own). The calendar sync gives an AUTO-INGESTED
  document — `documents.source = folder_ingest`, or an `email_ingest_log` row with status `ingested` for it or its PDF-split parent (a `duplicate` row = the
  document was already there, e.g. uploaded by hand and then mailed; email
  ingest records no source) — ONE event for its earliest open deadline in the window (summary `(+N weitere Fristen im
  Dokument)`); it hangs on that obligation's ledger row, and when it is confirmed or leaves the window the next one
  takes over (create + delete of the stale row, no schema change). Self-uploaded documents: one event per obligation,
  unchanged. Naming three is a display choice only: every obligation stays stored, listed in the deadlines view
  and counted in the payload.
- Plugin obligations (#1748): a plugin contributes deadlines that belong to no document through the pull hook
  `collect_obligations`; notifier, digest, agenda and `.ics` export show them to their owner, the calendar auto-push
  does not. Contract: `docs/PLUGIN_UI.md` → "Obligations of a plugin".
