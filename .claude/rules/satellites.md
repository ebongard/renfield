---
paths:
  - "src/satellite/**"
  - "tests/satellite/**"
  - "k8s/satellite-*.yaml"
  - "src/backend/ha_glue/services/satellite_*.py"
  - "src/backend/ha_glue/api/websocket/satellite_handler.py"
  - "src/backend/ha_glue/api/routes/presence.py"
---
# Satellites & voice capture

🛑 **Ein ausgefallener Satellit faellt NICHT von selbst auf.** Bis 2026-09-26 gab es
dafuer nichts: die halbe Flotte war dunkel (Esszimmer 1 Tag, Arbeitszimmer 2 Tage,
Gästezimmer 30 Tage) und keine einzige Benachrichtigung. Jetzt meldet die stuendliche
Aufgabe `satellite_fleet_watchdog` die Fehlenden. Das Lebenszeichen ist die LAUFENDE
Registratur des `SatelliteManager`, NICHT `satellites.last_authenticated_at` — die
Spalte wird nur beim Verbindungsaufbau gesetzt und altert bei einem stabil verbundenen
Geraet, waehrend es quicklebendig ist. Details: `.claude/rules/scheduled-tasks.md`.
🛑 **Ein TAUBER Satellit sieht gesund aus** — verbunden, Heartbeat, 0 Fehler, aber keine
Frames (Wohnzimmer 2026-11: XVF3800-Stream `RUNNING`, `hw_ptr` 0, zwei Tage). Pruefen auf dem
Geraet: `/proc/asound/cardN/pcm0c/sub0/status` zweimal im Abstand von 2 s — `hw_ptr` muss
laufen. Ein Dienst-Neustart setzte das Geraet NICHT zurueck, erst der Neustart des Pi.
Das Signal im Backend ist der Zaehler `capture_fresh_chunks` (ab 1.4.20), NICHT der Pegel:
ohne Mikrofon wechselte der Hobbyraum-Pegel zwischen zwei exakten Werten (wiederholte
Puffer, ~40 % CPU) und galt als lebendig. Wiederholte Bloecke zaehlen nicht, konstante
(digitale Stille) immer. Fuer aeltere Satelliten bleibt der Pegel: `-96.0` dB heisst
„noch kein Frame", `-90.3` heisst „Frames, aber digital still" und ist KEIN Ausfall (#1211,
`docs/SATELLITE_MONITORING.md`).
🛑 **Ein fehlendes Mikrofon wird NICHT ersetzt (ab 1.4.21).** Ohne XVF3800 verschwindet `default`,
und PortAudios Vorgabe-Eingang ist das `pulse`-Null-PCM aus `/etc/asound.conf`: seine Lesezugriffe
kehren sofort zurueck, die Erfassungs-Threads drehten bei 100 % CPU auf erfundenem Audio. Ein
spaeter eingestecktes Mikrofon braucht einen Dienst-Neustart.
🛑 **Keine PortAudio-/ALSA-Geraeteproben auf einem laufenden Satelliten mit exklusivem Mikrofon**
(`xvf3800-usb`, 4mic): das gehaltene Geraet fehlt in der Liste, und die Probe hat das Wohnzimmer
vermutlich festgesetzt (2026-11-09). Nur `/proc/asound/…/status` lesen.


Loaded only when a satellite file is read. Trust/OTA signing lives in `satellite-trust-ota.md`.
Long form: `docs/design/ble-presence-improvement.md`, `docs/SATELLITE_ACOUSTIC_COMMISSIONING.md`,
`docs/SATELLITE_OTA_UPDATES.md`, `docs/XVF3800_SATELLITE.md`.

## Never
- **Never run `journalctl` scans or `journalctl -f` over SSH on a Pi Zero 2 W satellite.** Two such sessions on
  2026-09-19 were each followed by the device dropping off the network and rebooting (the capture loop must not be
  starved; an I2S overflow can crash the kernel). Track a voice turn from the backend log and the voice-server log
  (`faster_whisper: Processing audio with duration …` = the true recording length). Pi Zero SD cards are fragile:
  ask before restarting a satellite service.
- **Never let the turn-end REASON die in a log line.** `audio_end` carries `silence` | `button` | `timeout`;
  `timeout` = the cap cut the utterance MID-SENTENCE, and only logging it made a truncated recording
  indistinguishable from a finished sentence (7 cases in 7 days). `truncation_notice()` prepends a DETERMINISTIC
  hint — never a prompt addition — and `turn_end_reason` rides in the `session_end` event.
- **Never put a user, text or audio into `voice_turn_traces`** (#1613, `VOICE_TURN_TRACES_ENABLED`, dark): content-free
  by contract (test-enforced column list). Written at the SESSION END (`_end_session_internal`/`force_release`, once),
  never at `audio_end`; `finished_at` = max(session end, TTS send + WAV duration) because the device re-arms its wake
  word while still playing. `resumed` from `audio_end` measured answer latency, from the session end the answer's
  length. Long form: `docs/VOICE_PIPELINE_DESIGN.md` → Turn-end trace.
- **Never derive a duration from a bounded container.** The turn clock is `_recorded_chunks`; until v1.4.9 the length of
  a buffer capped at 500 chunks (40.0 s) was used, so a limit above 40 s silently never fired.
- Never commit wake-word models, device MACs/IRKs, enrollment tokens or ambient captures (`data/wakeword-ambient/`).

## Permissions on a voice turn
- Recognised speaker → that user's permissions; unrecognised → `None`, which every gate reads as "no permission model"
  (#690 fail-open). `resolve_anonymous_identity()` replaces that None under auth-on, and **exactly one** of two
  mechanisms owns the turn: `SATELLITE_DEVICE_ACCOUNT` (dark) names a user — then its ROLE is the grant set and the
  list below is not read; otherwise `SATELLITE_ANONYMOUS_PERMISSIONS` (dark) supplies a POSITIVE list over ALL MCP
  servers — an unnamed server is denied, read-only ones too. Both empty = unchanged; neither applies while auth is off.
- A device account is an identity, not a person: `users.is_device_account` (the flag is the contract, never the name)
  blocks memory extraction and presence booking wherever the identity came from — the speaker lookup reads it too, so
  linking a speaker to a device account cannot smuggle them back in. A configured device account that does not resolve
  (unknown name, user without the flag, DB hiccup) DENIES the turn; widening silently would be worse than a refusal.
- **`get_permissions()` needs `selectinload(User.role)`.** It reads the `role` relationship, and an async session
  raises `MissingGreenlet` on a lazy load — inside the session too. Both permission lookups swallow exceptions, so the
  failure mode is not a traceback but a recognised speaker with no id and no rights: no presence, no extraction.
- A denial is marked `permission_denied` and SPOKEN; swallowing it would let the model answer the refused question.
- **A spoken turn runs through the agent loop** (`ha_glue/services/voice_agent_turn.py`, stage 6): area question,
  the role's registry, the loop, the output gate — one seam, called once from the handler with
  `sat_user_permissions` / `sat_user_id` unchanged. 🛑 The device account's ROLE is now the whole bound of an
  unrecognised voice; the classifier's list (`is_offered`) only guards the classic path, which remains for
  `AGENT_ENABLED=false` and for a turn with a camera snapshot. A refusal with no tool that worked replaces the
  model's answer (`_RefusalNotingExecutor`).

## Voice turn
- 🛑 The turn runs inline, so the socket is read by `ClientFrameReader` meanwhile (#1570): frames wait and are processed
  AFTER the turn in order (8 MiB budget, then 1013) — never `websocket.receive()` in the loop. Long form: `CONVERSATION_API.md`.
- A turn ends on VAD silence after the grace period: `vad.min_listening_seconds` 2.0 s + `silence_duration_ms` 1.2 s,
  capped by `vad.max_recording_seconds` (fleet 60 s). `_recorded_chunks` and `vad.reset()` are zeroed at EVERY
  LISTENING entry, including `_on_server_state_change("listening")`.
- **Silero v5+ is a streaming model:** every 512-sample frame needs the previous 64 samples prepended (576 per call),
  over a gap-free stream — the 1280-sample chunk is not a multiple of 512, so the remainder carries over, never
  zero-padded. Bare frames score ~0.00 for clear speech (0/118 vs 114/118 chunks): every turn in the fleet was cut at
  ~3.3 s until v1.4.11. Log signature: voice-server durations all 3.1–3.4 s. The model is pinned by tag + sha256
  (`silero_vad_version` / `silero_vad_sha256` in `provisioning/group_vars/satellites.yml`);
  before bumping run `tests/satellite/test_silero_vad_streaming.py` with `SILERO_VAD_MODEL` + `SILERO_VAD_SPEECH_WAV`.
- An inference error must fall back to RMS, never be judged: neutral 0.5 reads as SPEECH at threshold 0.5.
- **A second `tts_audio` while one plays was DROPPED before 1.4.22** (the player refuses it). The slow-turn filler
  (#1576, `SATELLITE_FILLER_ENABLED`) therefore goes only to a device advertising `tts_queue`, with `is_final=False`,
  never routed, and only in a language with its own Piper voice. Fixed text in code (`satellite_filler.py`), never a prompt.
- `RATE_LIMITED` means ONE dropped frame, not a failed session — it must not reset a running turn (#1284).
- `wakeword.vad_gated` is off by default; turning it on makes the VAD a precondition for the wake word.
- **A camera satellite photographs the room on EVERY wake word**, so an image on `audio_end` says nothing about the
  question. Without `SATELLITE_VISION_QUERY_GATE_ENABLED` every such turn went to the vision model, and a dark room
  answered "Wie spät ist es?" with "das Bild ist komplett schwarz" (Esszimmer, 2026-11-06). With it the intent model
  first decides (`is_visual_query`, JA/NEIN); anything but a clear JA (NEIN, unparseable, error, open breaker)
  answers WITHOUT the image — never fall back to vision on a failed check.

## One source for fleet settings
Every satellite, the Orange Pis included, is provisioned from Ansible
`src/satellite/provisioning/group_vars/satellites.yml` + host_vars. Until 2026-11-06 the Esszimmer pod had its own
ConfigMap, and #1282 raised the recording limit only in group_vars (the pod kept 15 s); a second source must not
come back. The service's `MemoryMax` is `satellite_memory_max` there: 450M on a Pi Zero 2 W (512 MB, AC108
headroom), 1G on the Orange Pis — at 450M their page cache pressed against the cap and an OTA's pip stalled in reclaim.

## Orange Pi Zero 3W: bare-metal like the Pis (both since 2026-11-05/06, no satellite in k8s any more)
Why: OTA cannot update a pod (code lives in the ephemeral container layer), and a cluster node with an always-on mic
needs 6443/10250/VXLAN out of the IoT VLAN. Bare-metal = the Pi playbook with `satellite_platform: orangepi` in
host_vars: it skips `/boot/firmware/config.txt`, uses Ubuntu groups via `satellite_hw_groups` and adds the Orange Pi
host tasks (CPU cap 1.2 GHz, conditional XVF3800 USB re-enumeration at boot, logs on disk). A fresh board first gets
`provisioning/orangepi-first-boot.sh` as root (fresh machine-id + SSH host keys, the ansible user); camera:
`provision-camera.yml` (only an IMX219 works, a Camera Module 3/IMX708 never enumerates).
Traps: systemd refuses a unit naming a missing group (`216/GROUP`); the XVF3800 udev rule needs its add event replayed
without the Pi's reboot (handler `apply XVF3800 udev rule`, else `xvf_host` "Failed to open device", ring dark);
`hey_renfield.onnx` is not in git — copy it from another satellite. **Leaving a cluster:** reset ON the node first
(disable kubelet, `kubeadm reset`, disable containerd), delete the Node object, then reboot to clear the iptables
(nothing persists them there). Deleting the Node first kills calico + kube-proxy while kube-proxy's DNAT of
192.168.1.230:443 stays, so the satellite loses the server; and a still-enabled kubelet re-registers the node on the
next boot. Only then the IoT VLAN, else the switch gets a .90.x lease and still fails the 443 check.
**XVF3800 ring: two scales.** Fleet brightness (config, night-dimming push) is the APA102's 0..31; the chip's
`LED_BRIGHTNESS` is 0..255 and dims only breath/rainbow, never solid colours. Passing 0..31 through left the breathing
idle ring dark on every XVF3800 until 1.4.16 — `XVF3800LEDController.chip_brightness()` converts. Idle = blue breath at
`LED_SPEED` 1; yellow is PROCESSING, so no room colour for idle.

## BLE presence
Phones rotate their address; `ble/rpa.py` resolves it with the per-person IRK and **silently no-ops without
`cryptography`**. Fleet default: continuous scan + `ble_scan_interval=3` on ALL satellites (a report-rate asymmetry
biases room arbitration). Do not bond a phone to one satellite — it out-shouts its neighbours. Since 1.4.23 EVERY BLE
cycle reports (also empty) with the scanner status, and a device only after a NEW advert (`presence-daypart.md`).
A voice/auth sighting pins the room for `PRESENCE_VOICE_HOLD_SECONDS` (60): BLE may confirm it but not move the user out —
before that, the next scan undid every voice move (the filter has no value for a room the phone was never heard in).
After the hold such a room stays until another room's FILTERED value is `PRESENCE_VOICE_RELEASE_MARGIN_DB` (10) above the floor.

## Wake word model files
The config push carries `model_sha256` per keyword (`services/wakeword_models.py`); a satellite ≥ 1.4.17 replaces
a differing file (verified, atomic, the old one kept as `.prev`) and reloads it. A failed update keeps the running
model but acks `success=false` (otherwise the backend shows the device synced); a model that does not load puts
`.prev` back, else the next restart loads the broken file and the room goes deaf. Older satellites only fetch a
model they lack — that is how two Pis ran an outdated `renfield_de` for months.
The detector loads the EXACT id first (`<keyword>.<ext>`, the file the update hashes); the substring match is only the
fallback (`alexa` → `alexa_v0.1`) — before 1.4.19 `renfield_de_v5` could win in glob order.

## Acoustic commissioning is mandatory
A new room is not live until its ambient audio is in the wake-word hard-negative set. The synthetic false-positive
metric lies by ~30×; mic-gain levers reduce false wakes, only room-specific negatives eliminate them.
**Who may hold the mic is a property of `hat_type`, and THE TEMPLATE DECIDES, NOT THE PROSE.** The criterion is whether
`provisioning/templates/asoundrc-<hat_type>.j2` resolves its capture PCM to a `type dsnoop` (`2mic`, `2mic-v2`,
`whisplay` → shareable) or straight to a device (`4mic` → `plughw:` because dsnoop/dmix crash the AC108 driver;
`xvf3800-usb` → `hw:Array`, dmix/dsnoop omitted on purpose → both EXCLUSIVE). "HAT mic" is NOT the criterion — #1388
first shipped with `4mic` in the shared column because the table was written against that prose. On an exclusive mic
`arecord` and the running service cannot both open the device, so the capture must stop `renfield-satellite` first.
`bin/capture-room-ambient.sh` reads `hat_type` from the inventory and branches; the stop is never silent
(`--allow-service-stop` or an interactive `yes`, and that switch FORCES the exclusive path from every mode — the
escape hatch when a classification is wrong on a device). A satellite left deaf by an aborted capture is worse than a
failed capture, so the restart hangs off a trap (EXIT/INT/TERM), `on_exit` first sets SIG_IGN for INT/TERM (inherited
by the `systemctl start` child — a second Ctrl-C is the REGULAR case, the slow ssh restart looks like a hang), retries
3× with a pause, and is confirmed with ONE `systemctl is-active`. **DEAF is only claimed when the STOP was confirmed**;
a failed stop yields a WARNING that the service is probably still running — the wrong verdict costs a trip.

## Provisioning acceptance
Every `ignore_errors` check in `provision.yml` registers a result that the final "Acceptance — microphone and service"
task reads (#1387, test-enforced). Never let two `when`-alternative tasks share a `register` — the skipped one
overwrites the real result. Background: `src/satellite/provisioning/README.md` → Verification.
- **Gesprochene Form steht im Agent-Prompt** (`spoken_channel_hint`), gesetzt von der Sprachnaht über
  `agent.answer_is_spoken()` — nicht aus dem Raumkontext gelesen —, im Platz `{self_learning_blocks}`, den jede
  Prompt-Variante trägt, und in den Zusammenfassungs-Ausgängen. Kein Nachbearbeiten des Antworttexts.
