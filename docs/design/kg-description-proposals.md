# Beschreibungsvorschläge für geteilte Entitäten

**Issue:** #1753 (Folge von #1747 und #1752)
**Status:** gebaut 2026-12-14, dunkel hinter `KG_DESCRIPTION_PROPOSALS_ENABLED` (Vorgabe `false`).
Migration `pc20261214b_kg_desc_proposals` — **der Deploy braucht `--migrate`**, auch bei ausgeschaltetem Schalter.

---

## 1. Ausgangslage

Seit #1747 bekommt eine Entität, die weiter geteilt ist als ihre Quelle, aus dieser Quelle weder Beschreibung
noch weitere Typen. Auf einer Instanz, deren Graph auf die Haushalts-Stufe gehoben wurde, ist das der Regelfall:
geteilte Entitäten ohne Beschreibung bleiben ohne. Beschreibungen fehlen dann dem Abgleicher (er unterscheidet
Dubletten an ihnen) und den Menschen, die den Graphen lesen.

Entscheidung des Eigentümers: Die verworfene Angabe wird nicht fallen gelassen, sondern als **Vorschlag**
aufbewahrt, den nur der Eigentümer der Quelle sieht. Er gibt frei (auf Wunsch bearbeitet) oder lehnt ab. Vor der
Freigabe sieht niemand sonst etwas. Weder Freigabe noch Ablehnung rufen ein Sprachmodell auf.

## 2. Speicherung

Tabelle `kg_description_proposals`, Modell `KgDescriptionProposal`, einziger Leser und Schreiber
`services/kg_description_proposals.py`.

| Spalte | Bedeutung |
|---|---|
| `user_id` (NOT NULL, FK `users`, CASCADE) | Eigentümer der **Quelle**, nicht der Entität |
| `entity_id` (FK `kg_entities`, CASCADE) | die Entität, für die vorgeschlagen wird |
| `status` | `pending` · `approved` · `rejected` · `superseded` |
| `proposed_description` | der Text; bei **jedem** Abschluss `NULL` |
| `proposed_types` | nur Typen, die die Entität nicht trägt; bei jedem Abschluss leer |
| `source_kind`, `document_id`, `conversation_id` | Herkunft; beide Verweise echte Fremdschlüssel mit CASCADE |
| `rejected_digests` | Schlüssel-Hashes abgelehnter Angaben, nie der Text |
| `source_tier`, `entity_tier_at_capture` | Stand beim Erfassen, nur zur Nachvollziehbarkeit |
| `created_at`, `updated_at`, `resolved_at`, `resolved_by_user_id` | Verlauf; die Zeile ist das Protokoll |

Teil-UNIQUE `(user_id, entity_id) WHERE status = 'pending'`, Index `(user_id, status)`, je ein Index auf den
Fremdschlüsseln. Alles im ORM **und** in der Migration deklariert.

**Kein Atom.** Die Zeile hat keine Stufe, kein Embedding und keine `atom_id`. Damit ist sie für `circle_sql`, den
polymorphen Speicher, die Graph-Expansion, die Föderation und den Abgleicher nicht erreichbar — nicht durch einen
Filter, der vergessen werden kann, sondern weil diese Pfade die Tabelle nicht kennen. Ein Quelltext-Test
(`test_kg_description_proposals_boundary.py`) schlägt an, sobald eine weitere Datei die Tabelle, das Modell oder
den Dienst nennt.

**Kein Text ohne Löschanker.** Ohne auflösbare Quellzeile entsteht kein Vorschlag: ein Chat-Zug ohne Zeile in
`conversations`, ein nicht mehr vorhandenes Dokument, ein Chat-Upload ohne Dokument und — bei eingeschalteter
Anmeldung — ein Zug ohne Identität. Wird die Unterhaltung oder das Dokument gelöscht, verschwindet die Zeile über
CASCADE; es gibt keinen Aufräumpfad, der vergessen werden könnte.

## 3. Erfassen

`resolve_entity` nimmt einen optionalen `proposal_source` (Art, `document_id` / `conversation_id`, Eigentümer).
Nur die beiden Extraktions-Aufrufer übergeben ihn: Chat-Zug (`extract_and_save`) und Dokument (Ingest-Hook).
Erinnerungs-Brücke, Nachlauf und Notizen übergeben ihn nicht — sie tragen ohnehin keinen Inhalt.

Erfasst wird genau dort, wo `_bump` die Anreicherung verweigert. Das Prädikat ist **dasselbe**
(`_content_refused`), nicht eine zweite Fassung daneben:

1. die Entität ist weiter geteilt als die Quelle (#1747), **oder**
2. die Entität gehört nicht dem Eigentümer der Quelle (#1752).

Die zweite Verweigerung erfasst ebenfalls, weil sie denselben Grund hat: Die Reichweite der Entität ist durch die
Quelle nicht gedeckt, und genau das soll der Eigentümer entscheiden statt eines Stufenvergleichs. In der Praxis
trifft sie nur **eigentümerlose** Entitäten — die Kaskade findet nur eigene und eigentümerlose. Der Dienst prüft es
trotzdem selbst: Die Entität muss dem Eigentümer der Quelle gehören oder niemandem. **Eine Entität eines anderen
Nutzers bekommt nie einen Vorschlag**, gleich was der Aufrufer übergibt.

Erfasst wird nur, was `_bump` geschrieben hätte: die Beschreibung, wenn die Entität keine hat, und Typen, die sie
nicht trägt. Eine generische Personenbeschreibung (`is_generic_person_description`) wird nicht erfasst.

Schalter aus: `_bump` kehrt exakt wie bisher zurück, es entsteht keine Zeile, die Routen antworten 404, der
Abschnitt fehlt. Zwei Dinge laufen unabhängig vom Schalter, damit Bestand aus einer eingeschalteten Zeit nicht
verwaist: das Umhängen bei `merge_entities` und die Aufbewahrungs-Aufgabe.

## 4. Lebenszyklus

- **Ein Vorschlag je (Eigentümer, Entität).** Ein neuer Kandidat **mit** Beschreibung ersetzt den offenen ganz
  (Text, Typen, Quelle). Ein Kandidat ohne Beschreibung und ohne neue Typen ändert nichts. Typen allein legen
  einen Vorschlag an oder ergänzen den offenen — aber nur, wenn sie aus **derselben Quelle** stammen wie dieser.
  Die Zeile hat einen Löschanker; ein Typ aus einer anderen Quelle würde deren Löschung überleben und unter der
  falschen Quelle angezeigt, deshalb wird er verworfen. Die ergänzte Liste ist auf 12 Typen begrenzt und
  unterscheidet keine Groß-/Kleinschreibung. Das Anlegen ist ein `INSERT … ON CONFLICT` auf dem Teil-UNIQUE,
  damit gleichzeitige Extraktionen nicht zwei Zeilen erzeugen.
- **Anker eines Chat-Zugs** ist nur eine Unterhaltung, die dem Sprecher gehört. Eine fremde oder eigentümerlose
  Unterhaltung (geteilter Raum) verankert nichts: Ihr Eigentümer könnte sie nicht löschen.
- **Abgelehntes kommt nicht wieder.** Ein Kandidat, dessen Hash in `rejected_digests` einer Zeile desselben
  Eigentümers zu dieser Entität steht, wird nicht angelegt; Typen werden einzeln geprüft.
- **Die Entität bekommt anderweitig eine Beschreibung:** Der Textteil entfällt. Beim Auflisten und in der
  Aufräum-Aufgabe wird der Vorschlag `superseded` — oder bleibt nur mit Typen offen, wenn welche übrig sind.
- **Merge:** `merge_entities` hängt alle Zeilen des Verlierers in derselben Transaktion an den Überlebenden —
  auch abgeschlossene, damit eine Ablehnung weiter gilt. Hat derselbe Eigentümer dort schon einen offenen
  Vorschlag, wird der ältere `superseded`.
- **Grabstein, Soft-Delete, Entität gehört inzwischen jemand anderem:** wird beim Lesen und bei der Freigabe
  geprüft und der Vorschlag dann `superseded`. Bewusst kein Haken in jedem Löschpfad — der wäre der nächste, der
  vergessen wird.
- **Nie automatisch anwenden.** Auch wenn Entität und Quelle später auf derselben Stufe liegen: Nur eine
  ausdrückliche Freigabe schreibt.
- **Aufbewahrung** als Konstanten im Dienst, nicht als Umgebungsvariablen (sie sind Teil des Datenschutz-Entwurfs,
  kein Stellrad): offen 90 Tage seit der letzten Änderung, abgelehnt (ohne Text) 365 Tage, freigegeben und
  `superseded` 30 Tage. Eingebaute Aufgabe `kg_description_proposal_retention`, täglich, nicht am Schalter
  aufgehängt — ein ausgeschaltetes Feature darf Texte nicht über ihre Frist hinaus behalten.

## 5. Ablehnung

Text und Typen werden gelöscht; an ihre Stelle tritt je Angabe ein **HMAC-SHA256** über die normalisierte Angabe
(NFKC, Kleinschreibung, Leerraum zusammengezogen, Schlusspunkt entfernt), gebunden an den Eigentümer. Der Schlüssel
ist `HMAC-SHA256(SECRET_KEY, "renfield/kg-description-proposals/rejected-digest/v1")`.

Ein bloßer Hash wäre ein Bestätigungs-Orakel: Wer die Tabelle lesen kann (Sicherung, Datenbankzugang), könnte
einen vermuteten Satz hashen und vergleichen. Mit dem abgeleiteten Schlüssel lässt sich der Wert aus der Datenbank
allein nicht nachrechnen.

Renfield hatte bisher keine zweckgebundene Schlüsselableitung (`secret_encryption` leitet einen einzigen
Fernet-Schlüssel ab, die übrigen Stellen nutzen `SECRET_KEY` direkt). Das Zweck-Etikett hier ist die erste; weitere
Zwecke bekommen ein eigenes Etikett statt denselben abgeleiteten Schlüssel.

Grenzen, bewusst hingenommen: Der Hash ist nicht an die Entität gebunden (sonst gälte die Ablehnung nach einem
Merge nicht mehr). Nach einer Rotation von `SECRET_KEY` passen alte Hashes nicht mehr; ein abgelehnter Text kann
dann einmal wieder vorgeschlagen werden. Eine sinngleiche Umformulierung ist ein anderer Text.

## 6. Freigabe

Nur `proposal.user_id`. Die Identität kommt aus der Berechtigungs-Abhängigkeit der Route, nie aus einem Parameter.

1. Embedding für Name + Text berechnen — **vor** jeder Sperre, wie beim Merge.
2. Entität `FOR UPDATE` sperren, Lebendigkeit erneut prüfen; den Vorschlag ebenfalls sperren (eine gleichzeitige
   Entscheidung gewinnt, die zweite bekommt 404). Beide gesperrten Abfragen laufen mit `populate_existing`: Die
   Sitzung hält die Zeilen schon aus dem ungesperrten Lesen vor dem Embedding-Aufruf, und ohne die Option prüfte
   alles nach der Sperre diesen alten Stand (dieselbe Falle wie im Abgleicher).
3. Die Beschreibung muss noch leer sein, sonst 409 `description_present`.
4. Text prüfen: beschnitten, höchstens 1000 Zeichen, bei Personen nicht generisch.
5. Gewählte Typen übernehmen; sie müssen eine Teilmenge von `proposed_types` sein.
6. Embedding setzen, Status `approved`, Text `NULL`.

Die Freigabe auf eine **eigentümerlose** geteilte Entität ist erlaubt (nur bei leerer Beschreibung) — mit dem
Text **wie vorgeschlagen**. Einen bearbeiteten Text auf eine Entität, die nicht die eigene ist, darf nur
freigeben, wer `KG_MANAGE` hat (403 `edit_not_allowed`): Dieselbe Berechtigung verlangt `PUT /entities/{id}`,
und ohne sie wäre das Bearbeiten-Feld ein Schreibweg auf geteilte Entitäten für jeden, der einen Vorschlag dazu
bekommen kann. Freigeben und Ablehnen sind wie die übrigen Schreibrouten des Graphen ratenbegrenzt. Stufen und
Kanten werden nicht neu berechnet. Protokoll ist die Zeile selbst plus eine Logzeile, die nur Kennungen trägt.

Ein bearbeiteter Text für einen Vorschlag, der nur Typen enthält, wird abgelehnt (`description_not_proposed`): Die
Freigabe ist kein allgemeiner Schreibweg auf Entitäten.

## 7. Schnittstelle

Unter `/api/knowledge-graph`, alle hinter `KG_VIEW` wie die Merge-Vorschläge (der Eigentümer arbeitet seine eigene
Schlange ab). Schalter aus = 404. Fremde und unbekannte Kennung = dieselbe 404.

| Route | Wirkung |
|---|---|
| `GET /description-proposals` | eigene offene Vorschläge, nach dem verzögerten `superseded` |
| `POST /description-proposals/{id}/approve` | Body `{description?, types?}`; fehlt `description`, gilt der vorgeschlagene Text, fehlt `types`, gelten alle |
| `POST /description-proposals/{id}/reject` | Ablehnung, siehe §5 |

Verweigerungen der Freigabe tragen einen Code, keinen Satz (`description_present`, `entity_gone`,
`description_generic`, `description_empty`, `description_too_long`, `types_not_proposed`,
`description_not_proposed`, `nothing_to_apply`); die Oberfläche übersetzt ihn.

Bewusst **nicht** vorhanden: eine Route für „ignorieren", eine Admin-Route auf die Tabelle, eine Zählung, eine
Benachrichtigung, ein Live-Ereignis, eine Kiosk-Kachel.

Die Quelle wird nur genannt, solange der Aufrufer sie noch lesen kann (derselbe Kreis-Filter wie sonst): bei einem
Dokument der Titel, bei einem Gespräch das Datum. Sonst nur die Art.

## 8. Oberfläche

`DescriptionProposalsSection` auf `/brain/review`, direkt unter den Merge-Vorschlägen, am Schalter
`kg_description_proposals_enabled` aus `/api/config/features`; fehlt ganz, wenn nichts offen ist.

Eine Karte zeigt: Name und Art der Entität; die Stufe als Abzeichen **und** als Satz „Sichtbar für: …" (Symbol und
Text, nie Farbe allein); den vorgeschlagenen Text mit „Bearbeiten"; die Typen als Umschalter; die Quelle; den
Hinweis „Nach Freigabe sehen alle, die diese Entität sehen, den Text."; „Ablehnen" und „Freigeben". Beide Knöpfe
sind gleichrangig und „Ablehnen" steht zuerst — die Freigabe ist die folgenreiche Handlung.

Keine Sammelaktion und kein Rückgängig-Fenster: Jede Freigabe teilt einen Text aus einer privaten Quelle und soll
eine einzelne, bewusste Entscheidung sein. Der Text wird als Text gerendert, nie als Markup.

## 9. Bedrohungen

| Weg, auf dem ein Vorschlag jemand anderem sichtbar würde | Antwort |
|---|---|
| Listen-Endpunkt liefert fremde Zeilen | Abfrage immer mit `user_id` des Aufrufers; fremde Kennung bei Freigabe/Ablehnung = 404 wie unbekannt. Test mit zweitem Nutzer, Gegenprobe durch Entfernen des Filters. |
| Zählung oder Benachrichtigung verrät, dass es etwas gibt | Es gibt keine: kein `total`, kein Zähler in der Navigation, keine Benachrichtigung. Die Liste trägt nur `proposals`. |
| Protokoll | Logzeilen tragen nur Kennungen und die Art der Quelle; ein Test liest die Log-Aufrufe des Dienstes aus dem Syntaxbaum und lässt nur diese Argumente zu. |
| Kiosk und `/ws/user` | Der Dienst sendet kein Ereignis und füllt keine Kachel; ein Test sucht im Dienst nach den Namen dieser Wege. |
| Werkzeuge mit `KG_MANAGE` (Admin-Bereinigung, Merge) | Sie lesen `kg_entities`, nicht diese Tabelle. Es gibt keine Admin-Route darauf; ein Admin sieht nur eigene Vorschläge. Der Merge hängt um, ohne den Text zu lesen. |
| Föderation, Graph-Expansion, Retrieval | Die Zeile ist kein Atom und hat kein Embedding (§2). Test: zweiter Nutzer und ein Peer lesen die Entität auf jedem dieser Wege und finden den Text nicht; nach der Freigabe finden sie ihn. |
| Ablehnungs-Hash als Orakel | HMAC mit zweckgebunden abgeleitetem Schlüssel statt bloßem Hash (§5). |
| Text überlebt seine Quelle | Fremdschlüssel mit CASCADE auf Unterhaltung und Dokument; ohne Quellzeile kein Vorschlag. |
| Text überlebt die Entscheidung | Jeder Abschluss setzt Text und Typen leer; Fristen löschen die Zeilen. |
| Eigentümer gibt versehentlich weiter frei als gedacht | Karte nennt die Reichweite in Worten; keine Sammelaktion; die Freigabe prüft die Entität unter Sperre neu. |

## 10. Offen

- Die Reichweite auf der Karte ist die Stufe der Entität. Eine Einzelfreigabe am Atom der Entität zeigt sie nicht —
  heute schreibt kein Code solche Freigaben für Entitäten (siehe `docs/CIRCLES.md`).
- Der Bestand geteilter Entitäten ohne Beschreibung füllt sich nur aus künftigen Erwähnungen; ein Nachlauf über
  alte Quellen ist nicht vorgesehen.
