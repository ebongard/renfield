# cuda-host — the 5090 host `gpu-server.local`

The chat and vision LLM of both instances runs outside Kubernetes on the RTX 5090 host
`gpu-server.local` (port 8081). This directory holds its host configuration; background and the
container definition are in [`docs/GPU_TOPOLOGY.md`](../../docs/GPU_TOPOLOGY.md) §2.

| File | Purpose |
|---|---|
| `llama-server.service` | systemd unit that runs the `llama-server` container (llama.cpp, image by digest) |
| `llm-ab.sh` | A/B of the installed image against a candidate, on port 8082, while the unit is stopped |
| `llm-check.py` | the check `llm-ab.sh` runs: plain chat, one tool call, decode speed (3 runs) |
| `llm-longctx.sh` | `llama-bench` prefill + decode at 0–128k context, two `full-cuda` images (unit stopped) |
| `52unattended-upgrades-no-nvidia` | apt.conf snippet that keeps the NVIDIA packages out of unattended-upgrades |
| `check-after-upgrade.sh` | read-only boot-safety check after an unattended run / before a reboot: packages, DKMS, initrd |

## Why a systemd unit

The container used to be a hand-made `docker run --restart unless-stopped`. At boot dockerd
started it before the NFS share `/mnt/llm` was mounted; the bind mount of the model file
failed, the container exited with 127, and dockerd never retried it. The backends' init
container `wait-for-deps` waits on `gpu-server.local:8081/health`, so both instances hung in Init.

The unit fixes that in three ways:

- `RequiresMountsFor=/mnt/llm` adds `Requires=` and `After=` on `mnt-llm.mount` (the share is an
  fstab entry with `x-systemd.automount`, so systemd generates that mount unit): the service
  starts only after the share is really mounted.
- `ExecStartPre=/usr/bin/test -r <model>` fails while a model file is absent, so docker never
  gets to bind a missing path.
- `Restart=always`, `RestartSec=10`, `StartLimitIntervalSec=0`: any failed start is retried
  every 10 s, forever. A failed start is no longer final.

Limit: if the mount itself fails (NFS server unreachable for longer than the fstab
`x-systemd.mount-timeout=180`), systemd reports a *dependency* failure, and `Restart=` does not
cover that. Then `sudo systemctl start llama-server` once the NFS server is back.

## Install (on `gpu-server.local`, needs sudo)

Check first that no long request is running (`curl -s localhost:8081/slots`, every slot
`is_processing: false`) — the switch is a short LLM outage for both instances.

```bash
sudo install -m 0644 llama-server.service /etc/systemd/system/llama-server.service
sudo systemctl daemon-reload
# hand the running container over to systemd
docker update --restart=no llama-server
docker stop llama-server && docker rm llama-server
sudo systemctl enable --now llama-server.service
# the model loads from NFS in about 1-2 minutes
until curl -fsS localhost:8081/health | grep -q '"ok"'; do sleep 5; done
```

Verify: `docker inspect llama-server` shows the same image digest and arguments as the unit,
`curl -s localhost:8081/props` reports the build and the model alias `qwen3.6`.

## Change the model, the arguments or the image

Edit `llama-server.service` here, commit, copy it to `/etc/systemd/system/`, then
`sudo systemctl daemon-reload && sudo systemctl restart llama-server`. Pin a new image by
digest (`docker buildx imagetools inspect ghcr.io/ggml-org/llama.cpp:server-cuda-<build>`),
never by the moving `server-cuda` tag. Update `docs/GPU_TOPOLOGY.md` §2 in the same commit.

A build can be pushed **without any tag**: upstream's `docker.yml` creates the
`server-cuda-b<N>` tags in a final job that is skipped as soon as ANY platform leg fails
(on 2026-11-18 and 2026-11-19 the unrelated `musa` leg did). The images are pushed by digest
all the same, and each leg uploads its digests as a run artifact:
`gh run download <run-id> -R ggml-org/llama.cpp -n digests-cuda_cuda12-amd64` lists
`cuda12 amd64 server sha256:…`. Before pinning such a digest, confirm the build from the image
itself — `docker run --rm --entrypoint /app/llama-server <image@digest> --version` and the
label `org.opencontainers.image.version` — because no tag vouches for it.

Test a new image before switching: with the unit stopped, `sh llm-ab.sh <image>` (both files
copied next to each other on the host) runs the installed image and the candidate one after
the other with the production arguments on port 8082 (plain chat, a tool call, decode speed). A long `sha256:` reference typed into the console is fragile — give
the pulled image a short local name first (`docker tag <image@digest> llama-new:b<N>`).

Never `docker restart` / `docker run` the container by hand while the unit is active: the
unit owns it and recreates it with `--rm`.

## NVIDIA driver: no unattended upgrades

Without the snippet, unattended-upgrades replaces the NVIDIA libraries while the old kernel module
stays loaded: every new GPU container then fails with "Driver/library version mismatch", and a
stop or crash of `llama-server` keeps the LLM down until a reboot (2026-12-04).

Install (on `gpu-server.local`, needs sudo):

```bash
sudo install -m 0644 52unattended-upgrades-no-nvidia /etc/apt/apt.conf.d/
# the NVIDIA packages now show up as blacklisted
sudo unattended-upgrade --dry-run -d 2>&1 | grep -i nvidia
```

apt appends list values from several `apt.conf.d` files, so the blacklist of
`50unattended-upgrades` stays in force. Never `#clear Unattended-Upgrade::Package-Blacklist`
in a later file — that would wipe this list too.

**What it covers.** unattended-upgrades applies every entry as a Python regex with `re.match`,
i.e. as a prefix of the package name. The four entries cover:

- driver metas: `nvidia-driver-*` (incl. `-open`), `nvidia-headless-*`;
- utils: `nvidia-utils-*`, `nvidia-compute-utils-*`;
- DKMS and kernel parts: `nvidia-dkms-*`, `nvidia-kernel-source-*`, `nvidia-kernel-common-*`,
  `nvidia-firmware-*`;
- every userspace library `libnvidia-*`, incl. `libnvidia-compute-*` (libcuda);
- the X driver `xserver-xorg-video-nvidia-*`;
- the CUDA-repo meta package `cuda-drivers` / `cuda-drivers-<series>` (a no-op while that repo is
  not an allowed origin; `cuda-toolkit-*` is not matched);
- deliberately also the container toolkit (`nvidia-container-toolkit*`, `libnvidia-container*`):
  it talks to the driver and moves only in the window as well.

**What it deliberately does not cover.** `linux-modules-nvidia-*`, `linux-objects-nvidia-*` and
`linux-signatures-nvidia-*` (Ubuntu's precompiled modules) are bound to the kernel ABI and must
move together with `linux-image-*`. Blacklisting them while the kernel still upgrades unattended
would boot a new kernel without an NVIDIA module. This host uses DKMS: a kernel upgrade builds the
installed driver version for the new kernel inside the kernel package's postinst.

That build can fail, and then the host does not boot. On 2026-10-26 a new kernel changed a
function signature the older driver (575) still called; the DKMS build broke off, the
postinst of the kernel packages stopped half-way (dpkg `iF`/`iU`), `update-initramfs` never ran,
`/boot/initrd.img-<new kernel>` was missing and the next boot panicked. While the machine runs
nothing of this is visible. So the blacklist does not make unattended runs safe by itself —
after every unattended run, and before every reboot, run the check below.

The only way to keep a kernel update from breaking the driver build is to blacklist the kernel
too (`linux-image-`, `linux-headers-`, `linux-modules-`, the `linux-generic` metas). That stops
kernel security updates on this host and turns every kernel update into a manual window as
well — an owner decision, not made here. The snippet leaves the kernel on the unattended path.

**Check after an unattended run and before every reboot.** `check-after-upgrade.sh` (read-only,
no sudo) fails on any of the three signs of 2026-10-26; all three must hold, two are not enough:

```bash
sh check-after-upgrade.sh
```

1. every package fully installed — `dpkg-query` status `ii` or `rc` only (the same as
   `dpkg -l | awk 'NR > 5 && $1 !~ /^(ii|rc)$/'` printing nothing);
2. `dkms status` lists the nvidia module as `installed` for every kernel in `/boot`;
3. `/boot/initrd.img-<kernel>` exists for every kernel in `/boot`, the newest included.

On a finding, do not reboot: `sudo dpkg --configure -a` shows the error that stopped the
postinst; a driver that no longer builds against the new kernel needs a newer driver branch
(manual upgrade below) before the reboot. Unattended runs leave their trace in
`/var/log/unattended-upgrades/` and `/var/log/dpkg.log`.

**Why a blacklist and not `apt-mark hold`.** A hold also blocks the deliberate manual upgrade and
has to be lifted and re-set every time. The blacklist stops only the unattended path — the one
that caused 2026-12-04.

**Manual upgrade (planned window).**

1. See what is pending: `apt list --upgradable 2>/dev/null | grep -iE 'nvidia|cuda-drivers'`
2. Dry run: `sudo apt-get -s install --only-upgrade 'nvidia-*' 'libnvidia-*' 'xserver-xorg-video-nvidia-*'`
   (`--only-upgrade` restricts the globs to installed packages, so no other driver series is
   pulled in). Add `'cuda-drivers*'` only when the NVIDIA CUDA repo is configured
   (`apt-cache policy cuda-drivers` shows a candidate): without it the glob matches no package
   at all and apt-get aborts the whole command with "Unable to locate package".
3. `sudo systemctl stop llama-server`, then the same command without `-s`.
4. `sh check-after-upgrade.sh` passes: all packages `ii`, `dkms status` lists the new version
   for every kernel, AND `/boot/initrd.img-<kernel>` exists (a missing initrd means a kernel
   panic at boot).
5. Reboot. Afterwards `nvidia-smi` works, `systemctl status llama-server` is active and
   `curl -fsS http://gpu-server.local:8081/health` answers.
