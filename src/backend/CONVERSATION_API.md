# Konversations-API Dokumentation

Erweiterte API-Endpoints für Konversations-Management und Persistenz.

## Übersicht

Die Konversations-API bietet vollständige Persistenz für Chat-Verläufe mit PostgreSQL als Backend. Alle Nachrichten werden automatisch gespeichert und können später abgerufen werden.

### Unterstützte Kanäle

| Kanal | Session-ID Format | Historie | Beschreibung |
|-------|-------------------|----------|--------------|
| REST API (`/api/chat/send`) | Client-provided | 10 Nachrichten | Klassischer HTTP-Request |
| WebSocket (`/ws`) | Client via `session_id` Feld | 12 Nachrichten (`AGENT_CONV_CONTEXT_MESSAGES`) | Streaming-Chat mit Echtzeit-Persistenz |
| Satellite (`/ws/satellite`) | `satellite-{id}-{YYYY-MM-DD}` | 5 Nachrichten | Tägliche Sessions für Voice-Commands |

### Follow-up Unterstützung

Durch die Konversationspersistenz versteht Renfield Follow-up-Fragen ohne explizite Referenzen:

```
Nutzer: "Schalte das Licht im Wohnzimmer an"
→ Aktion: homeassistant.turn_on, entity_id: light.wohnzimmer

Nutzer: "Mach es wieder aus"
→ LLM sieht vorherige Nachricht in History
→ Versteht "es" = light.wohnzimmer
→ Aktion: homeassistant.turn_off, entity_id: light.wohnzimmer
```

## Neue API-Endpoints

> **Zugriff bei `AUTH_ENABLED=true` (Stand 2026-12-08, `api/routes/chat.py`):** `GET /conversations` liefert nur
> eigene Konversationen; `history`, `summary` und `search` zeigen, was der Leser über die Kreise erreicht;
> `DELETE /session/{session_id}` darf nur der Eigentümer oder `chat.all`; `GET /stats` und
> `DELETE /conversations/cleanup` verlangen `admin`. Weitere Routen hier nicht beschrieben:
> `GET /api/chat/messages/search`, `PUT /api/chat/{session_id}/active-leaf`,
> `DELETE /api/chat/{session_id}/branch/{message_id}`. `POST /api/chat/send` führt ohne Agent-Schleife nur Intents
> aus, die der Einstufung angeboten wurden (`intent_registry.is_offered`).

### 1. Liste aller Konversationen

**Endpoint:** `GET /api/chat/conversations`

Ruft eine Liste aller gespeicherten Konversationen ab.

**Parameter:**
- `limit` (optional, default: 50) - Maximale Anzahl Ergebnisse
- `offset` (optional, default: 0) - Offset für Pagination

**Beispiel:**
```bash
curl http://localhost:8000/api/chat/conversations?limit=10&offset=0
```

**Response:**
```json
{
  "conversations": [
    {
      "session_id": "session-1234567890-abc",
      "created_at": "2024-01-15T10:30:00",
      "updated_at": "2024-01-15T11:45:00",
      "message_count": 15,
      "preview": "Wie ist das Wetter heute?"
    }
  ],
  "limit": 10,
  "offset": 0,
  "count": 1
}
```

---

### 2. Konversations-Zusammenfassung

**Endpoint:** `GET /api/chat/conversation/{session_id}/summary`

Ruft eine Zusammenfassung einer spezifischen Konversation ab.

**Beispiel:**
```bash
curl http://localhost:8000/api/chat/conversation/session-1234567890-abc/summary
```

**Response:**
```json
{
  "session_id": "session-1234567890-abc",
  "created_at": "2024-01-15T10:30:00",
  "updated_at": "2024-01-15T11:45:00",
  "message_count": 15,
  "first_message": "Wie ist das Wetter heute?",
  "last_message": "Danke für die Hilfe!"
}
```

---

### 3. Chat-Historie (bereits existiert, erweitert)

**Endpoint:** `GET /api/chat/history/{session_id}`

Ruft die komplette Chat-Historie einer Konversation ab.

**Parameter:**
- `limit` (optional, default: 50) - Maximale Anzahl Nachrichten

**Beispiel:**
```bash
curl http://localhost:8000/api/chat/history/session-1234567890-abc?limit=20
```

**Response:**
```json
{
  "messages": [
    {
      "id": 101,
      "role": "user",
      "content": "Wie ist das Wetter?",
      "timestamp": "2024-01-15T10:30:00",
      "metadata": null
    },
    {
      "id": 102,
      "role": "assistant",
      "content": "Das aktuelle Wetter ist sonnig mit 20°C.",
      "timestamp": "2024-01-15T10:30:05",
      "metadata": {"agent_role": "general"}
    }
  ]
}
```

`id` ist die Nachrichten-Kennung (Verzweigung). Geliefert wird der AKTIVE Zweig; eine Nachricht mit Geschwister-Zweigen trägt zusätzlich `branch` (`index`, `count`, `sibling_ids`), eine Nutzernachricht mit Anhängen `attachments` (`id`, `filename`, `file_type`, `file_size`, `status`). Unbekannte oder nicht erreichbare `session_id` → `{"messages": []}`.

`metadata` enthält nur die Schlüssel, die der Client liest: `agent_role`, `artifacts`, `attachments`,
`wb_entities` und `sources` (letztere bei `AUTH_ENABLED=true` nach den Rechten des Lesers gefiltert). Alle übrigen
Schlüssel der gespeicherten `message_metadata` (`intent`, `action_success`, `action_summary`, `asker_user_id`, …) verlassen den
Server über diese Route nicht; eine Nachricht ohne Metadaten liefert `null`.

**Form einer Quelle (`sources[]`).** Zwei Arten; alle Felder außer der Kennung sind optional, ein Wert der
falschen Form wird weggelassen. Die Kartenfelder (Datum, Typ, Korrespondent, Seitenzahl) schreibt das Backend nur
bei `CHAT_DOCUMENT_LINKS_ENABLED=true`; früher gespeicherte Quellen tragen sie nicht.

```json
[
  {
    "document_id": 7,
    "filename": "bescheid.pdf",
    "title": "Steuerbescheid 2024",
    "tier": 0,
    "document_date": "2025-03-14",
    "page_count": 3,
    "paperless_url": "https://paperless.example.org/documents/70/details"
  },
  {
    "kind": "paperless",
    "paperless_document_id": 11,
    "title": "Rechnung",
    "created": "2025-02-02",
    "correspondent": "Stadtwerke",
    "document_type": "Rechnung",
    "page_count": 2,
    "paperless_url": "https://paperless.example.org/documents/11/details"
  }
]
```

- Wissensdatenbank-Quelle (ohne `kind`): `document_date` ist das Datum des Dokuments selbst (`YYYY-MM-DD`), nie
  das Hochladedatum; fehlt es, gibt es kein Datum. Bei `AUTH_ENABLED=true` nur ausgeliefert, wenn das Dokument
  für den Leser sichtbar ist, und dann mit Datum und Seitenzahl, wie das Dokument sie JETZT hat (nicht wie beim
  Zug gespeichert).
- Paperless-Quelle (`kind: "paperless"`): `created` als `YYYY-MM-DD`, `correspondent` und `document_type` als
  einzeilige Texte bis 120 Zeichen. Bei `AUTH_ENABLED=true` nur ausgeliefert mit `mcp.paperless.read`.
- Alle Anzeigetexte (Titel, Dateiname, Korrespondent, Dokumenttyp) sind einzeilig: Steuerzeichen (Unicode Cc,
  etwa Zeilenumbruch oder NUL) werden zum Leerzeichen, Formatzeichen (Cf: Bidi-Umschalter, Nullbreitenzeichen)
  entfallen — außer ZWNJ/ZWJ (U+200C/U+200D), die persische und indische Schrift sowie Emoji-Folgen brauchen.
- `paperless_url` baut der Server beim Ausliefern aus `PAPERLESS_PUBLIC_URL` und der Kennung neu; der gespeicherte
  Wert wird nie ausgeliefert. Kein Auszug, kein Inhalt, keine Schlagwörter.
- Bei `AUTH_ENABLED=true` trägt auch eine Wissensdatenbank-Quelle `paperless_url` nur für einen Leser mit
  `mcp.paperless.read` (auch `mcp.paperless` oder `mcp.*`): der Link nennt die Paperless-Kennung. Ohne die
  Berechtigung bleibt die Quelle, nur der Link fehlt. Dasselbe gilt schon beim Schreiben für den Fragenden (der
  `done`-Rahmen und die gespeicherten `sources` sind eine Liste): fehlt ihm die Berechtigung, wird die Quelle ohne
  Link gespeichert und bleibt es auch für spätere Leser. Die Regel gilt systemweit (`services/paperless_visibility.py`):
  auch `GET /api/knowledge/documents…` liefert `paperless_url` nur mit dieser Berechtigung.

---

### 4. Konversationen durchsuchen

**Endpoint:** `GET /api/chat/search`

Sucht in allen Konversationen nach einem bestimmten Text.

**Parameter:**
- `q` (erforderlich) - Suchbegriff (mindestens 2 Zeichen)
- `limit` (optional, default: 20) - Maximale Anzahl Ergebnisse

**Beispiel:**
```bash
curl "http://localhost:8000/api/chat/search?q=wetter&limit=10"
```

**Response:**
```json
{
  "query": "wetter",
  "results": [
    {
      "session_id": "session-1234567890-abc",
      "created_at": "2024-01-15T10:30:00",
      "updated_at": "2024-01-15T11:45:00",
      "matching_messages": [
        {
          "role": "user",
          "content": "Wie ist das Wetter heute?",
          "timestamp": "2024-01-15T10:30:00"
        }
      ]
    }
  ],
  "count": 1
}
```

---

### 5. Konversations-Statistiken

**Endpoint:** `GET /api/chat/stats`

Ruft globale Statistiken über alle Konversationen ab.

**Beispiel:**
```bash
curl http://localhost:8000/api/chat/stats
```

**Response:**
```json
{
  "total_conversations": 127,
  "total_messages": 1543,
  "avg_messages_per_conversation": 12.15,
  "messages_last_24h": 89,
  "latest_activity": "2024-01-15T11:45:00"
}
```

---

### 6. Session löschen

**Endpoint:** `DELETE /api/chat/session/{session_id}`

Löscht eine spezifische Chat-Session und alle zugehörigen Nachrichten.

**Beispiel:**
```bash
curl -X DELETE http://localhost:8000/api/chat/session/session-1234567890-abc
```

**Response:**
```json
{
  "success": true
}
```

---

### 7. Alte Konversationen aufräumen

**Endpoint:** `DELETE /api/chat/conversations/cleanup`

Löscht automatisch alle Konversationen, die älter als X Tage sind.

**Parameter:**
- `days` (optional, default: 30) - Alter in Tagen

**Beispiel:**
```bash
curl -X DELETE "http://localhost:8000/api/chat/conversations/cleanup?days=60"
```

**Response:**
```json
{
  "success": true,
  "deleted_count": 23,
  "cutoff_days": 60
}
```

---

## WebSocket Konversations-Persistenz

### Frontend Chat (`/ws`)

Um Konversationspersistenz über WebSocket zu aktivieren, sende die `session_id` mit jeder Nachricht:

**Client → Server:**
```json
{
  "type": "text",
  "content": "Schalte das Licht an",
  "session_id": "session-1234567890-abc123def",
  "use_rag": false,
  "knowledge_base_id": null
}
```

**Verhalten:**
1. **Erste Nachricht mit `session_id`**: Backend lädt History aus DB (max. `AGENT_CONV_CONTEXT_MESSAGES`, Standard 12)
2. **Jede Nachricht**: User-Nachricht und Assistant-Antwort werden in DB gespeichert
3. **LLM-Kontext**: Alle `chat_stream()` Aufrufe erhalten die Konversationshistorie

**Lesen während eines Zuges (#1570):** `/ws`, `/ws/device` und `/ws/satellite` holen ihre Frames über
`api.websocket.shared.ClientFrameReader`, nie über `websocket.receive*` in einer Schleife, die Arbeit abwartet.
Grund: uvicorns `websockets-sansio` hört auf zu lesen, sobald ein Frame wartet und die App nicht in `receive()` steht,
verpasst dann den Pong auf den eigenen Keepalive-Ping und schließt nach 20 s + 20 s selbst mit 1011.
- Die Frames werden weiter **einzeln und in Eingangsreihenfolge** verarbeitet; nichts wirkt mitten im Zug, nichts wird
  zusammengefasst (BLE-Berichte speisen je Bericht einen Filter, Heartbeats je Bericht Verlauf und Taubheitswache).
- Grenze: wartende Frames dürfen 8 MiB belegen (`CLIENT_FRAME_BUDGET_BYTES`, Python-Größe der Rohdaten, unabhängig von
  `--ws-max-size`). Ein Frame, das sie überschreitet, während andere warten, schließt mit **1013** und EINER Warnung
  mit Zählern; ein einzelnes großes Frame bei leerer Schlange wird immer angenommen. Heartbeat + BLE eines Satelliten
  füllen das erst nach Stunden; eine zweite Aufnahme mit 12,5 Audio-Frames/s während des Zuges dagegen schnell.
- Ratenbegrenzung urteilt nach **Ankunftszeit** (`frames.arrived_at`), nicht nach dem Schwall, in dem der Handler die
  Frames nach einem langen Zug abholt.
- Das Ende ist klebrig: jedes `next()` danach wiederholt es. Im `finally`: `frames.stop()` zuerst, `await
  frames.aclose()` zuletzt.
- Der Client schickt `{"type": "register", "session_id": …}` vor dem ersten `text` eines Sockets (`useChatWebSocket`).
- Tests: `test_ws_endpoints_keep_reading.py` (Struktur), `test_ws_keepalive_during_turn.py` und
  `test_ws_keepalive_device_satellite.py` (echter uvicorn — der TestClient kann den Fehler nicht zeigen).

**Session State (In-Memory):**
```python
@dataclass
class ConversationSessionState:
    conversation_history: List[dict]  # In-Memory Historie
    history_loaded: bool              # Ob DB-Historie geladen wurde
    db_session_id: Optional[str]      # Session-ID für DB-Persistenz
    last_intent: Optional[dict]       # Letzter erkannter Intent
    last_action_result: Optional[dict]  # Letztes Action-Ergebnis
    last_entities: List[str]          # Letzte Entities (für "es" Auflösung)
```

### Satellite (`/ws/satellite`)

Satellites nutzen automatische tägliche Sessions:

**Session-ID Format:** `satellite-{satellite_id}-{YYYY-MM-DD}`

**Beispiel:** `satellite-sat-wohnzimmer-2024-01-15`

**Verhalten:**
1. **Nach Registration**: Tägliche Session-ID wird generiert
2. **Erster Befehl des Tages**: History aus DB laden (max. 5 Nachrichten)
3. **Jeder Befehl**: Speicherung mit Metadaten (satellite_id, room, speaker)

**Gespeicherte Metadaten:**
```json
{
  "satellite_id": "sat-wohnzimmer",
  "room": "Wohnzimmer",
  "speaker": "Max"
}
```

---

## OllamaService - Neue Methoden

Der `OllamaService` wurde erweitert mit folgenden Methoden:

### `load_conversation_context(session_id, db, max_messages=20)`
Lädt den Konversationskontext aus der Datenbank.

**Parameter:**
- `session_id`: String - Session-ID der Konversation
- `db`: AsyncSession - Datenbank-Session
- `max_messages`: int - Maximale Anzahl zu ladender Nachrichten

**Returns:** `List[Dict]` - Liste von Nachrichten im Format `{"role": "user/assistant", "content": "..."}`

**Beispiel:**
```python
from services.ollama_service import OllamaService
from services.database import get_db

async def example():
    ollama = OllamaService()
    async with get_db() as db:
        context = await ollama.load_conversation_context(
            session_id="session-123",
            db=db,
            max_messages=10
        )
        print(f"Geladen: {len(context)} Nachrichten")
```

---

### `save_message(session_id, role, content, db, metadata=None)`
(Weitere Schlüsselwortparameter: `user_id`, `parent_message_id`, `enforce_ownership`, `circle_tier`, `allow_deleted_session`.)
Speichert eine einzelne Nachricht in der Datenbank.

**Parameter:**
- `session_id`: String - Session-ID
- `role`: String - "user" oder "assistant"
- `content`: String - Nachrichteninhalt
- `db`: AsyncSession - Datenbank-Session
- `metadata`: Dict (optional) - Zusätzliche Metadaten (z.B. Intent-Info)

**Returns:** `Message` - Das gespeicherte Message-Objekt

---

### `get_conversation_summary(session_id, db)`
Ruft eine Zusammenfassung einer Konversation ab.

**Returns:** `Dict` oder `None`

---

### `delete_conversation(session_id, db)`
Löscht eine komplette Konversation.

**Returns:** `bool` - True wenn erfolgreich

---

### `get_all_conversations(db, limit=50, offset=0)`
Ruft Liste aller Konversationen ab.

**Returns:** `List[Dict]` - Liste von Konversations-Zusammenfassungen

---

### `search_conversations(query, db, limit=20)`
Sucht in Konversationen nach Text.

**Returns:** `List[Dict]` - Liste von Suchergebnissen

---

## Datenbank-Schema

> Stand 2026-12-08 (`models/database.py`): die Auszüge unten zeigen nur die Grundspalten. `conversations` trägt
> zusätzlich `user_id`, `speaker_id`, `atom_id`, `circle_tier`, `project_id`, `context_vars`, `summary` und
> `active_leaf_message_id`; `messages` zusätzlich `parent_message_id` (Verzweigung) und `search_vector` (Volltext),
> der Fremdschlüssel auf `conversations.id` hat `ON DELETE CASCADE`.

### Conversation Model
```python
class Conversation(Base):
    __tablename__ = "conversations"

    id = Column(Integer, primary_key=True)
    session_id = Column(String, unique=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    messages = relationship("Message", back_populates="conversation", cascade="all, delete-orphan")
```

### Message Model
```python
class Message(Base):
    __tablename__ = "messages"

    id = Column(Integer, primary_key=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id"))
    role = Column(String)  # 'user' oder 'assistant'
    content = Column(Text)
    timestamp = Column(DateTime, default=datetime.utcnow)
    message_metadata = Column(JSON, nullable=True)

    conversation = relationship("Conversation", back_populates="messages")
```

---

## Verwendungsbeispiele

### Python (Backend-Integration)

```python
from services.ollama_service import OllamaService
from services.database import get_db

async def chat_with_history():
    ollama = OllamaService()
    session_id = "my-session-123"

    async with get_db() as db:
        # Lade vorherigen Kontext
        context = await ollama.load_conversation_context(session_id, db)

        # Neue Nachricht
        user_message = "Wie ist das Wetter?"

        # Speichere User-Nachricht
        await ollama.save_message(session_id, "user", user_message, db)

        # Generiere Antwort mit Kontext
        response = await ollama.chat(user_message, context)

        # Speichere Assistant-Antwort
        await ollama.save_message(session_id, "assistant", response, db)

        print(f"Antwort: {response}")
```

### JavaScript/React (Frontend)

```javascript
// Liste aller Konversationen abrufen
const conversations = await apiClient.get('/api/chat/conversations');
console.log(conversations.data);

// Spezifische Historie laden
const history = await apiClient.get(`/api/chat/history/${sessionId}`);
console.log(history.data.messages);

// Suche durchführen
const results = await apiClient.get('/api/chat/search', {
  params: { q: 'wetter' }
});
console.log(results.data.results);

// Statistiken abrufen
const stats = await apiClient.get('/api/chat/stats');
console.log(`Gesamt: ${stats.data.total_conversations} Konversationen`);
```

---

## Performance-Optimierungen

### Indizes
Die Datenbank nutzt folgende Indizes für schnelle Abfragen:
- `session_id` (unique index auf Conversation)
- `conversation_id` (foreign key index auf Message)
- `timestamp` (für zeitbasierte Sortierung)

### Pagination
`GET /conversations` unterstützt `limit` und `offset`; `search` und `history` nur `limit`.

### Kaskadierendes Löschen
Beim Löschen einer Conversation werden automatisch alle zugehörigen Messages gelöscht (`cascade="all, delete-orphan"`).

---

## Wartung

### Regelmäßiges Cleanup
Es wird empfohlen, den Cleanup-Endpoint regelmäßig (z.B. täglich via Cron) aufzurufen:

```bash
# Täglich um 3 Uhr morgens
# bei AUTH_ENABLED=true mit einem Token, das `admin` trägt
0 3 * * * curl -X DELETE -H "Authorization: Bearer $ADMIN_TOKEN" "http://localhost:8000/api/chat/conversations/cleanup?days=90"
```

### Backup
Erstelle regelmäßige Backups der PostgreSQL-Datenbank:

```bash
docker exec renfield-postgres pg_dump -U renfield renfield > backup-$(date +%Y%m%d).sql
```

---

## Troubleshooting

### Problem: "Konversation nicht gefunden"
- Überprüfe, ob die `session_id` korrekt ist
- Stelle sicher, dass die Datenbank-Verbindung funktioniert

### Problem: Langsame Abfragen bei vielen Konversationen
- Nutze Pagination mit `limit` und `offset`
- Führe regelmäßig Cleanup durch
- Erstelle zusätzliche Indizes falls nötig

### Problem: "Database connection error"
- Überprüfe PostgreSQL-Status: `docker ps | grep postgres`
- Check Logs: `docker logs renfield-postgres`
- Überprüfe Connection-String in `.env`

---

## Nächste Schritte

Mögliche Erweiterungen:
- **Tags/Labels**: Konversationen mit Tags versehen
- **Export**: Export zu JSON/CSV
- **Analytics**: Detaillierte Nutzungsstatistiken
- **Context Window Management**: Intelligentes Kürzen zu langer Kontexte
- **Zusammenfassungen**: Automatische Zusammenfassungen langer Konversationen
- **Multi-User Support**: User-IDs für Konversationen
