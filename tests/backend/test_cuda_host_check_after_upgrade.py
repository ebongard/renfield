"""``deploy/cuda-host/check-after-upgrade.sh`` catches a host that would not boot (#1717).

On 2026-10-26 a kernel update broke the DKMS build of the older NVIDIA driver;
the kernel's postinst stopped half-way, no initrd was written and the next boot
panicked. The script must report each of the three signs of that state -- a
package not fully installed, a kernel without an nvidia DKMS module, a kernel
without initrd -- and pass a healthy host.

``dpkg-query`` and ``dkms`` are replaced by stubs on ``PATH`` that print canned
output; ``/boot`` by a temporary directory (``CHECK_BOOT_DIR``).
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

_SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "cuda-host" / "check-after-upgrade.sh"

_OLD, _NEW = "6.8.0-147-generic", "6.8.0-151-generic"

_HEALTHY_DPKG = (
    "ii  linux-image-6.8.0-147-generic\n"
    "ii  linux-image-6.8.0-151-generic\n"
    "ii  nvidia-dkms-580-open\n"
    "rc  linux-image-6.8.0-142-generic\n"
)
_HEALTHY_DKMS = (
    f"nvidia/580.196.07, {_OLD}, x86_64: installed\n"
    f"nvidia/580.196.07, {_NEW}, x86_64: installed\n"
)


def _run(tmp_path: Path, *, dpkg: str = _HEALTHY_DPKG, dkms: str = _HEALTHY_DKMS,
         kernels=(_OLD, _NEW), initrds=(_OLD, _NEW), dpkg_rc: int = 0):
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    for name, out, rc in (("dpkg-query", dpkg, dpkg_rc), ("dkms", dkms, 0)):
        (tmp_path / f"{name}.out").write_text(out, encoding="utf-8")
        stub = fakebin / name
        stub.write_text(f"#!/bin/sh\ncat '{tmp_path / (name + '.out')}'\nexit {rc}\n", encoding="utf-8")
        stub.chmod(0o755)
    boot = tmp_path / "boot"
    boot.mkdir()
    for kv in kernels:
        (boot / f"vmlinuz-{kv}").write_bytes(b"k")
    for kv in initrds:
        (boot / f"initrd.img-{kv}").write_bytes(b"i")
    env = {**os.environ, "PATH": f"{fakebin}{os.pathsep}{os.environ.get('PATH', '')}",
           "CHECK_BOOT_DIR": str(boot)}
    return subprocess.run(["sh", str(_SCRIPT)], env=env, capture_output=True, text=True, timeout=30)


def test_script_exists_and_is_executable():
    assert _SCRIPT.is_file(), f"incomplete copy: {_SCRIPT} is missing (rsync deploy/ too)"
    assert os.access(_SCRIPT, os.X_OK)
    assert shutil.which("sh")


def test_healthy_host_passes(tmp_path):
    r = _run(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "FAIL" not in r.stdout
    assert _NEW in r.stdout


# --- negative controls: each sign of 2026-10-26 alone fails the check ----------


def test_half_configured_kernel_package_fails(tmp_path):
    dpkg = _HEALTHY_DPKG.replace(f"ii  linux-image-{_NEW}", f"iF  linux-image-{_NEW}") + (
        "iU  linux-image-generic\n"
    )
    r = _run(tmp_path, dpkg=dpkg)
    assert r.returncode == 1
    assert f"iF  linux-image-{_NEW}" in r.stdout
    assert "iU  linux-image-generic" in r.stdout
    # removed-but-configured packages are fine
    assert "linux-image-6.8.0-142-generic" not in r.stdout


def test_dkms_module_missing_for_newest_kernel_fails(tmp_path):
    r = _run(tmp_path, dkms=f"nvidia/575.64.03, {_OLD}, x86_64: installed\n")
    assert r.returncode == 1
    assert f"no nvidia DKMS module installed for kernel {_NEW}" in r.stdout
    assert f"kernel {_OLD}" not in r.stdout


def test_dkms_module_only_built_not_installed_fails(tmp_path):
    dkms = _HEALTHY_DKMS.replace(f"{_NEW}, x86_64: installed", f"{_NEW}, x86_64: built")
    r = _run(tmp_path, dkms=dkms)
    assert r.returncode == 1
    assert f"kernel {_NEW}" in r.stdout


def test_other_dkms_module_does_not_count_as_nvidia(tmp_path):
    dkms = f"nvidia/580.196.07, {_OLD}, x86_64: installed\nzfs/2.2.2, {_NEW}, x86_64: installed\n"
    r = _run(tmp_path, dkms=dkms)
    assert r.returncode == 1
    assert f"kernel {_NEW}" in r.stdout


def test_older_dkms_output_format_is_understood(tmp_path):
    dkms = "".join(f"nvidia, 580.196.07, {kv}, x86_64: installed\n" for kv in (_OLD, _NEW))
    r = _run(tmp_path, dkms=dkms)
    assert r.returncode == 0, r.stdout


def test_missing_initrd_for_newest_kernel_fails(tmp_path):
    r = _run(tmp_path, initrds=(_OLD,))
    assert r.returncode == 1
    assert f"initrd.img-{_NEW}" in r.stdout


def test_no_kernel_in_boot_fails(tmp_path):
    r = _run(tmp_path, kernels=(), initrds=())
    assert r.returncode == 1
    assert "no kernel found" in r.stdout


def test_dpkg_query_failure_fails(tmp_path):
    r = _run(tmp_path, dpkg="dpkg-query: error\n", dpkg_rc=2)
    assert r.returncode == 1
    assert "dpkg-query failed" in r.stdout


def test_readme_documents_the_check():
    readme = (_SCRIPT.parent / "README.md").read_text(encoding="utf-8")
    assert f"`{_SCRIPT.name}`" in readme
    for needle in ("dkms status", "initrd", "dpkg"):
        assert needle in readme
