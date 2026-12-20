#!/bin/sh
# Read-only boot-safety check for the 5090 host (gpu-server.local), to run after
# every unattended-upgrades run and before every reboot. Needs no sudo.
#
# It checks the three things that must hold TOGETHER (two of three are not
# enough, 2026-10-26):
#   1. every package is fully installed (dpkg status "ii" or "rc");
#   2. `dkms status` shows the nvidia module installed for every kernel in /boot;
#   3. every kernel in /boot has its initrd.
#
# 2026-10-26: a kernel update broke the DKMS build of the older NVIDIA driver,
# the kernel's postinst stopped half-way (dpkg "iF"), update-initramfs never
# ran, and the next boot panicked on the missing initrd. While the machine
# runs, none of this is visible.
#
# Exit 0: safe to reboot. Exit 1: at least one finding, each printed as FAIL.
# CHECK_BOOT_DIR overrides /boot (for the test).
set -u

boot_dir="${CHECK_BOOT_DIR:-/boot}"
fail=0

report() {
    echo "FAIL: $*"
    fail=1
}

# 1. Packages not fully installed (iF, iU, iH, ...).
if ! states=$(dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' 2>&1); then
    report "dpkg-query failed: $states"
else
    broken=$(printf '%s\n' "$states" | awk 'NF && substr($0, 1, 2) !~ /^(ii|rc)$/')
    if [ -n "$broken" ]; then
        report "packages not fully installed (run 'sudo dpkg --configure -a' and read the error):"
        printf '%s\n' "$broken" | sed 's/^/    /'
    fi
fi

# The kernels GRUB can boot.
kernels=$(for f in "$boot_dir"/vmlinuz-*; do
    [ -e "$f" ] && echo "${f##*/vmlinuz-}"
done | sort -V)
if [ -z "$kernels" ]; then
    report "no kernel found in $boot_dir"
fi

if ! dkms_out=$(dkms status 2>&1); then
    report "dkms status failed: $dkms_out"
    dkms_out=""
fi

for kv in $kernels; do
    # 2. "nvidia/<version>, <kernel>, <arch>: installed" (older dkms:
    #    "nvidia, <version>, <kernel>, <arch>: installed").
    if ! printf '%s\n' "$dkms_out" | grep -F ", $kv, " | grep -q '^nvidia[/,].*: installed'; then
        report "no nvidia DKMS module installed for kernel $kv"
    fi
    # 3. The initrd.
    if [ ! -s "$boot_dir/initrd.img-$kv" ]; then
        report "missing or empty $boot_dir/initrd.img-$kv (a boot into $kv panics)"
    fi
done

if [ "$fail" -eq 0 ]; then
    echo "OK: all packages installed; nvidia DKMS module and initrd present for:" $kernels
fi
exit "$fail"
