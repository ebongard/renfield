# GPU-Fallback auf Host D (kalt)

**Stand:** 2026-11-23 (#1636). Proxmox-Host D (V100 32 GB + RTX 4060 Ti 16 GB) kann die
Produktions-GPU-Schicht beider Instanzen übernehmen, wenn eine Karte ausfällt. **Kalt** heißt:
nichts schaltet von selbst. Host D wird regelmäßig ausgeschaltet; umgeschaltet wird von Hand mit
`bin/gpu-failover.sh`, und zurück ebenso. Bestand und Rollen: `docs/GPU_TOPOLOGY.md` §1/§2/§6.

## Was wohin geht

| Teil | Ausfall von | Schlüssel in `renfield-env` | Ziel auf Host D (`gpu-ct`, 192.0.2.137) |
|---|---|---|---|
| `llm` | 5090 (`gpu-server.local:8081`): Chat, Agent, Gedächtnis, Vision | `LLM_OPENAI_BASE_URL`, `OLLAMA_VISION_URL` | `llama-server` auf der V100, `:8081/v1` |
| `ollama` | 5070 Ti (Cluster-Ollama): Intent, Embeddings, Chat-Fallback (der Router seit 2026-12 auf dem Hauptserver, `AGENT_ROUTER_URL`) | `OLLAMA_URL`, `OLLAMA_EMBED_URL`, `LLM_OPENAI_EMBED_BASE_URL` | Ollama 0.30.8 auf der 4060 Ti, `:11434` |
| `voice` | 5060 Ti (voice-server): STT, TTS, Sprecher, Meetings | `VOICE_SERVER_URL` | voice-server auf der 4060 Ti, `:8091` (anonym) — **nur Haushalt** |

Nur diese Schlüssel ändert das Skript, sonst nichts. Ein Schlüssel, der in git leer ist, bleibt
leer: eine abgeschaltete Funktion schaltet der Fallback nicht ein.

**Voice fällt nur für den Haushalt um.** `:8091` auf Host D ist der anonyme Zugang; wer dort
ankommt, gilt als Haushalts-Client. xidra spricht mit dem authentifizierten Zugang des
voice-servers (eigene Konfiguration im `x-ren`-Repo) und wird nie auf Host D gezeigt:
`to-hostd voice` (auch mit `all` oder `--instance both`) lässt xidras `VOICE_SERVER_URL` stehen,
prüft für xidra keinen Host-D-Voice-Endpunkt und sagt das in der Ausgabe („household-only").
Fällt der voice-server aus, hat xidra bis zur Reparatur keine Sprache.

## Ablauf

0. **Adresse setzen:** `export HOSTD_GPU_HOST=<LAN-Adresse von gpu-ct>` (z. B. 192.0.2.137).
   Ohne sie verweigern `status` und `to-hostd` mit rc 2; das Repo nennt keine LAN-Adresse.
   `to-prod` braucht sie nicht (es stellt git wieder her).
1. **Host D einschalten.** gpu-ct startet zuerst, die Testinstanz danach. `llama-server` braucht
   nach einem Kaltstart **etwa 1:50 min**, bis das Modell geladen ist (vorher HTTP 503).
2. **Prüfen:** `bin/gpu-failover.sh status`. Das Skript fragt die Endpunkte **aus dem
   Backend-Pod** jeder Instanz ab, also auf demselben Weg, den das Backend nimmt. Alle
   Host-D-Zeilen müssen `OK` zeigen.
3. **Umschalten, nur den ausgefallenen Teil:**
   `bin/gpu-failover.sh to-hostd llm` (oder `ollama`, `voice`, `all`; `--instance household|xidra|both`,
   Vorgabe `both`; `--dry-run` zeigt nur an). Ist ein Endpunkt auf Host D nicht gesund oder
   findet das Skript in einer Instanz kein Backend-/Worker-Deployment (falscher Kontext, fehlende
   Rechte) oder kann es die ConfigMap in git nicht lesen (für xidra liegt sie im `x-ren`-Checkout
   neben dem Repo, sonst `X_REN_DIR` setzen; das gilt auch beim Aufruf aus einem Worktree), ändert
   es **nichts**, in keiner Instanz: geprüft wird alles, bevor die erste umschaltet.
   Sonst setzt es die Schlüssel, markiert die ConfigMap
   (`renfield.io/gpu-failover`) und startet Backend und Worker neu. Die Init-Container
   (`wait-for-deps` in Backend, document-worker, meeting-worker) warten auf die Endpunkte **aus
   der ConfigMap**, nicht auf feste Namen: `LLM_OPENAI_BASE_URL` (bis `WAIT_CUDA_MAX_SECONDS`,
   30 s, solange der LLM-Fallback an ist), `OLLAMA_EMBED_URL` (bis `WAIT_OLLAMA_MAX_SECONDS`,
   Vorgabe 120 s) und im meeting-worker `VOICE_SERVER_URL` (bis `WAIT_VOICE_MAX_SECONDS`,
   Vorgabe 120 s). Danach starten die Pods eingeschränkt, statt im Init zu hängen — mit
   `strategy: Recreate` ist der alte Pod da schon weg. xidras Manifeste im `x-ren`-Repo
   warten seit 2026-12-20 genauso (dort fällt der Ollama-Vorgabewert auf den FQDN über
   Namespaces zurück, nie auf das bloße `ollama`); xidras meeting-worker wartet auf seine
   authentifizierte `VOICE_SERVER_URL`, die der Fallback nie umstellt.
   **Läuft ein Rollout nicht durch** (`rollout status` nach 300 s), bricht das Skript nicht
   mittendrin ab: es schaltet trotzdem jede gewählte Instanz um (keine bleibt auf der
   ausgefallenen Karte), endet mit rc 1 und druckt die Wiederherstellung. Die ConfigMap ist
   dann umgeschaltet und markiert; Pods, die später hochkommen, lesen die neuen Werte. Ursache
   mit `kubectl -n <ns> get pods` / `describe pod` suchen, danach `rollout restart`, oder mit
   `to-prod` zurück.
4. **Zurück, sobald die Produktion wieder gesund ist:** `bin/gpu-failover.sh to-prod <teil>`. Das
   Skript setzt die Werte **aus git** zurück und verweigert das, solange der Produktionsendpunkt
   nicht antwortet (`--force` überstimmt). Danach muss `status` „GPU keys = git" zeigen; die
   Markierung verschwindet erst, wenn kein Schlüssel mehr abweicht.

**Warum ein Live-Patch hier erlaubt ist:** Sonst gilt „nie `renfield-env` live patchen"
(`.claude/rules/deploy.md`). Der Fallback ist die eine Ausnahme, weil er ein vorübergehender
Zustand ist, und `to-prod` beendet ihn auf den Stand in git. Ein Deploy während des Fallbacks
(`kubectl apply` der ConfigMap) schaltet stillschweigend zurück auf die ausgefallene Karte.
Deshalb während des Fallbacks nicht deployen, oder danach `to-hostd` erneut ausführen.

## Host D ausschalten

`bin/gpu-failover.sh status` zuerst. Zeigt eine Instanz „DIFFERS FROM GIT“, läuft ein Fallback:
dann `to-prod`, sonst verliert die Produktion mit dem Ausschalten ihre GPU-Schicht. Danach
`ssh root@192.0.2.49 poweroff` (Proxmox fährt beide Container sauber herunter). Host-Seite
(NIC-Pinning, DHCP-Zuweisungen, Einschalten): `private_k8s/docs/hostd-gpu-testsystem.md`.

## Grenzen

- **Langsamer:** Die V100 dekodiert mit etwa 0,4× der 5090 (§4.6). Sie drosselt bei 83 °C
  thermisch; das ist eine Frage des Luftstroms, ein Power-Limit hilft nicht.
- **Browser-Voice bleibt beim Voice-Fallback weg.** Das Skript schaltet nur den Weg über das
  Backend (Satelliten, App). Die IngressRoutes für `wss://…/ws/voice`
  (`private_k8s/voice-server/41-/42-*`) zeigen weiter auf den Cluster-Dienst.
- **Watchdog bleibt auf Produktion:** `WATCHDOG_TARGETS` prüft weiter den Produktions-voice-server.
  Während eines Voice-Fallbacks ist der wirklich aus, der Alarm ist also richtig; das Skript
  verschiebt das Ziel absichtlich nicht (der Test `test_gpu_failover.py` nimmt den Schlüssel
  als einzige Ausnahme aus der Prüfung „jeder GPU-Schlüssel wird umgeschaltet").
- **Nicht abgedeckt:** Reva (`ollama.test.local`, `voice.test.local`) und der Twin
  (`TWIN_OLLAMA_URL=gpu-server.local:11434`) haben eigene Konfigurationen.
- **Ollama-Version:** Host D ist auf 0.30.8 gepinnt (geteilter Modellspeicher nur lesend, §6),
  der Cluster läuft mit `:latest` (2026-11-23: 0.35.1). Neue Modelle zieht nur der Cluster-Pod;
  was dort nicht im Speicher liegt, fehlt auch auf Host D.
- **Feste Adresse:** Die Ziele sind IP-Adressen (Pods lösen kein mDNS auf). gpu-ct
  (192.0.2.137) und die Testinstanz (192.0.2.51) haben deshalb seit 2026-11-23 eine feste
  DHCP-Zuweisung auf der OPNsense (ISC-DHCP, LAN, Hostnamen `gpu-ct` und `renfield-test`). Wer
  einen Container neu anlegt, bekommt eine neue MAC und muss die Zuweisung nachziehen. Sonst zeigt
  der Fallback ins Leere, und das Skript bricht schon am Probe-Schritt ab.

## Bausteine

| Datei | Was |
|---|---|
| `bin/gpu-failover.sh` | das Umschalten (`status`, `to-hostd`, `to-prod`); Tests: `tests/backend/test_gpu_failover.py` |
| `deploy/hostd/llama-server.service` | V100, Modell auf der lokalen SSD, persistenter PTX-JIT-Cache |
| `deploy/hostd/ollama.service` | 4060 Ti, 0.30.8 per Digest gepinnt, Cluster-Modellspeicher nur lesend |
| `deploy/hostd/voice-server.service` | 4060 Ti, Produktions-Digest, lokaler beschreibbarer HF-Cache |
| `deploy/hostd/renfield-test/` | die Testinstanz (LXC 101), README mit Installation und Update; Tests: `tests/backend/test_hostd_test_instance.py` |

**Testinstanz = Produktion + `overrides.env`:** Sie läuft mit den Produktionseinstellungen;
`overrides.env` schaltet alles ab, was ein echtes System oder einen Menschen erreicht, auch die
Telefonie (eine zweite Anmeldung an der echten Leitung oder ein ausgehender Anruf erreicht eine
echte Person). Ein neuer Prod-Schalter lässt `test_hostd_test_instance.py` rot werden, bis er
eingeordnet ist.

**Tests:** `test_gpu_failover.py` fährt das echte Skript gegen eine `kubectl`-Attrappe;
`test_hostd_test_instance.py` prüft `render.py` und die echten Dateien. Die Testkopie auf der
Build-Box braucht dafür zusätzlich `deploy` im `rsync` (sonst überspringt das Modul).

Bilder: ein Harbor-Robot `robot$renfield+<pull-robot>` (nur Pull, Projekt `renfield`). Der Token liegt
nur in der Docker-Konfiguration der beiden Container. Die Registry ist dort auf das LAN gepinnt
(`private_k8s/docs/harbor-registry-internal-pin.md`).

## Übungen

| Datum | Instanz | Teil | Ergebnis |
|---|---|---|---|
| — | — | — | noch keine; die erste ist auf xidra geplant, danach der Haushalt |
