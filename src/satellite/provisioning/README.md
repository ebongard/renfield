# Renfield Satellite Provisioning

Ansible playbook for provisioning Raspberry Pi Zero 2 W and Orange Pi (arm64, `satellite_platform: orangepi`) satellites — bare-metal, same playbook. A fresh Orange Pi first gets `orangepi-first-boot.sh` (as root).

## Supported Hardware

| HAT | `hat_type` | LEDs | SPI | Power Pin | ALSA Card |
|-----|-----------|------|-----|-----------|-----------|
| ReSpeaker 2-Mic HAT V1 (WM8960) | `2mic` | 3 | 0:0 | — | `seeed2micvoicec` |
| ReSpeaker 2-Mic HAT V2 (TLV320AIC3104) | `2mic-v2` | 3 | 0:0 | — | `seeed2micvoicec` |
| ReSpeaker 4-Mic Array | `4mic` | 12 | 0:1 | GPIO 5 | `seeed4micvoicec` |
| Whisplay HAT (WM8960) | `whisplay` | — | — | — | `wm8960soundcard` |
| ReSpeaker XVF3800 (USB) | `xvf3800-usb` | ring via `xvf_host` | — | — | `Array` |

## Prerequisites

On your **control machine** (Mac/Linux):

```bash
pip install ansible
```

On the **Pi** (fresh Raspberry Pi OS image):
- SSH enabled, user configured
- Network connected (Wi-Fi or Ethernet)
- SPI and I2C enabled in `raspi-config`

## Quick Start

Provision a single satellite:

```bash
cd src/satellite/provisioning
ansible-playbook -i inventory.yml provision.yml --limit satellite-hobbyraum -v
```

Provision all satellites:

```bash
ansible-playbook -i inventory.yml provision.yml -v
```

## Tags

Run individual phases:

```bash
# Just update the config
ansible-playbook -i inventory.yml provision.yml --limit satellite-hobbyraum --tags config

# Just redeploy code
ansible-playbook -i inventory.yml provision.yml --limit satellite-hobbyraum --tags app

# Just update models
ansible-playbook -i inventory.yml provision.yml --limit satellite-hobbyraum --tags models

# Just (re)apply WM8960 audio-mixer tuning (ALC + mic input path) — restart-free
ansible-playbook -i inventory.yml provision.yml --limit satellite-wohnzimmer --tags audio
```

Available tags: `system`, `network`, `watchdog`, `boot`, `driver`, `python`, `app`, `config`, `wifi`, `bluetooth`, `journald`, `models`, `service`, `audio`

### WM8960 audio tuning (`2mic` / Whisplay)

openWakeWord scores on raw amplitude, so WM8960-based HATs need mixer tuning in
front of the model (`--tags audio`, restart-free):

- **ALC** (`wm8960_alc_enabled`, + `wm8960_alc_*` / `wm8960_noise_gate_*`) —
  hardware AGC that lifts quiet/far speech toward a target level.
- **Input capture path** (`wm8960_input_path_enabled`, + `wm8960_input_boost`
  1–3; 0 re-mutes) — routes the mics to the ADC (unmutes the input path) and sets the
  **pre-ALC** Input Boost. The Seeed 2-Mic (`2mic`) ships this **muted / maxed**,
  which starves the ADC — a `2mic` sat that never fires a wakeword is almost
  certainly this. An SNR sweep found the maxed boost (+29 dB) buries speech in
  ALC-amplified noise (SNR ~4.6 dB); `wm8960_input_boost: 1` (+13 dB) → ~17.8 dB.
  The ALC normalizes loudness, so the **Input Boost, not the PGA, is the SNR
  lever**. NB: `2mic-v2` is a different codec (TLV320AIC3x) — these vars don't
  apply. Persisted on-device by `alsactl store`.

## Dry Run

Preview changes without applying:

```bash
ansible-playbook -i inventory.yml provision.yml --limit satellite-hobbyraum --check -v
```

## HiFiBerry DLNA Renderers (http TTS)

The `hifiberry` inventory group + `provision-hifiberry.yml` are **separate from
the satellites** — a HiFiBerry is a DLNA music renderer, not a Renfield
satellite. The playbook pins `renfield.local` in `/etc/hosts` so the HiFiBerry's
gstreamer can fetch backend-served **http** TTS audio (relay/announce). Without
it, TTS to the HiFiBerry fails *silently* (the renderer reports `playing` but
never fetches the URL).

Why only the HiFiBerry: Linn/openHome renderers resolve `renfield.local` via DNS
natively; the HiFiBerry's systemd-resolved hijacks `.local` as mDNS (NOTFOUND
before DNS), so gstreamer's getaddrinfo can't resolve it. (TTS delivery is http,
so no TLS/CA step is needed — that was removed when delivery moved off the
self-signed https URL.) Full background: `docs/MESSAGE_RELAY.md` → "TTS audio
delivery to renderers".

```bash
cd src/satellite/provisioning
# Login user is root (HiFiBerryOS has no sudo) → --ask-pass (the vendor default password; see the HiFiBerryOS documentation)
ansible-playbook -i inventory.yml provision-hifiberry.yml --ask-pass --limit hifiberry-arbeitszimmer

# Dry run
ansible-playbook -i inventory.yml provision-hifiberry.yml --ask-pass --check
```

Idempotent. Tags: `hosts`. **Re-run after a HiFiBerryOS update** — an OS update
wipes the `/etc/hosts` edit.

## Adding a New Satellite

1. Add the host to `inventory.yml`
2. Create `host_vars/<hostname>.yml` with HAT-specific settings
3. Run the playbook
4. **Acoustically commission the room — MANDATORY.**
   See [`docs/SATELLITE_ACOUSTIC_COMMISSIONING.md`](../../../docs/SATELLITE_ACOUSTIC_COMMISSIONING.md).

### Step 4 is not optional

Provisioning gets the hardware working. It does NOT make the satellite usable.

A wakeword model only rejects noise it was trained to reject, and every room has
its own signature. A satellite whose room is absent from the model's
hard-negative set will false-fire — `renfield_de` v1 measured ~16 FP/hr on
synthetic speech and then fired **~500/hr** in real rooms. Mic-gain levers
reduce this; only room-specific hard-negatives eliminate it.

```bash
# From the repo root, after provisioning:
bin/capture-room-ambient.sh satellite-<room> --minutes 45 --label commissioning
# On an XVF3800/USB host the mic is exclusive: the capture needs the satellite
# service stopped for its duration, which must be authorised explicitly.
bin/capture-room-ambient.sh satellite-<room> --minutes 45 --allow-service-stop
```

Capture while the room is **in use** — a quiet noise floor is not what
false-fires the model. Then derive the detector-side mono, retrain, and validate
against the room's held-out ambient. The full six-step gate, the acceptance
thresholds, and the per-room event checklist are in the commissioning doc.

## Host Variables

| Variable | Description | 2-mic default | 4-mic default |
|----------|-------------|---------------|---------------|
| `hat_type` | `"2mic"`, `"2mic-v2"`, `"4mic"`, `"whisplay"`, or `"xvf3800-usb"` | `"2mic"` | `"4mic"` |
| `satellite_platform` | `"raspberrypi"` or `"orangepi"` | `"raspberrypi"` | `"raspberrypi"` |
| `satellite_enrollment_token` | Enrollment PSK (mint with `bin/enroll_satellite.py`; only in gitignored host_vars) | `""` | `""` |
| `satellite_id` | Unique satellite ID | — | — |
| `satellite_room` | Room name | — | — |
| `led_num` | Number of APA102 LEDs | `3` | `12` |
| `led_spi_device` | SPI device number | `0` | `1` |
| `led_power_pin` | GPIO for LED power | `null` | `5` |
| `audio_device` | ALSA capture device | `"capture"` | `"default"` |
| `audio_playback_device` | ALSA playback device | `"plughw:0,0"` | `"default"` |
| `audio_channels` | Recording channels | `2` | `1` |
| `beamforming_enabled` | Delay-and-Sum beamforming | `true` | `false` |

## Safety Notes

- The playbook uses `systemctl start`, not `restart` — safe for first provisioning
- Each step is idempotent — safe to re-run
- Driver installation triggers a reboot (handled automatically)
- For code-only updates, use `--tags app` to skip hardware steps

## Verification

The run checks itself: the task **"Acceptance — microphone and service"** at
the end fails the host when the ALSA card its `asoundrc-<hat_type>.j2` opens
(`mic_alsa_card` in the play vars) is missing from `/proc/asound/cards`, or
when `renfield-satellite` is not active. The earlier checks only record their
result (`ignore_errors`), so config and service still land, but the run ends
red and the "provisioned successfully" summary is not printed. A check that did
not run (`--tags config`, `--check`) gives no verdict.

Then check by hand:

```bash
# Sound card detected?
ssh satellite-hobbyraum.local "cat /proc/asound/cards"

# Service running?
ssh satellite-hobbyraum.local "sudo journalctl -u renfield-satellite -n 30"

# Expected log lines:
#   LED power enabled on GPIO5       (4-mic only)
#   SPI opened: bus 0, device 1      (4-mic only)
#   Connected to server
```

These checks prove the hardware works. They do NOT prove the satellite is
usable. The acoustic gate is what closes that gap:

```bash
# No DC offset on the capture chain (AIC3104 HATs default to HPF Disabled)
ansible satellite-<room> -i inventory.yml -m shell \
  -a "amixer -c 0 sget 'ADC HPF Cut-off' | grep Item"

# False positives show up as wakes with empty transcriptions
kubectl --context my-cluster -n renfield logs deploy/backend --since=12h \
  | grep empty_transcription | grep -oE "sat-[a-z]+" | sort | uniq -c | sort -rn
```

A room that dominates the empty-transcription count, with near-zero successful
sessions, has not passed acoustic commissioning — regardless of what the
provisioning checks say.
