# Circles — Zugriffsebenen im persönlichen Wissensnetz

Renfields **Circles** sind das Autorisierungsmodell über den persönlichen Wissensdaten. Kein RBAC, kein Sharepoint-Folder: eine personenzentrische Ringstruktur, die abbildet, wie Menschen ihr Wissen im echten Leben staffeln — etwas gehört *nur mir*, etwas meinen *vertrauten Nahen*, etwas dem *Haushalt*, etwas *benannten Außenstehenden*, und ein kleiner Teil *öffentlich*.

Alle Retrieval-Wege in Renfield (RAG, Knowledge Graph, Memory) ziehen Circles als Filter heran. Wer Zugriff hat, entscheidet der Circle-Graph — nicht das Dateisystem, nicht ACLs.

---

## Die fünf Stufen

| Tier | Name | Bedeutung |
|---|---|---|
| 0 | **self** | nur der Eigentümer |
| 1 | **trusted** | 1–3 engste Vertraute (Partner, enge Freunde) |
| 2 | **household** | Familie / Mitbewohner |
| 3 | **extended** | benannte Außenstehende (Kollegen, weitere Verwandtschaft) |
| 4 | **public** | jeder |

Die Leiter ist **monoton**: Tier *n* schließt alle niedrigeren Stufen ein. Wer im `household` ist, sieht *self* und *trusted* explizit **nicht**, aber alles was auf Tier 2 markiert ist. Eine Information erhält **eine** Tier-Zuweisung und ist damit vollständig beschrieben.

**Wichtig**: die Leiter ist *pro Eigentümer* definiert. Jeder Nutzer hat eine eigene Circle-Dimension, eigene Mitgliederlisten, eigene Entscheidungen — Alice' „trusted" und Bobs „trusted" sind verschiedene Mengen.

---

## Zugriffsregel (4-Zweig-Filter)

Ein Nutzer A sieht ein Atom mit Eigentümer O und Tier T wenn **eine** der folgenden Bedingungen erfüllt ist:

1. **OWNER** — A == O (der Eigentümer sieht immer alles Eigene)
2. **PUBLIC** — T == 4 (öffentliche Atome hat jeder)
3. **EXPLICIT GRANT** — in `atom_explicit_grants` existiert ein Eintrag `(atom_id, granted_to_user_id=A)` (der Notion/Drive/Dropbox-Ausnahme-Fall: *„teile dieses eine Dokument mit dieser einen Person, ohne ihre Tier-Einstufung anzufassen"*)
4. **TIER-REACH** — über `circle_memberships` ist A in einem Circle von O, dessen Tier ≤ T ist (Leiter-Reichweite)
5. **KB-SHARE** (nur Dokumente, Chunks, Fakten) — in `kb_shares` existiert `(kb_id = Wissensbasis des Dokuments, user_id = A)`. Zur Abfragezeit über `d.knowledge_base_id` ausgewertet: eine Freigabe deckt **jedes** Dokument der Wissensbasis, auch später hochgeladene oder hineinverschobene. Eigentümer des Dokument-Atoms bleibt der KB-Eigentümer.
6. **PERMISSION GRANT** (nur Dokumente, Chunks, Fakten; #1850) — in `atom_permission_grants` existiert `(atom_id = d.atom_id, permission = P)` und die AKTUELLE Rolle von A (aktiv) hält `P`. Zur Abfragezeit ausgewertet (`users.role_id` → `roles.permissions`), folgt also der Rolle; heute nur `P = 'admin'`, geschrieben von der Adressatenregel (unten „Addressee ownership“). Föderiert entfällt der Zweig wie 3 und 5.

🛑 **Bis `pc20261101` gab es keine Freigabe-Zeile.** `share_kb` schrieb je *vorhandenem* Dokument einen Grant (Zweig 3), sonst nichts: eine leere KB zu teilen speicherte nichts, ein späteres Dokument war nie gedeckt (Bob konnte seinen eigenen Upload in Alices geteilte KB nicht lesen, weil der Upload Alice gehört), und mit dem letzten Dokument verschwand die Freigabe. Auch die KB-Routenrechte (wer hochladen darf) wurden aus denselben Grants abgeleitet. Diese Alt-Grants bleiben bestehen und öffnen weiter ihre Dokumente (Zweig 3), geben seit #1446 aber **keine KB-Stufe** mehr (siehe unten „Eine KB-Freigabe kommt NUR aus `kb_shares`“). `revoke_kb_share` löscht die Zeile UND die Alt-Grants des Nutzers auf den Dokumenten der KB; `move_documents` löscht die Grants der verschobenen Dokumente (sie wanderten sonst mit dem Atom aus der geteilten KB heraus; zum Eigentümerwechsel beim Verschieben siehe „Moving and deleting documents"). Beides traf bis #1850 nur zu, weil kein Code einen Einzeldokument-Grant schrieb. Seit #1850 trägt `atom_explicit_grants.origin` die Markierung: NULL = aus einer Freigabe abgeleitet (wird bei Verschieben/Widerruf gelöscht und von der Alt-Grant-Auswertung gezählt), `'addressee'` = Mitadressat eines Dokuments (gehört dem Dokument, bleibt bei Verschieben und Widerruf).

### Eine KB-Freigabe kommt NUR aus `kb_shares` (#1446)

Eigentümerentscheidung (a): ein Grant auf ein Dokument öffnet **dieses** Dokument und seine Fakten (Zweig 3, `circle_sql` und `can_access_atom`), aber nie die KB. `get_user_kb_permission_level(s)`, `list_user_shared_kb_ids`, `list_kb_shares` und darüber `check_kb_access` sowie die KB-Liste (`GET /api/knowledge/bases`, die einzige Datenquelle der Oberfläche) lesen nur noch `kb_shares`. Vorher setzte EIN Grant auf ein Dokument die ganze KB mit der Stufe des Grants (bis `admin`) in die Liste der Person.

🛑 **Vorbedingung des Deploys: `bin/backfill_kb_shares.py` ist gelaufen und meldet `clean: 0`.** Sonst verlieren Alt-Freigaben, die nur als Grants existieren, die KB in der Liste und jedes KB-Recht (Hochladen, Schreiben) — sie behalten die Dokumente, das Verhalten schliesst also, ist aber falsch. Beim Start schreibt das Backend eine WARNUNG mit den Zahlen (`_warn_uncovered_kb_shares`, nur Zahlen, nie eine Aktion; im Hintergrund und auf 30 s begrenzt, denn vor dem Backfill ist die Abfrage quadratisch in den Grants). Lesende Zählabfrage (alle Paare ohne `kb_shares`-Zeile):

```sql
SELECT COUNT(*) FROM (
  SELECT DISTINCT d.knowledge_base_id, g.granted_to_user_id
  FROM atom_explicit_grants g
  JOIN atoms a ON a.atom_id = g.atom_id
  JOIN documents d ON a.source_table = 'documents' AND a.source_id = d.id::text
  WHERE d.knowledge_base_id IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM kb_shares ks
                    WHERE ks.kb_id = d.knowledge_base_id AND ks.user_id = g.granted_to_user_id)
) p;
```

Sie muss vor dem Deploy **gleich der Zahl der verdächtigen Paare** des Trockenlaufs sein (dort `suspicious: N`), d. h. `clean: 0`. Verdächtige Paare zählen nicht gegen die Vorbedingung, sie warten auf den Eigentümer.

🛑 **Verdächtige Paare wandelt der Backfill NIE um.** Vor #1464 behielt eine Dokumentverschiebung ihre Grants; ein Grant kann also mit seinem Dokument in eine andere KB gewandert sein, und ihn umzuwandeln teilte die ganze Ziel-KB (Alice teilt „Haus“ mit Bob, verschiebt ein Dokument nach „Privat“ — nach dem Backfill sähe Bob ganz „Privat“). Die alte Verschiebung hinterliess KEINE Spur: sie setzte nur `documents.knowledge_base_id` (`documents` hat kein `updated_at`, das Atom blieb unberührt, kein Protokollsatz). Darum begrenzen die Merkmale die WIRKUNG einer Umwandlung (`kb_shares_service.UNCOVERED_PAIRS_SQL`; Fehlalarm vor falscher Freigabe): eine `kb_shares`-Zeile fügt genau die KB-Dokumente hinzu, auf die die Person keinen Grant hat — jedes solche Dokument macht das Paar verdächtig, gleich wann es kam. `partial` (ein Dokument, das beim Grant schon existierte, trägt keinen Grant der Person; das alte `share_kb` gewährte JEDES Dokument in einer Anweisung; ein Dokument ohne Atom zählt mit — es war nie gewährbar, eine `kb_shares`-Zeile öffnet es), `added_after_grant` (ein NACH dem Grant hinzugekommenes Dokument trägt keinen — die privaten Uploads nach einer Verschiebung, aber auch jeder Upload in eine echt geteilte KB seither, also die Lücke, die #1464 schloss: Fehlalarm, den die Eigentümerin mit `--adopt` entscheidet). Dazu die Spurmerkmale `foreign_granter` (ein Grant stammt nicht vom heutigen KB-Eigentümer — trifft auch Freigaben durch einen Admin), `split_batch` (dieselbe Freigabe-Anweisung — Person, Gewährender, `granted_at` — hat Grants auf Dokumenten, die heute in einer ANDEREN KB liegen) und `kb_younger_than_grant` (die KB ist jünger als ein Grant). Wer zwischen den eigenen KBs verschiebt, setzt nie `foreign_granter`, und (a) erneutes Teilen der Quelle, (b) Löschen der Geschwister oder der Quelle, (c) gemeinsames Umziehen aller Dokumente tilgen auch `split_batch`. Ein sauberes Paar gewinnt daher KEIN Dokument, das die Person nicht schon lesen kann. Nicht erkennbar bleibt nur: Dokumente, von ihrer Eigentümerin ohne Spur (a–c) in eine KB verschoben, die ÄLTER als der Grant ist und nichts als sie enthält — die Umwandlung teilt dann nur die Dokumente, die SPÄTER dorthin hochgeladen ODER VERSCHOBEN werden. Darum listet der Trockenlauf auch jedes SAUBERE Paar (`CLEAN (converted by --commit)`, Ids, Grants, Stufe, `kb_docs`, `docs_after_grant`) — vor `--commit` lesen. Verdächtige Paare stehen mit Ids, Zahlen, Stufe und Gründen (keine Titel) daneben, `--commit` überspringt sie; die Eigentümerin übernimmt ein Paar ausdrücklich mit `--adopt KB_ID:USER_ID --commit --log f.json` (protokolliert, `--revert --log f.json` nimmt es zurück).

🛑 **Nach einem `pc20261101`-Downgrade → Upgrade muss der Backfill erneut laufen.** Der Downgrade schreibt jede Freigabe als Grants je Dokument zurück, der erneute Upgrade legt nur die leere Tabelle an (die Migration bleibt unverändert und leitet bewusst NICHTS selbst ab — die Verdachtsprüfung braucht die Entscheidung des Eigentümers). Bis dahin fehlt allen Freigaben die KB-Stufe.

`revoke_kb_share` löscht weiter die Grants der Person auf den Dokumenten der KB (sonst blieben die alten Dokumente nach dem Entzug lesbar); `share_kb` fasst Grants nicht mehr an.

🛑 **Wer nur Grants hält, steht trotzdem in der Freigabeliste.** `list_kb_shares` / `GET /api/knowledge/bases/{id}/permissions` liefert neben den `kb_shares`-Zeilen (`kind: "kb_share"`) jede Person OHNE `kb_shares`-Zeile, die noch Grants auf Dokumenten der KB hält (`kind: "document_grants"`, `permission: null`, `documents: n`, `can_delete: false`) — genau der verdächtige Fall: sie liest diese Dokumente weiter, und ohne den Eintrag könnte die Eigentümerin das weder sehen noch entziehen. Entzogen wird er wie eine Freigabe (`DELETE …/permissions/{user_id}`, dieselben Rechte: Eigentümerin, `kb.all`, Admin-Freigabe); einen Löschschalter hat er nicht.

Revert-Überlappung: ein Backfill, der nach einem Entzug erneut läuft, schreibt dasselbe `granted_at` (MAX der Alt-Grants); ein `--revert` mit dem ALTEN Protokoll löscht diese neue Zeile mit. Harmlos — sie ist Backfill-Ausgabe derselben Grants, ein weiterer Lauf legt sie wieder an.

Die Zweig-Logik wird einmal zentral formuliert in `services/circle_sql.py` und in jedes Retrieval-Modul als SQL-`WHERE`-Klausel injiziert — kein Retrieval-Code schreibt die Policy selbst.

**Edge-Case — Single-User-Mode**: bei `AUTH_ENABLED=false` wird die gesamte Filterlogik übersprungen (OR-Short-Circuit). Ein einzelner Nutzer sieht alles, unabhängig von Tiers.

**Ausnahme — Federation (`peer`)**: der Single-User-Bypass gilt **nur für lokale Aufrufer**. Eine föderierte Peer-Query reicht eine `PeerScope(owner_id, tier)` bis in den Filter; jedes Retrieval-Modul filtert dann weiter, auch bei `AUTH_ENABLED=false`. Der Filter lässt die Zweige „Owner-Gleichheit", „expliziter Grant" und „KB-Share" weg, und es bleibt beweisbar `(public) ODER (DIESER Eigentümer UND seine gewährte Stufe)`.

🛑 **Beide Hälften sind tragend.** Die Stufe allein genügt nicht: ohne die Bindung an `peer_users.circle_owner_id` sähe der Peer seine Stufe bei *jedem* Eigentümer der Instanz.

🛑 **Seit 2026-10-27 (F-ID-3) gibt es im peer-bezogenen Zweig gar keine `asker_id` mehr.** Hier stand bis dahin: die föderierte `asker_id` sei `PeerUser.remote_user_id`, ein FK-gebundener lokaler `users.id`, der „im Single-User-Haushalt strukturell = Owner-ID" sei — und die bei der Paarung gesetzte `CircleMembership`-Zeile sei kollisionssicher. Beides stimmte nicht mehr: der Haushalt ist seit dem **2026-09-23** auth-on mit sieben Konten, und die Mitgliedschaft war die Kollision, nicht ihre Abwehr. Am 2026-10-27 brach genau das die erste echte Paarung — auf xidra am Fremdschlüssel (500), im Haushalt still auf die falsche Person. Die Stufe steht jetzt als `peer_users.granted_tier` an der Paarung, und der Filter nennt den Peer, statt sich eine lokale Kennung zu leihen.

**Benutzen und Sehen einer Kopplung (`FEDERATION_PEERS_VISIBLE_TO_ALL`, standardmäßig aus).** Eine Kopplung gehört EINEM Konto (`peer_users.circle_owner_id`), aber jedes lokale Konto kann sie benutzen: die Fragerseite schlägt den Peer nur über `id` und `revoked_at IS NULL` nach. Die Liste (`GET /api/federation/peers`, Seite `/settings/circles/peers`) zeigte sie dagegen nur dem Eigentümer — wer eine Kopplung benutzen konnte, sah weder, dass es sie gibt, noch auf wessen Freigabe sie ruht. Mit dem Flag sieht jedes Konto alle aktiven Kopplungen der Instanz samt `paired_by`; widerrufen dürfen der Eigentümer und ein Konto mit `admin`. Aus = unverändert, byte-identische Antwort.

🛑 **Eine Kopplung gewährt nie Stufe 0 (#1689).** „Selbst“ gehört allein dem Eigentümer; eine Kopplung auf 0 hätte der Gegenseite alles geöffnet, was er für sich behält. Route, Kopplungsdienst, `PeerScope` und der CHECK `ck_peer_users_granted_tier` lassen nur 1 bis 4 zu; die weiteste Freigabe ist „vertraut“ (1). Die Migration `pc20261130_peer_tier_floor` hätte eine vorhandene 0 auf 4 verengt — am 2026-11-30 gab es auf keiner Instanz eine.

🛑 **Die Stufe an der Zeile gilt für die Richtung HEREIN, nicht hinaus.** `granted_tier` ist, was DIESE Instanz der Gegenseite gewährt: unverknüpfte Anfragen von dort erhalten die Atome des Eigentümers der Kopplung bis zu dieser Stufe, dazu Öffentliches. Was ein lokales Konto bei der Gegenseite erhält, entscheidet deren eigene Paarungszeile (deren Eigentümer, deren Stufe) — diese Instanz kennt sie nicht. Die Seite sagt deshalb beides getrennt: „Du bist hier verknüpft und fragst als du selbst“ (verknüpft — die Gegenseite antwortet erst dann mit der Reichweite des verknüpften Kontos, wenn sie ihre Hälfte der Verknüpfung ebenfalls hält; eine lokale Zeile beweist das nicht) bzw. „die Gegenseite legt die Stufe fest“ (unverknüpft) für die eigene Anfrage, und „erhält von hier, was `<paired_by>` auf Stufe X teilt“ für die Gegenrichtung. Wer die beiden Richtungen in einem Satz zusammenzieht, verspricht dem Konto eine Reichweite, die es nicht hat.

🛑 **`linked` ist die Verknüpfung des AUFRUFENDEN Kontos, nie die eines anderen** — und nur, solange `FEDERATION_IDENTITY_LINKS_ENABLED` an ist, denn sonst sendet die Fragerseite keinen `querier_ref`. Die Verknüpfungen anderer Konten liest die Liste gar nicht erst; `GET /api/federation/links/mine` bleibt die einzige Liste von Verknüpfungen. Ein fremdes Konto erhält `remote_pubkey` (öffentlich, Filterschlüssel der eigenen Prüfprotokoll-Zeilen), aber kein `remote_user_id`.

🛑 **Eine Verknüpfung legt jedes Konto nur für SICH SELBST an (entschieden 2026-11-14).** Sie leiht der Gegenseite die volle eigene Reichweite eines lokalen Kontos anstelle der gewährten Stufe; darum kommt das verknüpfte Konto immer aus der angemeldeten Sitzung, nie aus dem Anfragerumpf. Der Handschlag (`/links/offer` → `accept` → `complete`) steht nur dem Eigentümer der Kopplung offen; ein Konto mit `admin` kann sich über `POST /api/federation/user-links` selbst verknüpfen, auch an einer fremden Kopplung — aber kein anderes Konto (bis dahin nahm die Route `local_user_id` aus dem Rumpf und verlieh so die Reichweite eines Kontos ohne dessen Einwilligung). `GET /user-links` zeigt den `querier_ref` nur dem Konto, dem er gehört. Entfernen darf das verknüpfte Konto selbst und ein Konto mit `admin`. Der Widerruf einer Kopplung löscht ihre Verknüpfungen (die Zeile lebt beim Neukoppeln unter derselben `id` wieder auf), und ein deaktiviertes Konto wird über seine Verknüpfung nicht bedient. Ein Konto, dem die Kopplung nicht gehört, benutzt sie unverknüpft; ob es sich selbst verknüpfen können soll, ist offen.

**Jeder Widerruf wird verzeichnet** — Kopplung wie Verknüpfung, in derselben Transaktion, als Zeile in `federation_query_log` mit `direction='revoke'`: Kopplung, Zeitpunkt, Grundlage (`identity_basis` = `owner` / `self` / `admin`) und in `query_text` ein JSON nur aus Kennungen (handelndes Konto, betroffenes Konto, Eigentümer, Kopplung, `as_admin`). Kein Text der Gegenseite. Entfernt ein Widerruf der Kopplung Verknüpfungen, erhält JEDE eine eigene Zeile — sie gehören meist anderen Konten; dasselbe geschieht, wenn eine widerrufene Kopplung neu gekoppelt oder erneut widerrufen wird (Altbestand von vor dem 2026-11-14). 🛑 `user_id` bleibt auf diesen Zeilen NULL (Migration `pc20261114_fed_log_user_null`, vor dem Rollout; ein CHECK hält fest, dass nur Widerrufszeilen ohne Konto sein dürfen): der Fremdschlüssel hat keine Löschregel und die Zeilen bleiben zwei Jahre — unter einem Konto abgelegt, wäre dieses Konto so lange nicht löschbar. Die Zeilen sind keine Anfragen: Die Anfrageliste auf `/brain/audit` zeigt sie nicht; seit #1558 stehen sie dort in einem eigenen Abschnitt „Beendete Kopplungen und Verknüpfungen“ (`GET /api/federation/audit/revocations`), sichtbar für das betroffene Konto, das handelnde und jeden `admin`, mit Namen statt Kennungen und von der Gegenseite nur dem verifizierten Instanznamen. Aufbewahrung: Anfragen 90 Tage, Widerrufe `FEDERATION_REVOCATION_RETENTION_DAYS` (Standard 730). Einzelheiten: `docs/FEDERATION_PAIRING.md` §3b.

**Wie eine Kopplung heißt (`FEDERATION_INSTANCE_NAME`).** Eine Paarungszeile trug nur den Namen der PERSON, die gekoppelt hat (`remote_display_name`); gehören beide Instanzen derselben Person, hieß jede Seite bei der anderen wie diese Person. Jetzt sendet jede Instanz ihren eigenen Namen als eigens signierten Anhang (`instance_name` + `instance_name_signature`, außerhalb jeder signierten Nutzlast — eine ältere Gegenstelle ignoriert ihn) mit Kopplungsangebot und -antwort, jeder Anfrage und jeder Erreichbarkeitsprüfung; die Gegenseite legt ihn in `peer_users.remote_instance_name` ab. Angezeigt wird überall „Instanz · Person“; Rückfall auf der Peer-Seite, im Prüfprotokoll und in der Chat-Statuszeile: Instanzname → Host des gespeicherten Endpunkts → Person allein. Der Kiosk zeigt nie einen Host (seine Nutzlast trägt keine Adresse): dort der verifizierte Instanzname, sonst die Person allein.

🛑 **Der Instanzname ist Anzeigetext, nie Kennung.** Er wird nur von einem authentifizierten, nicht widerrufenen Peer und nur mit gültiger Anhang-Signatur übernommen (NFKC, 64 Zeichen, ohne Steuer-, Format- und leere Füllzeichen, mindestens ein Buchstabe oder eine Ziffer, höchstens eine Änderung je Kopplung in zehn Minuten); ein ungültiger Anhang wird verworfen, die Anfrage selbst gilt. Er ist Text, den die GEGENSEITE wählt: in die Werkzeugbeschreibung, die das Modell liest, kommt er nur mit dem eigenen Schalter `FEDERATION_PEER_NAME_IN_TOOL_DESCRIPTION_ENABLED` (standardmäßig aus, ungemessen) und dann nur in einer Positivlisten-Form von höchstens 32 Zeichen — die begrenzt Form und Länge, nicht den Inhalt. Nachgeschlagen wird weiter ausschließlich über `peer_<id>` und den Schlüssel. Das Prüfprotokoll führt ihn als eigenen Schnappschuss (`peer_instance_name_snapshot`): alte Zeilen tragen keinen und zeigen die Person allein — nie den heutigen Namen der Kopplung.

**Erreichbar heißt erreichbar (`FEDERATION_REACHABILITY_ENABLED`, standardmäßig aus).** `last_seen_at` ist der Zeitpunkt der letzten ANFRAGE der Gegenseite und bleibt das. Mit dem Flag kommt ein signierter Rundlauf dazu (`POST /api/federation/peer/ping`, nur einem gekoppelten, nicht widerrufenen Schlüssel beantwortet), dessen Ergebnis die Peer-Seite und der Kiosk dreiwertig zeigen: erreichbar / nicht erreichbar / **unbekannt**. Geprüft wird periodisch, aber verbrauchergebunden — alle fünf Minuten je Kopplung, solange mindestens ein Kiosk verbunden ist (eine vom Eigentümer am 2026-11-14 genehmigte Ausnahme von der Kein-Polling-Regel: Erreichbarkeit einer anderen Instanz lässt sich nur durch Fragen erfahren; begrenzt auf diesen Takt, eine kleine signierte Anfrage je Kopplung, Anspruch je Kopplung und ausgehendes Kontingent) — und wenn jemand auf der Peer-Seite „Jetzt prüfen“ drückt (Eigentümer, `admin`, mit `FEDERATION_PEERS_VISIBLE_TO_ALL` jedes Konto). Eine Prüfung ist keine Anfrage: sie verschiebt `last_seen_at` nicht und schreibt keine Prüfprotokoll-Zeile. Einzelheiten: `docs/FEDERATION_PAIRING.md` §3a.

### System KBs are per owner (chat uploads, meetings)

The filter makes the KB a document is filed into decide who reads it: the OWNER branch reads `kb.owner_id`
(atom-owner fallback `d.atom_id → atoms.owner_user_id`), and the TIER-REACH branch keys on
`circle_memberships.circle_owner_id = kb.owner_id`. Until this change `chat_upload._get_or_create_default_kb`
("Chat Uploads", `CHAT_UPLOAD_DEFAULT_KB_NAME`) and `meeting_pipeline._resolve_meetings_kb` ("Meetings") took the
OLDEST KB of that name regardless of owner — and the circles backfill (migration `pc20260420_circles_v1_schema`,
`household_backfill.backfill_kb_owner`) had given the once-ownerless system KBs to the admin. So the admin read every
user's chat uploads (whose atom owner was derived from the KB owner, i.e. also the admin) and every meeting
transcript, and a household-tier meeting was shared with the ADMIN's circle instead of its owner's.

Now both resolve by **(name, owner)** via `ingest_common.get_or_create_owned_kb`, the same as the ingest inboxes:
the uploader / meeting owner gets their own KB. No identity (auth off) → the shared ownerless KB of that name, never
somebody's. An ownerless shared KB is **not** a fix for the auth-on case: the membership branch never matches a NULL
`kb.owner_id` (a household-tier meeting would reach nobody but its owner), chat uploads' atom owner would fall back to
the first user (the uploader would lose their own upload), and the per-KB hash dedupe
(`uq_documents_file_hash_kb`) would link a second user's upload of the same file to the first user's document.
Proof on real Postgres: `tests/backend/test_system_kb_per_owner_pg.py`.

**Consequence on deploy (no data migration — data changes on prod are the owner's).** On an instance where the
existing "Chat Uploads" / "Meetings" KB is owned (by the admin), every OTHER user's first upload / meeting after the
deploy creates their own KB of that name. The old KB keeps all its documents, stays readable by its owner (the admin)
exactly as before, and the admin's own new uploads keep landing in it. Documents already in it stay exposed to its
owner until the owner moves or re-owns them. With auth on, an anonymous chat upload is refused (401) — accepted, it
would land in the ownerless KB with the first user (the admin) as atom owner.

Pre-deploy check — read-only, counts only. Run it inside `BEGIN TRANSACTION READ ONLY; … ROLLBACK;` so the server
enforces that. `chat_uploads` had no uploader column when this check was written (`uploaded_by_user_id` exists since
#1459, NULL on every older row): the uploader is taken as the owner of the conversation the upload belongs to, so
uploads in a conversation without an owner (or without a conversation row) are not counted.

```sql
-- KBs and documents per system-KB name, ownerless vs owned
SELECT kb.name,
       (kb.owner_id IS NULL)  AS ownerless,
       COUNT(DISTINCT kb.id)  AS kbs,
       COUNT(d.id)            AS documents
FROM knowledge_bases kb
LEFT JOIN documents d ON d.knowledge_base_id = kb.id
WHERE kb.name IN ('Chat Uploads', 'Meetings')
GROUP BY kb.name, (kb.owner_id IS NULL)
ORDER BY kb.name, ownerless;

-- Exposure: documents in an OWNED system KB that belong to another user
-- (uploader via chat_uploads → conversations, meeting owner via meetings)
SELECT kb.name, COUNT(DISTINCT d.id) AS documents_of_other_users
FROM knowledge_bases kb
JOIN documents d          ON d.knowledge_base_id = kb.id
LEFT JOIN chat_uploads cu ON cu.document_id = d.id
LEFT JOIN conversations c ON c.session_id = cu.session_id
LEFT JOIN meetings m      ON m.transcript_document_id = d.id
WHERE kb.name IN ('Chat Uploads', 'Meetings')
  AND kb.owner_id IS NOT NULL
  AND COALESCE(m.owner_user_id, c.user_id) IS NOT NULL
  AND COALESCE(m.owner_user_id, c.user_id) <> kb.owner_id
GROUP BY kb.name;
```

If `CHAT_UPLOAD_DEFAULT_KB_NAME` is overridden on an instance, use that name instead of `'Chat Uploads'`.

### Filing into a KB is a write on that KB

Because the OWNER branch grants `kb.owner_id` every document in the KB, and `create_document_record` derives the
new document's atom owner from the KB owner, a caller-supplied `knowledge_base_id` hands the document to whoever owns
that KB. Every endpoint that files into a caller-named KB therefore requires write access on it via
`knowledge.check_kb_access(kb, user, "write", db)`: owner, `kb.all`, or an explicit `write`/`admin` share (a public
KB is read-only). `rag.manage` does not stand in for it. `POST /api/chat/upload/{id}/index` (and `/email`)
additionally requires the upload to be the caller's own: its uploader (`chat_uploads.uploaded_by_user_id`, set
server-side from the authenticated caller at upload, #1459) or the conversation's `user_id` (circle reach is enough to
READ an attachment, not to file it). Rows from before the column have NULL there and keep the owner-only rule; the
column is `ON DELETE SET NULL`, so a deleted uploader falls back to it too. Reach is still checked first. Sites
checked: `/api/knowledge/upload`, `/api/chat/upload/{id}/index` (both fixed), `/documents/move` (target
write + per-source `check_document_access`, plus the owner gate below), the ingest paths (folder, email, meetings, PDF split, auto-index):
server-resolved owner KBs, no caller KB id. Proof: `tests/backend/test_kb_write_gate.py`.

### Moving and deleting documents (#1460, #1461, #1462)

- **A move that changes the owner needs an OWNER of the document (or `kb.all`).** Write access on source and
  target is not enough. A write share lets the grantee work INSIDE the owner's KBs; it does not let him give her
  documents away, least of all to himself, because he would keep reading them as owner after the share is revoked
  (#1462). The owners of a document are everyone the filter treats as owner: the `kb_document` atom's owner AND the
  KB owner (`RAGService.document_owners`; the owner branch in `circle_sql` is an OR). A move changes the owner
  unless the target KB's owner is exactly that set (`move_changes_owner`); a move into an OWNERLESS KB counts as a
  change too. One foreign document refuses the whole batch (403). Moves between KBs of the same single owner keep
  the old rule (write on both).
- **Only settled documents move.** A document that is not `completed`, `failed` or `split_archived` (the archived
  combined original of an executed PDF split) — i.e. pending, processing, `split_pending`, `split_review` — is
  refused with 409, and the detail names the busy documents (the move dialog shows that text): the worker writes
  chunks and facts at the owner and tier it read at the start.
- **The atom follows the KB (#1460).** On a change of owner into a KB WITH an owner, `AtomService.rehome_document`
  sets the atom owner to the KB owner and the tier to the target KB's `default_circle_tier` (what a fresh filing
  there gets), and cascades both to `documents.circle_tier`, chunks, facts and fact atoms; an atom-less legacy row
  gets the tier cascade alone. Per-fact tier overrides are reset to the document tier: they were the previous
  owner's choice about her circles. Same owner: the tier stays (the owner's choice; filing elsewhere neither widens
  nor narrows it). Ownerless target: nobody to hand it to, the atom owner stays (atom-owner fallback).
- 🛑 **Documents moved across owners BEFORE #1460 have two owners** (atom owner A in a KB of B). Not repaired
  automatically (who is the rightful owner is not derivable); the move gate names both, and the next move into one
  owner's KB settles it. READS follow B alone, in retrieval and REST alike (#1469): the atom-owner fallback in
  `circle_sql` applies only where `kb.owner_id` IS NULL (no KB, an ownerless KB, a KB row that is gone). Until
  #1469 the filter let A read it as owner while the per-document gate refused her. The per-document gate
  (`check_document_access`: reindex, tier, delete) lets the atom owner through ONLY where she is the KB's
  owner, the KB has none, or there is no KB; on a two-owner row A falls to the KB rule (403 without a share), B
  decides. The atom routes (`api/routes/atoms.py`, `load_owned_atom`) still let A act on such an atom as its owner.
  Count (read-only, numbers only):

  ```sql
  SELECT COUNT(*) FROM documents d
  JOIN knowledge_bases kb ON kb.id = d.knowledge_base_id
  JOIN atoms a ON a.atom_id = d.atom_id
  WHERE kb.owner_id IS NOT NULL AND a.owner_user_id <> kb.owner_id;
  ```
- **Deleting a document purges its atoms in the same transaction (#1461).** `RAGService._delete_document_rows`
  purges the facts' atoms, deletes chunks and the row, then purges the `kb_document` atom (its grants go with it,
  FK CASCADE). `delete_knowledge_base` runs every document through it and unlinks `chat_uploads.knowledge_base_id`:
  neither `documents.knowledge_base_id` nor `chat_uploads.knowledge_base_id` has an ON DELETE action, so deleting a
  non-empty KB (or one an indexed chat upload names) used to fail outright on Postgres. The files are removed only
  AFTER the commit; a file that cannot be removed then is logged as ERROR with the document id and the path (the
  rows are gone, nothing else references it). Atoms left behind by older deletes: `bin/purge_orphan_document_atoms.py` (dry run by default;
  `--commit` writes the full list to its log BEFORE the purge commits, `complete: false`, and marks it
  `complete: true` after; no `--revert`, it is the erasure the delete promised). An orphan is an atom whose source
  row is gone AND that no live row references by `atom_id`; `__pending__` placeholders are left to the reaper.
- **Delete is the owner's switch, not a level (`kb_shares.can_delete`, `pc20261102`).** `check_kb_access(kb, user,
  "delete")` — deleting DOCUMENTS — allows the KB owner, `kb.all`, and a share with `can_delete = true`, whatever its
  level (a read share with the switch may delete, an admin share without it may not). Until #1462 `delete` fell
  through to the READ level, so every grantee could delete. **Deleting the KB itself is a separate action,
  `"delete_kb"`: KB owner or `kb.all` only — no level and no switch reaches it.** Document level
  (`check_document_access(..., "delete")`): auth off → kb.all → the atom owner (as restricted above) → the KB rule.
  A legacy per-document grant has no delete concept and never deletes. An unknown action is denied. **Who sets the
  switch:** only the KB owner or `kb.all` (`POST /bases/{id}/share`, field `can_delete`; omitted = keep the stored
  value, new share = false). An admin grantee keeps creating, changing and revoking UNSWITCHED shares; naming
  `can_delete` is refused (403), and so is changing or revoking a share that carries the switch (403 on the upsert
  and on `DELETE /bases/{id}/permissions/{user_id}`) — otherwise it could downgrade the share, or revoke and
  re-create it without the switch. The KB list returns `can_delete` (documents) and `can_delete_kb` (the KB, and
  the right to set the switch); the share list returns `can_delete` per share. **No backfill:** every existing
  share starts with false — today's admin grantees lose delete on purpose; the backfill (`bin/backfill_kb_shares.py`)
  writes false and its `--revert` spares a row that has the switch since. A write grantee therefore cannot delete
  even its own upload in a shared KB (the upload belongs to the KB owner) unless the owner gives the switch.
  **Frontend:** the KB chips on `/knowledge` carry a share button for the owner and admin grantees
  (`components/knowledge/KbShareDialog.tsx`: list, level, add, revoke; the "darf löschen" switch is operable only
  with `can_delete_kb`, shown read-only otherwise, and a switched share's level and revoke are disabled for an admin
  grantee; a row of `kind: "document_grants"` — a grantee with only per-document grants — shows "Zugriff auf n
  einzelne Dokumente" without level or switch and can only be revoked). The KB delete button appears only with `can_delete_kb`. A document's delete button follows the per-row
  `can_delete` of `GET /documents` (`_document_delete_rights`, the batch form of
  `check_document_access(..., "delete")`, proven row by row against it); rows from an endpoint without the field
  fall back to the KB list's `can_delete`. 🛑 The `document_grants` row is rendered only when the API sends
  `kind`; without it a legacy-only grantee would show as a KB share, and changing its level or switch would create
  a real `kb_shares` row (the whole KB). This branch is therefore merged only together with `fix/1463-1446`,
  which delivers `kind`/`documents`.
  Proof for all of the above: `tests/backend/test_kb_document_move_delete_pg.py`,
  `tests/backend/test_pc20261102_kb_share_can_delete_migration.py`,
  `tests/frontend/react/components/KbShareDialog.test.tsx`,
  `tests/frontend/react/pages/KnowledgePage.deleteRights.test.tsx`.

Count of orphans (read-only, numbers only):

```sql
SELECT a.atom_type, COUNT(DISTINCT a.atom_id) AS atoms, COUNT(g.atom_id) AS grants
FROM atoms a
LEFT JOIN atom_explicit_grants g ON g.atom_id = a.atom_id
WHERE a.source_id NOT LIKE '\_\_pending\_\_%' ESCAPE '\'
  AND ((a.atom_type = 'kb_document'
        AND NOT EXISTS (SELECT 1 FROM documents d WHERE d.id::text = a.source_id)
        AND NOT EXISTS (SELECT 1 FROM documents d WHERE d.atom_id = a.atom_id))
    OR (a.atom_type = 'document_fact'
        AND NOT EXISTS (SELECT 1 FROM document_facts f WHERE f.id::text = a.source_id)
        AND NOT EXISTS (SELECT 1 FROM document_facts f WHERE f.atom_id = a.atom_id)))
GROUP BY a.atom_type;
```

### Addressee ownership of auto-ingested documents (#1850)

Owner decision 2026-12-20. A watch-folder / scanner / mailbox document (and its PDF-split children, scope =
`obligation_bundles.AUTO_INGEST_SQL`) belongs to the person it is ADDRESSED to; the ingest credential's owner is
only provisional. `services/document_addressee.py`, hook `post_document_ingest` right after Schicht A
(`INGEST_ADDRESSEE_OWNERSHIP_ENABLED`: code default off, ON in every instance since #1850 — household `k8s/configmap.yaml`, xidra in `x-ren`; registered only with `SCHICHT_A_EXTRACTION_ENABLED`):

- **Matching.** The recipient facts (`empf*` / `recipient*` / `adressat*`, `document_contact_points.RECIPIENT_KIND_PREFIXES`,
  in extraction order) against the active non-device users' `first_name` + `last_name` AND the aliases an admin
  maintains per person (`users.addressee_aliases`, edited in the admin user dialog, each at least two words after
  folding): NFKC, casefold, punctuation → blank, salutations dropped (`Herr(n)`, `Frau`, `Dr.`, `Prof.` …), both name
  orders ("Last, First"). The whole value, its first line and every part of the first line between joiners (comma,
  `und`/`and`/`et`/`e`, `&`, `/`, `;`, `+`) are tried; equality only, never fuzzy. A user without both names matches
  only through an alias. 🛑 "Familie Muster" reaches a person ONLY as an alias — a household form is never inferred
  from the surname (two households can share it).
- **Owner.** One person per matching recipient: the FIRST is the owner, further matched people get an explicit
  grant (`origin='addressee'`, synced: a person no longer named loses it, a share-derived grant of the same person
  is never touched). No match (owner decision 2026-12-20): the owner who DELIVERED it keeps it if configured
  explicitly (`FOLDER_INGEST_TARGET_USER`, a credential's `owner`, a mailbox's `owner` — `load_ingest_inboxes`);
  the provisional owner of an OWNERLESS credential/mailbox hands it to the admin account = the lowest-id active
  person (never a device account) whose role holds `admin`. Every admin reaches it either way (branch 6). "Who
  delivered it" is `documents.ingest_owner_id`, written by both bridges while the rule is on (a PDF-split child
  inherits its parent's; FK SET NULL): a document that stops matching its addressee returns to that configured
  deliverer, otherwise to the admin account. A row from before that column (NULL) reads its current holder.
- **Ambiguous → the same fallback owner + review.** ONE recipient reaching two people — one line naming two
  (`recipient_names_several`), or a name/alias two people share (`alias_claimed_by_several`) — makes the whole
  document ambiguous: the configured owner keeps it (ownerless credential: the admin account) and ONE row in
  `document_addressee_reviews` (ids + reason code +
  candidate ids, no name) asks an admin on `/brain/review` (`AddresseeReviewSection`, `GET/POST
  /api/addressee-reviews`, admin-only: a non-admin lists nothing and resolving answers 404; flag off = 404) to pick
  the person. Resolving stores the decision on the row FIRST, then re-homes through `apply_addressee_rule` — the
  same path as at ingest — and a re-run follows the stored decision instead of calling it ambiguous again. A
  resolution ALWAYS re-derives (`rederive_document`), also when nothing moves (decision = current owner,
  `target_duplicate`, `concurrent_change`): the KG deferred the document while the review was pending.
- **Admins, always.** Every document the rule handles gets `atom_permission_grants (d.atom_id, 'admin')` (branch 6).
  🛑 **Design choice: evaluated at QUERY time, not synced.** A synced per-admin grant would need every path that
  changes who is an admin (role change of a user, permissions of a role, deactivation, deletion, new users, an
  imported role) to write grants in the same transaction — one forgotten path and a former admin keeps reading, or a
  new one sees nothing. The query-time branch has no such path: `circle_sql` joins the asker's CURRENT role. It costs
  one indexed EXISTS (PK probe on `atom_permission_grants`, PK `users`/`roles`) in the document, chunk and fact
  filters only — never in KG/memory/notes. Facts ride on their document's atom like grants and shares.
- **Move.** Through `AtomService.rehome_document(..., reset_fact_overrides=False)` into the new owner's KB of the
  same name (`get_or_create_owned_kb`; the filters read `kb.owner_id`, one inbox per person), tier unchanged. Like
  `RAGService.move_documents`, the move drops the share-derived grants (`atom_explicit_grants.origin IS NULL`, they
  belonged to the KB it leaves) and keeps the co-addressee ones.
  Per-fact overrides stay sticky: they describe the fact (a public issuer), not the provisional owner's circles —
  unlike a manual move (#1460), which resets them. The addressee already holding the same file (`file_hash`, KB
  unique) → the document stays put (`target_duplicate`), the addressee gets an `origin='addressee'` grant on THIS
  document too, and `documents.addressee_hold = 'target_duplicate'` keeps every later run from retrying the move.
  The dry run detects it read-only and lists the document ids; the hook logs id + reason.
- **Derived data follows the owner — by deriving it under the right owner, never by re-owning rows.** With the
  rule on, the chain order is Schicht A → addressee → KG → contact points (`document_ingest_hooks`; the
  contact-point seam moves out of the Schicht-A hook into its own hook, because it needs the KG's issuer entity).
  So on a fresh ingest the KG hook reads the owner the rule decided (#1752) and the contact points are stored under
  it; nothing is ever derived under the provisional owner. While a review is pending the KG hook DEFERS the
  document. A move outside the chain (review resolution, backfill) calls `rederive_document`: the KG extraction
  over the stored chunks under the current owner, then the document-scoped contact-point sync over the stored text,
  which replaces the rows a previous owner's run stored for THIS document (`document_id` is exclusive provenance).
  🛑 **Rows the KG already derived into a previous owner's graph stay there** — the smaller correct option. Neither
  kind has provenance that is exclusive to one document: an entity collects mentions from every source without
  recording them, and `save_relation` folds an identical triple from ANY later source into the first row (its
  `source_session_id` names only the first). Re-owning or retiring them would move or drop facts other sources
  also stated, and re-owning a relation whose endpoints stay in the old graph would create a cross-owner edge.
  The previous owner is the provisional admin account, which holds the role grant on the document anyway, so no
  reach is widened. It only affects documents derived before the rule moved them (the backfill, a resolved review
  after a reindex).
- **Idempotent, and a hand move wins.** `documents.addressee_owner_id` records the owner the rule gave. A re-run
  computes the same and writes nothing new; if the effective owner differs from it, somebody moved the document by
  hand — the owner stays, only the grants are kept in line. 🛑 A document the rule never placed
  (`addressee_owner_id` NULL — every pre-#1850 document) moves ONLY while it still sits in an ingest inbox
  (`IngestInboxes.holds`: no KB, or a KB named like an ingest inbox — `FOLDER_INGEST_KB_NAME` (always `Eingang` by
  default), a credential's `kb_name`, a mailbox's `kb` (default `Eingang`) — that is ownerless (the pre-#1850 inbox
  of an ownerless credential, e.g. the household scanner's) or belongs to a configured owner or the admin
  account). An ownerless KB with any other name is NOT an inbox. Anything else was moved by hand
  before the rule existed: `kept_manual`, untouched (no move, no grant, no review), counted separately by the dry
  run.
- **A re-delivery after the move** (`ingest_document(dedupe_across_inboxes=True)`, both bridges with the rule on):
  the `(file_hash, kb)` check no longer sees the moved document, so a CREATE first looks for a completed
  auto-ingested document with the same `file_hash` in ANY KB (`auto_ingested_duplicate`) and answers DUPLICATE with
  its id — no new row, no Paperless re-stamp — 🛑 but ONLY when the DELIVERING owner already reaches that document:
  they delivered these bytes before (`documents.ingest_owner_id`, inherited by PDF-split children — no oracle, and
  no permanent `target_duplicate` copy left with an explicit owner), they hold it, they hold an
  `origin='addressee'` grant on it, or they are the admin account (an ownerless
  credential's provisional owner) and it carries the admin permission grant. Anyone else's copy (the same letter
  mailed to two people, a copy hand-sorted into another person's KB) leaves the delivery a CREATE: no withheld
  delivery, and no answer that tells a deliverer whether a file exists where they cannot see it. Auth off (one trust
  domain): any auto-ingested copy is the duplicate, plain hash match. Flag off: the per-inbox dedup, unchanged.
- **Mailed documents are marked at creation:** `documents.source = 'email_ingest'` (`EMAIL_INGEST_SOURCE`), so
  `AUTO_INGEST_SQL` finds them before the ledger row (written after the enqueue) exists. Older mailed documents
  are still found through `email_ingest_log`. 🛑 This marker is written with the rule OFF too (the flag-off path is
  equivalent, not byte-identical): every reader was checked — `AUTO_INGEST_SQL` already counted those documents
  through the ledger, the Simba review flow and the processed-file rename compare `source` to `folder_ingest`
  only. Email PDF-split children inherit `email_ingest` (a child takes its parent's source).
- **A credential / mailbox WITHOUT an owner, auth on** (`ingest_common.resolve_ingest_owner`). Rule ON: the
  admin account is the PROVISIONAL owner (whom the rule gives an unmatched document of an ownerless credential), and the bridge writes
  the admin permission grant at creation (`ingest_document(grant_admins=True)`) so the provisional window is never
  one account alone; no admin account → `failed`/`no_owner`. Rule OFF: `failed`/`no_owner` (`NoOwnerError`, a
  subclass of #1832's `UnknownOwnerError`) — the security fix: no silent admin fallback (`AtomOwnerResolverMixin`)
  without the rule that grants every admin and re-homes. An explicit owner always wins. Auth off: unchanged.
  🛑 Household AND xidra set `INGEST_ADDRESSEE_OWNERSHIP_ENABLED=true` in their ConfigMaps — otherwise every push of a credential without an owner is refused `no_owner` (the household scanner's credential has none).
- **PDF-split children** get the admin grant at creation like their parent
  (`split_children_get_admin_grant`: the parent carries it, or the rule is on and the parent is auto-ingested).
- **Existing documents:** `bin/backfill_document_addressee_ownership.py --dry-run` (counts only: documents per
  target user id, no-match, ambiguous, skipped, the ids of the `target_duplicate` documents) → owner approval →
  `--commit` (opens the reviews, re-derives every moved document — one LLM run each, pace with `--limit`). No
  `--revert`: the provisional owner is not recorded.

### Listing documents is a read through the document filter

`GET /api/knowledge/documents` has three branches under auth: with `q` the search gate of `search_documents`; with a
`knowledge_base_id` the KB owner or a KB share lists the whole KB (`knowledge._lists_whole_kb`; never the public
flag, never a caller without a KB rung), otherwise a `kb.own` holder gets the KB's documents through the document filter (no 403 since #1469); with
neither (the recency list) the same document filter as the search gate, `document_search.visible_document_ids`, as an
IN-subquery before `LIMIT`/`OFFSET` so pages stay full. `kb.all` and auth-off list everything. Until 2026-11-02 the
recency list had no filter, so any `kb.own` holder listed every user's document rows. `RAGService.list_documents`
takes `asker_id` + `enforce_circles` without defaults. Proof: `tests/backend/test_document_list_circles_pg.py`.
`GET /api/knowledge/stats` counts the same way: below `kb.all` (auth on) documents and chunks through `visible_document_ids`, KBs through the KB-list rule (`knowledge._readable_knowledge_bases`, as `GET /bases`); `kb.all` and auth-off count globally. Until 2026-11-02 every `kb.own` holder got the global counts. `RAGService.get_stats` takes `asker_id`, `enforce_circles`, `knowledge_base_ids` without defaults. Proof: `tests/backend/test_knowledge_stats_circles_pg.py`.
The per-KB `document_count` of `GET /bases` and `GET /bases/{id}` counts the same way (`RAGService._kb_document_count`; `list_knowledge_bases` and `count_kb_documents` take `asker_id` + `enforce_circles` without defaults): a public KB of another user no longer reveals how many tier-self documents its owner keeps there. Same proof file.
### One read rule for REST and retrieval (#1469)

A REST read of a document — `GET /documents/{id}`, `GET /documents/{id}/preview` (page 1 as a picture, `services/document_preview.py`;
flag `DOCUMENT_PREVIEW_ENABLED`, `no-store`), `GET /documents/batch`, `POST /documents/{id}/search`,
`GET /api/atoms/documents/{id}/facts`, `check_document_access(..., "read")` — is `services/document_access.py`:
the `circle_sql` document filter retrieval applies (`document_search.reachable_document_ids`), plus `kb.all` — and nothing at all for a caller without a KB rung above `kb.none` (`Gast`,
the `Kiosk` device role, any role without a KB rung; `holds_no_rung_above`, the gate `/search` and the list
apply). Without that gate a public-tier document, which the circle filter hands to every asker, opened to every
token. A KB filter (`?knowledge_base_id` on the list, `knowledge_base_id` on
`/search`) no longer 403s a caller without a KB share: the list falls to the document filter, `/search` to the
chunk filter of `rag.search(user_id=…)`. Before, a household-tier document that search returned to a household
member answered 403 on all of these. The circles give the document, not its place in Paperless: `paperless_url`
(it names the Paperless id) is served only with `mcp.paperless.read` (`services/paperless_visibility.py`, the same
rule as the chat sources). Write, reindex, tier, move and delete stay KB-level permissions on top
(`check_kb_access`, the owner's `can_delete` switch). `GET /bases/{id}` and the KB list stay KB-level: a
household member who reaches documents of a KB by tier does not see the KB itself. Proof:
`tests/backend/test_document_read_rule_pg.py`, `tests/backend/test_document_atom_reach_parity_pg.py`.

🛑 **`kb.is_public` opens no document** (owner decision 2026-11-06, #1469). `circle_sql` knows no public-KB branch
(`is_public` only seeds `default_circle_tier` at creation, `pc20260420_circles_v1`), and REST no longer has one
either: detail, batch, search-in-document, facts and the KB-filtered list give a `kb.shared` holder exactly the
documents retrieval returns him. The KB-filtered list shows a whole KB only to its owner or a KB share
(`knowledge._lists_whole_kb`). The flag still makes the KB ITSELF visible to `kb.shared` holders (the KB list,
`GET /bases/{id}`); to publish its documents, give them the public tier. Proof:
`tests/backend/test_document_read_rule_pg.py::TestPermissionsOnTop`.

Attaching is a write on the conversation: `POST /api/chat/upload` applies the chat's own message-write rule to its
`session_id` (`chat_upload._may_write_session` → `ConversationService.reaches`, exactly as `save_message` with
`enforce_ownership`). An existing conversation must be in reach, so a member may attach to a shared room thread they
may post in. A session with no row yet is allowed: the browser mints the id and attaches before its first message
creates the conversation. The turn's own read follows the same boundary: the client names upload ids in the WS frame (`attachment_ids`, sequential), and under auth `_fetch_document_context` reads only uploads whose `session_id` is the turn's boundary-checked session, so a foreign id never reaches the prompt. Proof: `tests/backend/test_chat_upload_session_gate.py`. In a SHARED thread both the member
who attached and the conversation owner may file/forward the attachment; another member may not
(`tests/backend/test_chat_upload_uploader.py`).

Open owner decision: a write-sharee filing into a shared KB gets a document whose atom owner is the KB OWNER, and
KB shares are per-document grants that are not extended to new documents, so the uploader's own retrieval returns it
only where the KB owner's circle reaches the uploader at the KB's default tier. Passing the uploader as `owner_user_id_override` would keep their ownership, but the KB's
`default_circle_tier` would then be read against the uploader's circles instead of the KB owner's.

---

## Atoms — der polymorphe Identitätsträger

Jede „Informationseinheit" die einen Circle tragen soll, bekommt einen Eintrag in der `atoms`-Tabelle. Ein Atom ist:

```
atom_id           — UUID, primary key
atom_type         — "kb_document" | "kg_node" | "kg_edge" | "conversation_memory"
                    | "document_fact" | "procedural_skill" | "note" | "conversation" | "meeting"
source_table      — Name der Quell-Tabelle ("documents", "kg_entities", ...)
source_id         — ID in der Quell-Tabelle (Text, da heterogen)
owner_user_id     — der Eigentümer
policy            — JSON: {"tier": 2, ...}
```

Die Quell-Tabellen tragen **denormalisiert** eine `circle_tier`- und `atom_id`-Spalte — nicht als Wahrheitsquelle, sondern als Performance-Abkürzung: das Retrieval kann in einem einzigen `JOIN` filtern, ohne jedes Mal über `atoms.policy` aufzulösen.

**Folge für die Kontoverwaltung**: `atoms.owner_user_id` ist NOT NULL und nicht aufschiebbar — einer von **36** Fremdschlüsseln, die ohne `ON DELETE` auf `users.id` zeigen. Ein Konto, das noch Daten hält, lässt sich deshalb nicht löschen; `DELETE /api/users/{id}` antwortet mit 409 und nennt die blockierende Tabelle. Das ist Absicht: die Atome eines Mitglieds sind Wissen auf Haushalts-Stufe, das andere weiter lesen. Der unterstützte Weg ist **Deaktivieren**.

**Invariante**: Schreibzugriffe auf source_tables gehen **ausschließlich** über `AtomService.upsert_atom`. Direkter `INSERT` in `document_chunks`/`kg_entities`/etc. ist durch Code-Review + einen CI-Lint verboten. Das garantiert, dass `atoms` und die denormalisierten Spalten nicht auseinanderlaufen.

### Tier-Cascade

Wenn der Eigentümer eine Tier-Änderung an einem Atom vornimmt (`PATCH /api/atoms/{id}`), kaskadiert die Änderung auf alle incidenten Relationen (bei `kg_entity`-Atoms) und aktualisiert die denormalisierten `circle_tier`-Spalten in einem Transaktions-Schritt. Konsistenz zwischen `atoms.policy` und Quell-Tabelle ist ein ACID-Commit.

**Eine Kante ist nie offener als ihr Quelldokument (#1625).** Die Stufe einer KG-Relation ist `LEAST(subject, object, tier_cap)`; `kg_relations.tier_cap` hält die Stufe des privatesten Dokuments, das die Kante behauptet hat, oder 0 für eine Kante, die ein Chat-Zug angelegt hat (#1688); NULL = weder noch (z. B. eine Notiz-Verknüpfung oder eine Kante von vor #1688). Vorher galt nur `MIN(subject, object)`: Existierten beide Entitäten schon auf einer offeneren Stufe, wurde „wer mit wem“ aus einem privaten Dokument offener als das Dokument. Die Regel steht an EINER Stelle (`services/kg_edge_tier.py`); jede Neuberechnung (Entitäts-Stufe, Verschmelzung, Dokument-Stufe) geht dort durch, ein Quelltext-Wächter verbietet das alte `LEAST` ohne Deckel. Der Deckel sinkt nur: Eine erneut behauptete Kante aus einem privateren Dokument senkt Deckel und Stufe; ein offeneres hebt nichts. Wird ein Dokument privater gestellt, folgen die Kanten, deren erfasste Quelle es ist (`source_session_id = 'doc:N'`); wird es offener gestellt, bleibt der Deckel. Weil die Extraktion Minuten dauert, gleicht der Ingest-Hook am Ende noch einmal mit der DANN geltenden Dokumentstufe ab. Eine direkte Stufenänderung am Kanten-Atom (`PATCH /api/atoms/{id}/tier`) darf eine Kante senken, aber nicht über Endpunkte und Deckel heben; die Atom-Policy hält fest, was gilt. Grenze: erfasst ist nur die ERSTE Quelle einer Kante. Ein Chat-Upload hat kein Dokument und deckelt auf Stufe 0, ebenso ein Dokument, das beim Ingest nicht (mehr) existiert. **Eine Kante aus einem Chat-Zug gehört dem Sprecher (#1688).** Wie die Erinnerungen desselben Zugs bekommt eine Kante, die der Zug ANLEGT, den Deckel 0 — vorher wurde ein Satz im eigenen Chat über zwei Haushalts-Entitäten zu einer Haushalts-Kante. Wiederholt ein Zug eine schon vorhandene Kante, bleiben Stufe und Deckel, wie sie sind: Die Extraktion liest auch die Antwort des Modells, und die wiederholt ständig Bekanntes; ein Senken bei jeder Wiederholung leerte den gemeinsamen Graphen, und offengelegt wird dabei nichts, die Kante ist auf ihrer Stufe ja schon sichtbar. Teilen geht bewusst über eine Einzelfreigabe am Kanten-Atom (`atom_explicit_grants`); eine Stufenänderung wird wie bei Dokument-Kanten auf den Deckel geklemmt. Verschmilzt eine Entität so, dass eine Chat-Kante mit einer gleichen geteilten Kante zusammenfällt, erbt die überlebende den niedrigsten Deckel — zu streng statt zu offen, gewollt. Kanten von vor #1688 bleiben ungedeckelt. Die Entität selbst wird nicht gedeckelt: Eine bekannte Organisation wird nicht privat, weil ein privates Dokument sie nennt — das Private steckt in der Kante. **Dafür nimmt sie aus einer privateren Quelle auch keinen Inhalt an (#1747).** Trifft eine Extraktion auf eine schon vorhandene Entität, ergänzte `resolve_entity` bisher eine fehlende Beschreibung und weitere Typen, ohne die Stufe der Quelle mit der Stufe der Entität zu vergleichen; so konnte Text aus einem privaten Dokument an einer weiter geteilten Entität stehen. Jetzt gilt: Ist die Entität weiter lesbar als die Quelle (`circle_tier` der Entität > Stufe der Quelle), bleiben Beschreibung und Typen unverändert; nur Erwähnungszähler und `last_seen_at` laufen weiter. Die Stufe der Quelle ist beim Dokument dessen Stufe (derselbe Wert wie `tier_cap`), bei einem Chat-Zug 0, bei der Erinnerungs-Brücke die Stufe der Erinnerung, bei einer Notiz die der Notiz; ohne Angabe 0. Bei gleicher Stufe oder einer privateren Entität ändert sich nichts. Dasselbe gilt beim Anlegen: Entsteht die Entität auf einer weiteren Stufe als die Quelle, wird sie ohne Beschreibung und ohne weitere Typen angelegt, ihr Embedding nur aus dem Namen gebildet. Grenzen: Eine auf der Stufe der Quelle angelegte Entität (Standard 0) trägt ihre Beschreibung und nimmt sie mit, wenn der Eigentümer sie später öffnet; Einzelfreigaben am Atom der Entität betrachtet der Vergleich nicht (siehe unten); und anders als bei den Kanten gibt es keinen Abgleich am Ende des Ingests — wird ein Dokument während der Extraktion privater gestellt, bleibt eine vorher übernommene Beschreibung stehen. Bestand von vor #1747 wird nicht bereinigt. **Die verworfene Angabe wird zum Vorschlag (#1753, `KG_DESCRIPTION_PROPOSALS_ENABLED`, Vorgabe aus).** Statt sie fallen zu lassen, bewahrt `resolve_entity` Beschreibung und Typen als Vorschlag auf, den nur der Eigentümer der Quelle sieht und auf `/brain/review` freigibt (auf Wunsch bearbeitet) oder ablehnt. Der Vorschlag ist kein Atom — keine Stufe, kein Embedding —, nimmt also an Zugriffsfilter, Retrieval, Graph-Expansion und Föderation nicht teil; vor der Freigabe sieht niemand sonst den Text, danach jeder, der die Entität sieht. Er hängt per Fremdschlüssel an seiner Unterhaltung oder seinem Dokument und verschwindet mit ihnen; ohne solche Quellzeile entsteht keiner. Nie wird ein Vorschlag von selbst angewandt, auch wenn die Stufen später passen. Auch die Verweigerung nach #1752 erzeugt einen Vorschlag, aber nur für eine eigentümerlose Entität — für die Entität eines anderen Nutzers nie. Entwurf: [`design/kg-description-proposals.md`](design/kg-description-proposals.md). **Der Graph eines Dokuments gehört dem Eigentümer des Dokuments (#1752).** Stufen sind nur innerhalb der Kreise EINES Eigentümers vergleichbar. Der Ingest-Hook lief bisher unter dem Konto, das den Ingest ausgelöst hat — beim Neuindizieren eines fremden Dokuments durch einen Admin oder beim Hochladen in eine geteilte Wissensbasis entstanden Entitäten und Kanten also unter dem auslösenden Konto, und dessen vorhandene Entitäten wurden aus dem fremden Dokument ergänzt. Jetzt liest der Hook bei eingeschalteter Anmeldung den Eigentümer selbst und extrahiert unter dessen Konto: den Eigentümer der Wissensbasis, und nur wo sie keinen nennt, den Eigentümer des Dokument-Atoms (dieselbe Reihenfolge wie der Eigentümer-Zweig des Zugriffsfilters). Das auslösende Konto ist nur Auslöser; sein Graph wird weder gelesen noch beschrieben. Zwei Folgen: Wer in die Wissensbasis eines anderen Mitglieds hochlädt, findet die Entitäten dieses Dokuments nicht mehr im eigenen Graphen — sie entstehen beim Eigentümer der Wissensbasis, auf Stufe 0 (privat); und solche Uploads zählen gegen dessen Entitäten-Obergrenze je Konto (`KG_MAX_ENTITIES_PER_USER`), nicht gegen die des Hochladenden. Der Eigentümer wird einmal zu Beginn gelesen: Wird das Dokument während der Extraktion verschoben, gilt für diesen Lauf noch der alte. Ein Dokument in einer Wissensbasis ohne Eigentümer gehört dem Eigentümer seines Atoms, und das ist seit der Anlage das Rückfall-Konto (erstes Konto). Ein Chat-Upload ohne Dokument gehört dem Hochladenden. Ohne ermittelbaren Eigentümer (Dokument ohne Atom in einer Wissensbasis ohne Eigentümer, Dokument nicht mehr vorhanden, Upload ohne Identität) wird nicht extrahiert und eine Warnung protokolliert. Bei ausgeschalteter Anmeldung bleibt alles wie bisher. `resolve_entity` prüft es zusätzlich selbst (`source_owner_id`): Eine Entität eines anderen Eigentümers oder ohne Eigentümer nimmt aus der Quelle weder Beschreibung noch Typen an, und eine unter einem anderen Konto angelegte Entität entsteht ohne sie. Grenzen: Einzelfreigaben am Atom einer Entität werden nicht geprüft — heute schreibt kein Code solche Freigaben (`atom_explicit_grants` wird nur von zwei Migrationen befüllt, für Dokument-Atome); wer einen Schreiber für Entitäts-Atome einführt, ergänzt die Prüfung in `resolve_entity`. Entitäten und Kanten, die vor #1752 unter dem auslösenden Konto entstanden sind, werden nicht umgehängt. Bestand: Kanten aus der Zeit vor der Haushalts-Umstellung (2026-09-23) bleiben nach D-2a ungedeckelt (`docs/design/household-auth-on-cutover.md` §4.1); die danach entstandenen deckelt die Migration `pc20261124_kg_edge_tier_cap`.

### Merge-Invariante (Structured Memory)

Werden zwei KG-Entitäten zusammengeführt (`merge_entities`, z. B. durch den Reconciler), gilt: **eine Verschmelzung darf die Sichtbarkeit nie erhöhen.** Der überlebende Knoten erhält `circle_tier = MIN(beide)`, und alle inzidenten Relationen rechnen auf `LEAST(subject, object, tier_cap)` neu (gleiche Kaskade wie oben); eine zur Dublette gewordene Kante gibt ihren niedrigsten Deckel an die überlebende weiter. Deshalb werden **nur same-tier** Paare automatisch gemergt; **Cross-Tier-Paare gehen in die Owner-Review** (`/brain/review`, `kg_merge_proposals`) statt still verschmolzen zu werden. Dieselbe Owner-Review gilt für Paare **verschiedener Art** (`cross_type`) — eine Faltung über die Typgrenze schreibt um, *was* die Entität ist, und eine Sammelaktion fasst solche Paare nie mit an. Der Loser bleibt als Tombstone (`is_active=False`, `canonical_id=<winner>`) für den Audit-Trail.

Die Review-Schlange wird **je Namens-Cluster** entschieden, nicht je Paar (`POST /api/knowledge-graph/merge-proposals/cluster`): gemessen am 2026-09-24 lagen 1 365 offene Paare über 952 Entitäten in 199 Clustern, weit überwiegend gleichnamige Personen ohne unterscheidende Beschreibung. Eine Sammelentscheidung fasst **ausschließlich gleichstufige** Paare an — ein Cross-Tier-Paar bleibt einzeln zu entscheiden und wird zurückgemeldet, nie mitgenommen. Damit bleibt die Regel „eine Verschmelzung erhöht die Sichtbarkeit nie" nicht nur gewahrt, sondern gegenstandslos: bei gleicher Stufe ist `MIN` diese Stufe. **Ein Paar, das zwei verschiedene Dinge sein könnte** — typfremd (`cross_type`), eine Schreibvariante eines Personennamens (`name_typo`) oder ein Namenspaar, das sich nur in einer Nummer unterscheidet (`name_identifier`, etwa zwei Release-Versionen, #1329) — verweigert dagegen die **ganze** Faltung, statt nur selbst auszusteigen: beide Beziehungen sind nicht transitiv, das Weglassen der Kante hält ihre Enden also nicht auseinander, und über ein drittes Element landeten sie doch im Überlebenden — ausgeführt und als „übersprungen" gemeldet. Der Eigentümer entscheidet dieses eine Paar zuerst auf seiner eigenen Karte, mit beiden Namen vor sich; danach faltet das Cluster. Jede Verweigerung kommt als **Code** zurück, nie als Satz (die Oberfläche übersetzt ihn), mit den beanstandeten Paaren und einer **ungekappten** Gesamtzahl.

---

## Datenmodell

| Tabelle | Zweck |
|---|---|
| `atoms` | polymorphe Registry, ein Eintrag pro Circle-tragende Information |
| `atom_explicit_grants` | Ausnahme-Grants: `(atom_id, granted_to_user_id, permission_level, origin)` — `origin` NULL = freigabe-abgeleitet, `'addressee'` = Mitadressat (#1850) |
| `atom_permission_grants` | Rollen-folgende Grants `(atom_id, permission)`: jeder aktive Nutzer, dessen aktuelle Rolle `permission` hält (#1850, Zweig 6) |
| `document_addressee_reviews` | Ein mehrdeutiger Adressat je Dokument (#1850): `reason`, `candidate_user_ids`, `status` pending/resolved, `resolved_user_id` — die Entscheidung, der jeder spätere Lauf folgt |
| `circles` | Pro-User Tier-Konfiguration (optionale Anpassung der 5 Standard-Stufen) |
| `circle_memberships` | Wer ist in welchem Tier-Ring welches Eigentümers |
| `kb_shares` | Knowledge-Base-Freigabe `(kb_id, user_id, permission_level, can_delete)` — `can_delete` ist der getrennte Löschschalter des Eigentümers (`pc20261102`, Standard false); eine Zeile je Freigabe, zur Abfragezeit ausgewertet (seit `pc20261101`; vorher nur Grants je damals vorhandenem Dokument; diese Alt-Grants öffnen ihr Dokument, geben aber keine KB-Stufe, #1446) |

**Kontaktpunkte (#1240)** tragen ein eigenes `circle_tier = LEAST(Entität, source_tier)` ohne eigenes Atom; Grants wirken an der Entität (`contact_points_circles_filter` mit `source_id = cp.entity_id`), aber nur auf Werte mit `source_tier >= Entitäts-Tier` (`grant_guard_expr` in `circles_filter_clause`), gelesen wird immer zusätzlich durch den Entitätsfilter. `source_tier` sinkt mit einem privater gestellten Quelldokument, steigt bei automatischen Quellen nie. Regel: `services/contact_point_tier.py`.

**Denormalisierte Spalten**: `documents.atom_id` + `documents.circle_tier` (Atom je Dokument; `document_chunks` tragen nur eine Kopie von `circle_tier`, kein `atom_id`), dasselbe Paar `atom_id` + `circle_tier` auf `kg_entities`, `kg_relations`, `conversation_memories`.

---

## Retrieval-Pfade

Jedes Subsystem, das Inhalte dem LLM präsentiert, wendet den Circle-Filter an:

| Modul | Eingang | Filterstelle |
|---|---|---|
| `services/rag_retrieval.py` | `rag.search(query, user_id=asker)` | SQL-WHERE über `circle_sql.document_chunks_circles_filter()` |
| `services/kg_retrieval.py` | KG-Entity-Lookup aus Agent-Prompt | `kg_entities_circles_filter()` / `kg_relations_circles_filter()` |
| `services/memory_retrieval.py` | `ConversationMemoryService.retrieve(user_id=asker)` | `conversation_memories_circles_filter()` |
| `services/polymorphic_atom_store.py` | `/api/atoms` Cross-Source-Suche | Reciprocal Rank Fusion über alle vier Atom-Typen mit Filter pro Source |

**Verhaltensänderung vor/nach Circles**: `ConversationMemoryService.retrieve()` respektiert nun Circle-Reichweite — Tier-2-Haushaltsmitglieder sehen die Memories der anderen auf Tier 2. Vorher war der Filter strikt `user_id == asker_id`. Aufrufer **müssen** `user_id=asker_id` übergeben; `None` reduziert im auth-enabled Modus auf `public` (Tier 4) allein.

**Der Circle-Filter regelt Lesen, nicht Schreiben.** Die Memory-Extraktion ändert bestehende Zeilen anhand einer `target_id` aus der LLM-Antwort; die Kandidatenmenge stammt aus demselben (für `user_id=None` degradierten) Retrieval, und `services/memory_ops.validate_against_candidates` prüft nur die Mitgliedschaft in dieser Menge, nie das Eigentum. Der Schreibpfad hat deshalb ein eigenes Eigentums-Gate: identifizierter Turn → `user_id == asker_id` in der WHERE-Bedingung (`_apply_update_v2` / `_apply_delete_v2`) bzw. Re-Check `_extraction_target_owned` (v1-Widerspruchspfad); Turn ohne Identität bei aktivierter Auth → verweigert (`_identity_scoped_write_denied`), und `_find_similar_memories` / `_find_duplicate` liefern nichts. `AUTH_ENABLED=false` bleibt unverändert (eine Vertrauensdomäne). Test: `tests/backend/test_memory_ownership_guard.py`.

---

## Cache & Policy Resolution

`services/circle_resolver.py` hält einen `PolicyEvaluator` mit In-Memory-Cache der Circle-Memberships pro Eigentümer. Der Cache wird bei Membership-Änderungen (`POST /api/circles/me/members`) invalidiert. Resolver-Aufrufe außerhalb der SQL-Filter-Pfade (z.B. einzelner `can_access_atom`-Check vor einer Schreiboperation) gehen durch diesen Cache.

🛑 **Dokumente und Fakten entscheidet `can_access_atom` NICHT selbst** (#1463). Bei aktiver Auth prüft der Resolver `kb_document`- und `document_fact`-Atome mit demselben `circle_sql`-Prädikat wie die Retrieval-Pfade (`documents_circles_filter` bzw. `document_facts_circles_filter`, eine Abfrage je Atom über `d.atom_id` / `df.atom_id`, ungecacht). Vorher las er das Atom: Eigentümer des Fakt-Atoms, Grants auf dem FAKT-Atom, KB-Freigabe nur für Dokumente — die SQL-Filter lesen dagegen den KB-Eigentümer (mit Atom-Eigentümer als Rückfall), Grants auf dem ELTERN-Dokument und die KB-Freigabe. Ein Empfänger einer geteilten KB fand einen Fakt per Suche und bekam bei `GET /api/atoms/{id}` 404. Folgen der einen Regel: ein Atom ohne Quellzeile ist unerreichbar; bei einem Dokument ohne KB greift die Mitgliedschaft nicht (sie hängt an `kb.owner_id`), in beiden Pfaden gleich. Die Policies dieser Atome tragen nur die `tier`-Dimension, die der SQL-Filter abdeckt. Auth aus: die bisherige Zweiglogik, unverändert. Gleichlauf-Test: `tests/backend/test_document_atom_reach_parity_pg.py`. Ersetzte Dokumente (`superseded_by_document_id`) blendet der Resolver bewusst NICHT aus: das ist ein Lebenszyklus-Filter der Faktenlisten (`DocumentFactRetrieval.is_visible`), keine Zugriffsregel. Die PATCH-Route `/api/atoms/{id}/tier` weist für diese Atomtypen jede Policy ausser `{'tier': 0..4}` mit 422 ab, damit die Aussage „nur `tier`“ eine Regel ist und kein Befund. Die Dokument-Ebene hat dafür einen eigenen Wrapper `documents_circles_filter` (Dokumentsuche, Titel-Nachschlagen in `knowledge_tool`, Resolver) statt dreier Handkopien.

---

## Services

| Service | Zuständigkeit |
|---|---|
| `services/atom_service.py` | `upsert_atom`, Tier-Cascade, Atom-Löschung |
| `services/circle_resolver.py` | `PolicyEvaluator` + Cache, Access-Checks außerhalb von SQL |
| `services/circle_sql.py` | `circles_filter_clause()` — die zentrale WHERE-Klausel-Factory, dazu je Tabelle ein Wrapper (`*_circles_filter`) |
| `services/polymorphic_atom_store.py` | Cross-Source-Retrieval mit RRF für `/api/atoms` |
| `services/kb_shares_service.py` | KB-Freigabe: `kb_shares`-Zeile schreiben/entziehen, KB-Rechtestufe NUR aus `kb_shares` (#1446), Backfill aus Alt-Grants mit Verdachtsprüfung + `--adopt` |

---

## HTTP-Routen

| Route | Zweck |
|---|---|
| `GET /api/atoms` | Unified Cross-Source-Search (`/brain` Frontend); `document_fact` ist eine fusionierte RRF-Quelle (Schicht-A-Fakten erscheinen mit grünem „Fakt"-Badge) |
| `GET /api/atoms/documents/{id}/facts` | Alle Schicht-A-Fakten eines Dokuments; 404/403 am Eltern-Dokument circle-gated |
| `GET /api/atoms/obligations` | Verpflichtungen (Rechnungen + Behörden-Fristen), nächste Frist zuerst; `due_before` + `limit` + `offset` (Offset-Paging für „Mehr laden"); jede Zeile trägt den per-Nutzer `confirmed`-Status |
| `GET /api/atoms/obligations/plugin` | Fristen, die ein Plugin beisteuert (#1748): nur die eigenen des Aufrufers, kein Circle-Filter, kein Bestätigen; `due_before`; `[]` ohne beisteuerndes Plugin |
| `POST/DELETE /api/atoms/obligations/{id}/confirm` | Frist als erledigt markieren / wieder öffnen (pro Nutzer, circle-gated 404); serverseitige Quittungs-Ledger statt localStorage |
| `GET /api/config/features` | Frontend-sichtbare Feature-Flags (Allowlist: `schicht_a_extraction_enabled`, `wissen_workspace_enabled`) — die eine bewusste Settings→Browser-Naht |
| `PATCH /api/atoms/{id}` | Tier ändern; cascade auf incidente Relationen |
| `GET /api/circles/me` | Eigene Circle-Konfiguration laden |
| `GET /api/circles/me/members` | Mitgliederlisten pro Tier |
| `POST /api/circles/me/members` | Mitglied in einem Tier hinzufügen/entfernen |
| `GET /api/circles/me/review` | Review-Queue (Atome, die der Eigentümer neu klassifizieren sollte) |
| `GET /api/knowledge-graph/circle-tiers` | Lokalisierte Leiter-Labels (de/en) |
| `PATCH /api/knowledge-graph/entities/{id}/circle-tier` | Tier pro KG-Entity; Cascade |

---

## Frontend-Seiten

| Route | Funktion |
|---|---|
| `/brain` | Cross-Source-Suche über eigene Wissensebene |
| `/brain/review` | Review-Queue: vom System vorgeschlagene Tier-Zuweisungen bestätigen |
| `/brain/fristen` | Verpflichtungs-Agenda: Fristen-Inbox nach Dringlichkeit gruppiert (Überfällig/Diese Woche/Später), `⚑ rechtlich` bei `legal_gate`, server-gestütztes Bestätigen (Quittungs-Ledger) mit Undo-Toast; gespeist vom Fristen-Notifier (`OBLIGATION_NOTIFIER_ENABLED`) |
| `/settings/circles` | Circle-Mitglieder pro Stufe verwalten |
| `/settings/circles/peers` | Federations-Peers (für externe Anfragen über die Circle-Grenze). Zeigt die eigenen Kopplungen; mit `FEDERATION_PEERS_VISIBLE_TO_ALL` alle aktiven der Instanz, je Zeile mit einrichtendem Konto und der für den Betrachter geltenden Reichweite. Die Zeitangabe ist die letzte ANFRAGE der Gegenseite, kein Verbindungsstatus; den zeigt mit `FEDERATION_REACHABILITY_ENABLED` eine eigene Zeile (erreichbar / nicht erreichbar / unbekannt, Grund, Zeitpunkt der Prüfung, „Jetzt prüfen“). Eine Kopplung heißt „Instanz · Person“, sobald die Gegenseite einen Instanznamen hat. |

Die Dokument-Karten unter `/knowledge` tragen eine inline **Fakten**-Panel (`FaktenPanel`, lazy-Fetch beim Aufklappen) und verlinken bidirektional mit der Agenda (`?doc={id}#fakten` ↔ `#frist-{id}`).

Shared Komponenten: `TierBadge` + `TierPicker` + `FactProvenance` (✓ deterministisch / ~ Modell-Vorschlag) + `ObligationRow` nutzen die `.tier-badge-{0..4}` / `.fact-group` / `.legal-flag`-Utilities aus `src/frontend/src/index.css` — farbliche Zuordnung *self* (warm) → *public* (kühl), siehe `DESIGN.md`.

**Vereinheitlichter Wissens-Workspace (`wissen_workspace_enabled`, standardmäßig aus).** Ist das Flag an, bündeln sich die obigen Korpus-Seiten plus `/knowledge`, `/memory`, `/knowledge-graph` zu einem `/wissen`-Workspace: persistente Lens-Leiste (Übersicht · Dokumente · Graph · Erinnerungen · Fristen · Prüfen, per-Lens über dieselbe Permission/Feature-Metadaten gated), eine persistente **lens-bezogene Omnisuche** (`?scope=lens|everything`) und ein **universeller Detail-Drawer** (Klick auf ein beliebiges Atom → typ-spezifischer Inhalt + Tier-Edit über zwei ID-Räume: Atom-UUID via `usePatchAtomTier`, `kg_node` via KG-Integer-ID `useUpdateKgEntityTier`). Die alten Routen leiten dann (mit erhaltenem `?search`/`#hash`) nach `/wissen/*` um; aus = unveränderte flache Navigation. Skills (`/brain/skills`) + Föderations-Verlauf (`/brain/audit`) bleiben eigenständig. Details: Abschnitt im Haupt-`CLAUDE.md`.

---

## Object-Level Authorization (Owner-Guard, #445)

Circle-Reach regelt *Lesen*. **Schreiben/Ändern eines Atoms ist strikt Owner-only** und wird an *einer* Stelle erzwungen: dem Shared-Helper `load_owned_atom(db, atom_id, user, *, for_update, not_found_detail)` in `api/routes/atoms.py`. Jede atom-mutierende Route (`PATCH /api/atoms/{id}/tier`, `DELETE /api/atoms/{id}`, Fakt-Tier-Reset) löst ihr Ziel darüber auf, statt den Owner-Check pro Route zu kopieren — so kann eine neue Schreib-Route den Check nicht vergessen. Der Helper liefert ein **uniformes 404** (nie 403) für „existiert nicht" *und* „gehört dir nicht" (Existenz-Oracle-Abwehr) und sperrt die Zeile per `SELECT … FOR UPDATE` von der Owner-Prüfung bis zum Schreiben (TOCTOU-Schutz). `upsert_atom`/`create_with_source` sind interne Schreib-Primitive ohne User-facing Route; ihr Owner stammt aus dem authentifizierten Ingest-Kontext.

## Anti-Patterns

- **Direkter INSERT in Source-Tabellen** — umgeht AtomService, produziert inkonsistente denormalisierte Spalten. Review blockiert.
- **Atom-Schreib-Route ohne `load_owned_atom`** — der Owner-Check gehört an den geteilten Chokepoint, nicht pro Route dupliziert (#445).
- **Retrieval mit `user_id=None` im auth-enabled Modus** — reduziert die Ergebnisse still auf Tier 4 alleine. Jede `rag.search()`-Call-Site muss den Asker übergeben.
- **Tier auf Source-Tabelle statt über AtomService ändern** — die `atoms.policy`-Quelle bleibt dann falsch.
- **Circles mit RPBAC verwechseln** — RPBAC (`docs/ACCESS_CONTROL.md`) ist eine Schicht darunter (*kann der Nutzer überhaupt mit Renfield sprechen?*); Circles ist darüber (*wessen Wissen bekommt er zu sehen?*).

---

## Siehe auch

- [SECOND_BRAIN.md](SECOND_BRAIN.md) — Überblick über die vier Wissenssysteme, die Circles als Filter verwenden
- [ACCESS_CONTROL.md](ACCESS_CONTROL.md) — RPBAC (Authentifizierung + Rollen, orthogonal zu Circles)
- `.claude/rules/circles.md` (+ `documents-facts.md`, `obligations.md`, `notes-wissen.md`) — Developer-zentrische Invarianten mit Code-Referenzen

---

## Background moved from CLAUDE.md (2026-09-20)

Developer-facing detail that used to live in the `CLAUDE.md` section "Circles v1 (access tiers)". The rules that
must not be broken when editing the code are in `.claude/rules/circles.md` (plus `documents-facts.md`,
`obligations.md`, `notes-wissen.md`); this section keeps the reference inventory those rules point to.

### Routes not listed in the table above

- `/api/circles/me/*` — the whole settings / members / review-queue family (the table lists the individual routes).
- `/api/atoms/obligations/export.ics` — circle-filtered iCalendar of dated obligations: one all-day VEVENT each,
  RFC-5545-escaped, browser-native download from the agenda. It also carries the caller's own plugin obligations
  (`UID:obligation:<source>:<key>@renfield`).
- `/api/atoms/obligations/calendar-pref` (GET/PUT) — per-user opt-in calendar for the obligation→calendar auto-push;
  clearing it tears down the user's synced events. Runbook: `docs/OBLIGATION_CALENDAR_SYNC.md`.
- `/api/atoms/obligations/{id}/confirm` is the server home for the former localStorage "Bestätigt" state.
- `/api/config/features` also carries the instance-dependent **`chat_starters`** (the empty-chat starter prompts).
  Empty → the frontend uses its household i18n defaults (weather / light / music), so ONE shared frontend image shows
  business-appropriate starters on a business instance and home ones on the household. Set via the `CHAT_STARTERS`
  env / ConfigMap JSON array. This endpoint stays the one intentional settings→browser seam.
- `/api/wissensbasis/{graph,focus,search}` — the native backend for the 3D Wissensgraph tab: corpus
  connected-component clusters / entity hop1+hop2 neighbourhood / name-substring search over `kg_entities` +
  `kg_relations`, all circle-filtered via `services/kg_graph_service.py`.
  - Hubs and focus entities carry `circle_tier`; clusters carry their real intra-cluster `hub_edges`.
  - The volumetric `GraphView.tsx` scene renders these as tier-token node colours + relation filaments
    (Fibonacci-sphere layout, camera fit, reduced-motion-gated auto-orbit). The pre-2026-07 scene collapsed to a flat
    XZ ring.
  - Reva's richer `/trace` + `/me/mix` stay 404 in standalone Renfield; that 404 is what `useWissensbasisAvailable`
    keys off to hide the Reva-only side panels.

### Services not listed in the table above

- `services/document_fact_retrieval.py` — Schicht A fact reads: keyword FTS + identifier-ILIKE + obligations,
  circle-filtered.
- `services/circle_sql.py` — the document owner-branch has an atom-owner fallback so null-KB / global-RAG docs reach
  their owner.

### Wissen workspace — code map

- Shell: `pages/wissen/WissenLayout.tsx`; persistent left lens-rail `components/wissen/LensRail.tsx`, gated per lens by
  the permission/feature metadata in `pages/wissen/lenses.ts`.
- Omnisearch: `WissenSearchBar` (`?scope=lens|everything`). On Documents/Graph the query drives that lens's own inline
  search, otherwise a cross-corpus RRF overlay.
- Drawer: `WissenDetailDrawer`, opened from any result, per-type content + the two-id-space tier edit.
- The shell persists across lens switches because `Layout.tsx` keys `/wissen/*` on a stable content key.
- To support per-entity Graph results + the drawer, `PolymorphicAtomStore` emits per-entity `kg_node` + per-relation
  `kg_edge` atoms (via `KGRetrieval.get_relevant_atoms`) instead of the old aggregated blob; the agent's string KG
  context (`get_relevant_context`) is unchanged.

### Behavioural change vs pre-circles (release-note item)

`ConversationMemoryService.retrieve()` now respects circle reach — tier-2 household peers see each other's
household-tier memories. Previously `user_id == asker_id` filtered strictly. Memory-retrieval callers pass
`user_id=asker_id`; every `rag.search()` call passes `user_id=asker_id` too.

Mit dem auth-on-Cutover (§8.1) gilt dasselbe für **Unterhaltungen und Meetings**: beide tragen jetzt
`circle_tier` + `atom_id` und werden über `circle_sql` gelesen statt über Eigentümer-Gleichheit. Ein
Raumverlauf am Satelliten gehört dem **Gerätekonto** auf Stufe 2, Browser-Chats bleiben auf Stufe 0.
Zwei Hälften, die man nicht verwechseln darf: **Lesen folgt der Reichweite, Zerstören nicht** —
`ConversationService.may_alter` (Eigentümer plus `chat.all`) und `_get_owned_meeting(..., for_write=True)`
bleiben eigentümergebunden. Die Nachrichtensuche und die Chat-Anhänge folgen der Reichweite des Verlaufs,
weil sie sonst einen Faden zeigten, dessen Inhalt niemand findet.

**Gesprächsvariablen (`conversations.context_vars`, #1447) folgen der Reichweite der UNTERHALTUNG, nicht der Stufe
des Quellobjekts.** Sie stammen aus Werkzeugergebnissen (Titel und Korrespondent eines Paperless-Dokuments, Betreff
und Absender einer Mail) und werden geschrieben (`save_turn_context_vars`) und gelesen (`load_context_vars`,
ebenso `load_summary`) nur, wenn die Unterhaltung in der Reichweite des Aufrufers liegt (`ConversationService.reaches`,
ohne Identität: nichts).

**Innerhalb der Reichweite bekommt jeder nur SEINE Werkzeugergebnisse (#1568).** Ein geteilter Verlauf
(Raumverlauf, Stufe 2; jede Unterhaltung über Stufe 0; die Übergabe in einen anderen Raum) wird vom nächsten
Mitglied fortgesetzt, das nicht gefragt hat. Den TEXT des Verlaufs teilen alle, die ihn erreichen; die beiden Träger
von Werkzeugergebnissen, die in den Prompt zurückkehren, nicht:

- `message_metadata.action_summary` (Paperless-Treffer, abgerufener Text): jede Antwort trägt
  `asker_user_id` — die serverseitige Identität des Zuges (Browser: der JWT-Nutzer der Verbindung, vor jeder
  Stimm-Anhebung; Satellit: die Person des erkannten Sprechers ab `VOICE_AUTH_MIN_CONFIDENCE` — derselben Schwelle
  wie die Stimm-Anhebung im Browser —, nie das Gerätekonto; ohne Sprecher oder darunter kein Schlüssel und keine
  eigenen Ergebnisse, die Berechtigungen des Zuges bleiben davon unberührt; REST: der Aufrufer; Scan-Fertigmeldung
  und Paperless-Ablagemeldung: die anfragende bzw. bestätigende Person). **Ein Gerätekonto ist auf KEINEM Weg der
  Fragende** — ein Raum-Tablet steht wie der Satellit für jede Person davor; vor dem Review zu #1578 galt das nur
  auf dem Satellitenpfad. Jeder `record_asker` bezieht den Fragenden aus `prompt_asker` bzw.
  `speaker_prompt_identity` (AST-Test). `ConversationService.load_context` spielt die Zusammenfassung unter auth nur ein, wenn der
  Fragende der Aufrufer ist, und entfernt sie sonst auch aus den mitgegebenen Metadaten. Der Schlüssel steht nicht
  in `CLIENT_METADATA_KEYS` und verlässt den Server nie.
- `conversations.context_vars`: unter auth je Schreiber ein Fach, `{"_per_writer": {"<user_id>": {…}}}` in
  derselben JSON-Spalte — keine Migration. Alle übrigen Schlüssel sind die Altschicht (vor #1568 oder unter
  auth-off geschrieben, das unverändert flach schreibt). Ein Zug mischt nur ins eigene Fach
  (`merge_writer_context_vars`): Werte, Löschmarken und die 16-Schlüssel-Grenze wirken nie auf ein fremdes Fach,
  auch nicht `_active_domain` (die Bereichsbindung des Routers ist damit je Person). Ein Werkzeug- oder
  Pluginschlüssel kann das Fach nicht erreichen (`_KEY_RE` verlangt einen Buchstaben vorn). Die Übergabe ersetzt
  die Altschicht wie bisher und übernimmt die Fächer je Schreiber, ohne fremde Fächer im Ziel anzurühren.
- **Altbestand ohne Fragenden/Schreiber erreicht unter auth KEINEN Prompt** — auch nicht den Eigentümer einer
  privaten Unterhaltung (Eigentümerentscheidung 2026-11-18): niemand kann sagen, wem er gehört. Er bleibt
  unverändert gespeichert; ein Schreibender bekommt ihn nicht in sein Fach verschoben, seine Löschmarken wirken
  nur im eigenen Fach. Unter auth-off ist die flache Schicht weiter der Speicher.
- **Eine offene Ablagebestätigung gehört dem, der sie vorbereitet hat.** Paperless
  (`chat_handler._pending_paperless_confirm`, `paperless_commit_upload`) und Simba (`simba_commit_upload`)
  verlangen unter auth zusätzlich `user_id` = Aufrufer; ohne Identität nichts. Das „ja" eines anderen Mitglieds im
  selben Verlauf legt nichts ab und sieht das `confirm_token` nicht im Prompt; ein fremdes Token wird wie ein
  unbekanntes beantwortet.
- Ohne Identität unter auth: nichts, auch kein Altbestand. Unter auth wird ohne Schreiber nichts mehr geschrieben.
- Der Satellit hält EINE Liste je Raum im Speicher; wechselt unter auth der Sprecher, wird sie für den neuen
  geleert und neu geladen (`refresh_room_history`), damit nichts vom Vorgänger übrig bleibt.
- Die Zusammenfassung (`summary`) entsteht nur aus sichtbarem Text und folgt weiter der Reichweite.

Jeder Lade- und Schreibaufruf übergibt den Aufrufer als `user_id=` — ein AST-Test über `src/backend` hält das fest.
