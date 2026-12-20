---
paths:
  - "k8s/**"
  - "bin/deploy-production.sh"
  - "bin/update-compose-instance.sh"
  - "bin/k8s-drift-check.sh"
  - "src/backend/Dockerfile"
  - "src/backend/constraints.lock.txt"
  - "bin/test-in-image.sh"
  - "bin/refresh-backend-lock.sh"
  - "bin/lib/run-suite-in-image.sh"
  - "src/frontend/nginx.conf"
---
# Deploy & manifests

Loaded only when a manifest or the deploy script is read. The runbook is the `deploy-production` skill
(`.claude/skills/deploy-production/SKILL.md`) — user-invoked; canonical cluster reference `docs/KUBERNETES_DEPLOYMENT.md`.

## Reality
- **GitHub CI does not run for this project** (`ci.yml`, `pr-check.yml`, `release.yml` are kept for the audit trail only;
  a tag builds nothing). Backend tests run on the build box `192.168.1.159` in the `renfield-backend` container; images
  are built there and pushed to the registry; production is the private k8s cluster (context `renfield-private`).
- The registry hostname is NOT committed: manifests carry the placeholder `your-registry.example/renfield/…`, scripts
  need `RENFIELD_REGISTRY`.
- Two instances, both auth-on: household (`renfield`, since 2026-09-23; HttpOnly cookie since 2026-11-27) and xidra (`renfield-xidra`). xidra's manifests and config
  live in the private `x-ren` repo — never apply household files there.

## Never
- Never `kubectl apply -f` a placeholder manifest raw (`ImagePullBackOff`, and a `:latest` apply moves a pinned deploy):
  render first with `bin/k8s-drift-check.sh --render <file> | kubectl -n <ns> apply -f -`. Run the drift check before
  ANY apply; it cannot see fields that exist only live.
- Never put a `namespace:` field into `k8s/alembic-upgrade-job.yaml` — it overrides `-n` and would silently migrate the
  wrong instance. Apply the Job BEFORE the rolling restart.
- Never rebuild the `renfield-mcp-config` ConfigMap from files: the live `mail_accounts.yaml` is not the committed
  default. Swap ONLY the changed key. (`kg_scopes.yaml` is no longer mounted, #1733; a live ConfigMap may still carry
  the key.) `mcp_servers.yaml`, `agent_roles.yaml`, `mail_accounts.yaml` are ConfigMap-served and must NEVER appear in the backend image.
- Never `kubectl patch` the live `renfield-env` ConfigMap as the source of truth: edit `k8s/configmap.yaml`, commit,
  apply, then restart backend + workers. A live change that is not in git is a bug. The ONE exception is the GPU
  fallback `bin/gpu-failover.sh` (marks the ConfigMap `renfield.io/gpu-failover`, `to-prod` restores git) — check
  `bin/gpu-failover.sh status` before a deploy: an apply during a fallback silently switches back to the dead card.
- `wait-for-deps` init containers wait on the endpoints FROM THE CONFIGMAP (`LLM_OPENAI_BASE_URL`, `OLLAMA_EMBED_URL`,
  `VOICE_SERVER_URL`), never a fixed name, and every wait on a GPU-tier service is time-bounded: with `Recreate` a hung
  Init means no pod at all. Voice failover is household-only (Host D `:8091` is anonymous = household client).
- A new `*_ENABLED` flag in `k8s/configmap.yaml` also reaches the Host D test box: classify it (`SAFE_ON` in
  `tests/backend/test_hostd_test_instance.py`, or off in `deploy/hostd/renfield-test/overrides.env`) — the test enforces it.
- Never touch satellites from a deploy (Pi Zero SD cards brick on a bad restart) — see `.claude/rules/satellites.md`.

## Ownership
Images are owned by `kubectl set image` (the deploy script); everything else in a workload is owned by the manifest.
`frontend` and `voice-server` run pinned tags, so `rollout restart` is a no-op for them. Every backend rebuild must
stage the private plugin packages named in `PLUGIN_MODULES` via `RENFIELD_BACKEND_EXTRA_PACKAGES`; the script refuses to
push an image that cannot import them. Roll all four backend-image deployments together (backend, document-worker,
meeting-worker, pdf-split-worker). A plugin that fails to load is skipped and the backend reports healthy without it;
`PLUGIN_REQUIRED=true` aborts the API startup instead — with `Recreate` that is an outage until the plugin is fixed or
the image rolled back. Workers never load startup plugins. Scope: `docs/ENVIRONMENT_VARIABLES.md`.

## Frontend propagation
The frontend is a PWA: `sw.js`, `registerSW.js`, `index.html`, `manifest.webmanifest` must be `no-cache`, hashed bundles
`immutable`. A location with its own `add_header` stops inheriting the security headers — re-declare them. A
header-only change needs a build bump (`__BUILD_STAMP__`) or existing clients keep the stale shell. Open tabs need a
reload after a frontend deploy.

## Probes
Backend readiness `/health/ready` (DB reachability), liveness `/health/live` (dependency-free — a DB-dependent liveness
would restart-storm every replica during a DB outage). A rollout against a dead DB waits at NotReady; that is intended.

## Ein Deploy ist keine Abhängigkeits-Aktualisierung
🛑 **Eine offene Untergrenze macht jeden Bau zur Wette.** Am 2026-10-04 führte `requirements.txt`
`sqlalchemy>=2.0.25` ohne den `[asyncio]`-Extra; `greenlet` war **nie** deklariert und kam nur transitiv mit.
Der Bau sprang von 2.0.54 auf **2.1.3**, wo greenlet nicht mehr implizit ist — Backend **und alle drei Worker**
starben beim Import (`CrashLoopBackOff`, Dienst unten bis zum Rollback auf das letzte gute Bild).
Behoben: `sqlalchemy[asyncio]>=2.0.25,<2.1`, dazu `tests/backend/test_async_stack_requirements.py` als Riegel.
🛑 **Der Prüfstand kann das NICHT finden** — er läuft im ALTEN Bild und hat die alten Pakete. Ein
Umgebungstest wäre genau dort grün, wo er nichts beweist; geprüft wird deshalb die **Deklaration**.
🛑 **Nach einem Bau, der Abhängigkeiten neu auflöst, die Versionen vergleichen** (`pip show` im alten gegen das
neue Bild). Ein grüner Testlauf beweist hier nichts.
🛑 **Der Testcontainer der Build-Box altert für sich** (2026-12-15, #1788): er trug FastAPI 0.136, die Produktion
0.165 — dort stehen eingebundene Router nicht mehr in `app.routes`, und eine Suche nach `route.path` meldete in
Produktion „nicht eingebunden", während die Suite grün blieb. Routen fragt man über `utils/route_table.py` ab,
nie über `app.routes` (auch das Test-Geschirr hängte so jeden Router bei jedem Aufruf neu ein).
Der Lauf, der zählt, ist **die Suite IM GEBAUTEN Bild**: `bin/test-in-image.sh --image <bild> [--workers 4]`
(Wegwerf-Container je Lauf, Netz + Compose-Umgebung des Dev-Containers, dessen `/run/secrets/*` und
Modell-Caches read-only, eigene Testdatenbank; NIE
`--volumes-from` — das legte den Box-Checkout über `/app`). `bin/run-backend-tests.sh` warnt laut, wenn der
Container nicht den gesperrten Satz fährt.

## Lockdatei `src/backend/constraints.lock.txt` (#1788)
- Zweites `--constraint` der Dockerfile-Schichten 1-4: jeder Bau reproduziert den getesteten Satz. Erzeugt NUR
  von `bin/refresh-backend-lock.sh` (`--keep` nach neuer Anforderung, `--upgrade` alles neu, `--from-image`
  übernimmt ein Bild) — nie von Hand. Die Auffrischung schreibt erst nach grüner Suite IM Bild und pip-audit.
- 🛑 **Lock-Parität vor dem Push, fail-closed** (Schritt 2a, immer, ~2 s): Bild gegen sein eigenes
  `/app/constraints.lock.txt`. `MOVED`/`UNLOCKED` → nicht gepusht; keine Schlusszeile → nicht gepusht. Kein
  Umgehungsschalter: jede Ursache behebt ein Commit. Die volle Suite im Bild ist opt-in (`--test-in-image`,
  ~8 min), weil sich der Satz nur bei einer Auffrischung ändert — dort läuft sie immer.
- Der Dev-Container der Box ist NICHT die Referenz (Neubau: Betreiberschritt). Eine Lock-Änderung baut alle
  Schichten neu (~5-20 min). Hintergrund + Messwerte: `docs/design/backend-dependency-lock.md`.

## Das Vorflug-Tor: Alembic-Kopf im BILD gegen die laufende Datenbank
🛑 `--migrate` ist ein Schalter, den der Bediener setzen muss — also prüft `bin/deploy-production.sh` ihn nicht
mehr auf Vertrauen. Nach dem Push und **vor dem ersten `set image`** stellt es den Kopf im gebauten Bild
(`docker run --rm <bild> alembic heads` auf der Baubox, dort liegt es lokal) gegen `alembic current` im noch
laufenden alten Pod. Bild **vor** der DB und `--migrate` nicht gesetzt → **Abbruch** mit beiden Revisionen im
Klartext. Mehrere Köpfe im Bild → Abbruch (gegabelte Kette, jetzt auch auf der Rollout-Seite). DB **weiter** als
das Bild (Rückfall) → erlaubt, aber als WARNUNG protokolliert.
🛑 **Das Tor migriert NICHT von selbst.** Eine Migration ist eine Entscheidung; ein stiller Rollout darüber
hinweg ist keine.
🛑 **Bei Unklarheit wird NICHT ausgerollt.** Schlägt eine der beiden Abfragen fehl (Bild nicht auf der Baubox,
kein laufender Pod), bricht das Tor ab. Übergehen geht nur über das ausdrücklich getippte
`--skip-migration-gate`. Im `--dry-run` führt es die (lesenden) Abfragen trotzdem aus und zeigt sein Urteil —
ein Probelauf, der das Tor nicht ausführt, probt es auch nicht.
🛑 **Die naheliegenden Prüfungen sind die falschen** und haben am 2026-10-11 beide beruhigt, während ~35 min
Produktion lag: ob der *PR* Migrationen enthält (das Bild wird aus `main` gebaut, nicht aus dem PR), und ein
`ls … | grep <revision>` über `alembic/versions/` (**Dateinamen tragen die Revision nicht** —
`pc20260929_kg_relation_validity.py` hält `pc20260929_kg_validity`). `/health/ready` meldete die ganze Zeit
`healthy`; gefunden hat es allein der Browser-E2E. Regressionstest: `tests/backend/test_deploy_migration_gate.py`.
🛑 **Eine Compose-Instanz erreicht dieses Skript nicht** — sie läuft über `bin/update-compose-instance.sh`
mit demselben Tor (`tests/backend/test_update_compose_instance.py`). `alembic current` druckt eine Datenbank HINTER
dem Kopf ohne „(head)"; ein Parser, der das Suffix verlangt, verweigert genau den Fall, für den `--migrate` da ist.

## The gate's plugin half: every plugin chain against the live database (#1742)
A plugin with tables has its OWN Alembic chain and version table; the core head says nothing about it. After the
core verdict the gate asks the NEW image which chains the instance's plugins bring (`docker run … python -m
utils.plugin_migrations describe`, plugins from `PLUGIN_MODULES` in ConfigMap + private Secret) and the live
database which revision each version table holds. The judgement is `bin/lib/plugin-migration-gate.sh`, sourced by
BOTH `bin/deploy-production.sh` and `bin/update-compose-instance.sh` — change it there, never in one script.
- 🛑 **The revision probe is piped INTO the old pod** (`kubectl exec -i … python - <tables> <
  src/backend/utils/plugin_db_revisions.py`): that pod may predate plugin chains or not carry the plugin. The file
  must stay self-contained (SQLAlchemy + `utils.config` only).
- 🛑 **Unclear = no rollout, with `--migrate` too:** a named plugin that does not load in the bare image, an
  unreadable chain, a probe without its closing line, a registered UI directory without a usable manifest.
  Registering a plugin must therefore not depend on the instance's environment.
- The Job (`k8s/alembic-upgrade-job.yaml`) runs `alembic upgrade head && python -m utils.plugin_migrations
  upgrade` and mounts the optional Secret, where an instance may keep `PLUGIN_MODULES`.
- No plugin, or none with a chain: nothing is asked of the database. Reference: `docs/PLUGIN_UI.md`.
- 🛑 No `producer | grep -q` / `… | head -1` in the gate code: under `pipefail` an early reader turns a finding
  into exit 141. Here-strings instead (`grep -q … <<< "$out"`).

## Bildmarken in den Manifesten
🛑 `kubectl set image` ändert die LIVE-Objekte, NICHT die Dateien — ohne Nachziehen wirft ein späteres
`kubectl apply -f` die Instanz auf das alte Bild zurück. `bin/deploy-production.sh` ruft dafür
`bin/k8s-write-image-tags.sh` **vor** der Drift-Prüfung und schreibt die Marken selbst; **committet
aber nicht** (die Manifeste einer privaten Instanz liegen in einem zweiten Repo — der Hinweis nennt das
richtige). Vorher war das Handarbeit nach jedem Deploy, und dreimal in Folge hieß der nächste x-ren-Commit
„Bildmarken auf den Live-Stand".
🛑 Ersetzt wird **nur die Marke hinter `renfield/<bild>:`**, nie der Registry-Name: das öffentliche Repo
trägt dort absichtlich den Platzhalter `your-registry.example`.
🛑 **`:latest` bleibt `:latest`** — ein gleitender Zeiger ist kein festgeschriebener Stand. Die öffentlichen
Manifeste tragen ihn absichtlich; ein frisch über `overlays/private/` aufgesetzter Cluster zöge sonst für
immer das Bild des Tages, an dem zuletzt jemand deployt hat. Beim ersten echten Lauf schrieb der Schritt
genau das in sieben öffentliche Manifeste (2026-09-29, zurückgenommen). Die private Instanz ist davon nicht
betroffen: dort stehen überall konkrete Marken, und die werden nachgezogen wie gehabt.
🛑 Ein fehlgeschlagener Schreibvorgang (schreibgeschützte Datei) wird **gemeldet und beendet mit 1** — er
zählte vorher als Erfolg, und der Betreiber las „5 Manifeste geschrieben", während nichts geschrieben war.
Bei Teilerfolg nennt die Ausgabe beide Hälften: was steht und was von Hand nachzuziehen ist.

🛑 `RENFIELD_REGISTRY` und `RENFIELD_BUILD_HOST` sind in den Release-Skripten (`deploy-production`, `release-voice-server`,
`update-compose-instance`, `pip-audit`, `refresh-backend-lock`; `test-in-image` braucht nur den Build-Host) Pflicht, ohne Default: echte Hosts und Logins stehen nicht im Repo. Geprüft wird
NACH der Argumentauswertung (`--help` geht ohne), vor dem ersten Schritt (`test_release_scripts_help.py`).
