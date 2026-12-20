"""The release scripts' help is reachable without ``RENFIELD_REGISTRY`` (#1399).

``bin/deploy-production.sh`` and ``bin/release-voice-server.sh`` both need the
registry -- but they enforced it BEFORE parsing their arguments, so ``--help``
died on the very variable it was supposed to explain.

Both directions are checked: the help works with the variable unset, AND a
real invocation still refuses without it (moving the check must not drop it).
The refusal happens before any ssh/kubectl/git step, so no stubs are needed;
``PATH`` is pinned to the system directories anyway so a regression that
reaches a network tool fails on a missing binary instead of touching anything.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

_REPO = Path(__file__).resolve().parents[2]
_DEPLOY = _REPO / "bin" / "deploy-production.sh"
_VOICE = _REPO / "bin" / "release-voice-server.sh"


_REQUIRED = ("RENFIELD_REGISTRY", "RENFIELD_BUILD_HOST")


def _run(script: Path, *args: str, **set_env: str) -> subprocess.CompletedProcess:
    if shutil.which("bash") is None:  # pragma: no cover - environment guard
        pytest.skip("bash not available")
    assert script.is_file(), f"incomplete copy: {script} is missing (rsync bin/ too)"
    env = {k: v for k, v in os.environ.items() if k not in _REQUIRED}
    env.update(set_env)
    env["PATH"] = "/usr/bin:/bin"
    return subprocess.run(
        ["bash", str(script), *args],
        capture_output=True, text=True, env=env, timeout=30,
        stdin=subprocess.DEVNULL,
    )


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_deploy_help_without_registry(flag):
    proc = _run(_DEPLOY, flag)
    assert proc.returncode == 0, proc.stderr
    assert "Usage:" in proc.stdout
    assert "RENFIELD_REGISTRY" not in proc.stderr


def test_deploy_without_registry_still_refuses():
    proc = _run(_DEPLOY, "--backend-tag", "x", "--skip-frontend", "--dry-run")
    assert proc.returncode != 0
    assert "set RENFIELD_REGISTRY" in proc.stderr
    # Refused before the first step, not somewhere inside the run.
    assert "=== preflight" not in proc.stdout


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_voice_release_help_without_registry(flag):
    proc = _run(_VOICE, flag)
    assert proc.returncode == 0, proc.stderr
    assert "Usage:" in proc.stdout
    # The whole header, down to the digest-pin line, not a truncated slice.
    assert "voice-server@sha256" in proc.stdout
    assert "RENFIELD_REGISTRY" not in proc.stderr


def test_voice_release_usage_without_tag_needs_no_registry():
    proc = _run(_VOICE)
    assert proc.returncode == 2
    assert "Usage:" in proc.stdout
    assert "set RENFIELD_REGISTRY" not in proc.stderr


@pytest.mark.parametrize("args", [
    ("v0.4.0", "--help"),
    ("v0.4.0", "--dry-run", "-h"),
])
def test_voice_release_help_in_any_position_starts_nothing(args):
    """`vX --help` used to start a REAL release; help must win wherever it stands."""
    proc = _run(_VOICE, *args)
    assert proc.returncode == 0, proc.stderr
    assert "Usage:" in proc.stdout
    assert "=== guardrails" not in proc.stdout
    assert "RENFIELD_REGISTRY" not in proc.stderr


@pytest.mark.parametrize("args", [
    ("v0.4.0", "--dryrun"),
    ("v0.4.0", "--dry-run", "extra"),
    ("--dry-run", "v0.4.0"),
])
def test_voice_release_rejects_unknown_arguments(args):
    proc = _run(_VOICE, *args)
    assert proc.returncode == 2
    assert "usage:" in proc.stderr
    assert "=== guardrails" not in proc.stdout


@pytest.mark.parametrize("args", [
    ("--backend-tag", "x", "--skip-frontend", "--help"),
    ("--skip-frontend", "--help", "--backend-tag", "x"),
])
def test_deploy_help_in_any_position_starts_nothing(args):
    proc = _run(_DEPLOY, *args)
    assert proc.returncode == 0, proc.stderr
    assert "Usage:" in proc.stdout
    assert "=== preflight" not in proc.stdout


@pytest.mark.parametrize(("args", "reason"), [
    (("--backend-tag", "--help", "--skip-frontend"), "--backend-tag needs a value"),
    (("--skip-frontend", "--backend-tag"), "--backend-tag needs a value"),
    (("--backend-tag", "x", "--skip-frontend", "--bogus"), "unknown arg: --bogus"),
])
def test_deploy_rejects_a_flag_as_value_and_unknown_arguments(args, reason):
    """`--backend-tag --help` must not take "--help" as the tag and deploy it."""
    proc = _run(_DEPLOY, *args)
    assert proc.returncode == 2
    assert reason in proc.stderr
    assert "=== preflight" not in proc.stdout


def test_voice_release_without_registry_still_refuses():
    proc = _run(_VOICE, "v9.9.9", "--dry-run")
    assert proc.returncode != 0
    assert "set RENFIELD_REGISTRY" in proc.stderr
    assert "=== guardrails" not in proc.stdout


# --- the build host is required the same way (no real host in the repo) ------

_AUDIT = _REPO / "bin" / "pip-audit.sh"
_COMPOSE = _REPO / "bin" / "update-compose-instance.sh"
# #1788: the suite in the built image, and the lock refresh.
_IN_IMAGE = _REPO / "bin" / "test-in-image.sh"
_REFRESH = _REPO / "bin" / "refresh-backend-lock.sh"
_REG = {"RENFIELD_REGISTRY": "stub.example/renfield"}


@pytest.mark.parametrize(("script", "args"), [
    (_DEPLOY, ("--backend-tag", "x", "--skip-frontend", "--dry-run")),
    (_VOICE, ("v0.0.0", "--dry-run")),
    (_AUDIT, ()),
    (_COMPOSE, ("--target", "t", "--dir", "/d", "--backend-tag", "x", "--dry-run")),
    (_IN_IMAGE, ("--image", "img:1", "--dry-run")),
    (_REFRESH, ("--dry-run",)),
])
def test_without_build_host_the_script_refuses_before_any_step(script, args):
    proc = _run(script, *args, **_REG)
    assert proc.returncode != 0
    assert "set RENFIELD_BUILD_HOST" in proc.stderr
    assert "=== " not in proc.stdout and "[dry-run]" not in proc.stdout


@pytest.mark.parametrize("script", [_DEPLOY, _VOICE, _COMPOSE, _IN_IMAGE, _REFRESH])
def test_help_needs_no_build_host(script):
    proc = _run(script, "--help")
    assert proc.returncode == 0, proc.stderr
    assert "RENFIELD_BUILD_HOST" not in proc.stderr


@pytest.mark.parametrize("script", [_DEPLOY, _VOICE, _AUDIT, _COMPOSE, _IN_IMAGE, _REFRESH])
def test_no_script_carries_a_default_host(script):
    """A default would put the real login and address back into the repo."""
    text = script.read_text(encoding="utf-8")
    assert "RENFIELD_BUILD_HOST:-" not in text
    assert "RENFIELD_REGISTRY:-" not in text


def test_with_build_host_the_refusal_is_gone():
    """Negative control: the same call with the variable set gets past the check."""
    proc = _run(_DEPLOY, "--backend-tag", "x", "--skip-frontend", "--dry-run",
                RENFIELD_BUILD_HOST="stub@build", **_REG)
    assert "set RENFIELD_BUILD_HOST" not in proc.stderr


# --- pip-audit audits the image without changing it (#1788) ------------------
#
# `pip install pip-audit` into the image's own environment lets pip-audit's
# dependency floors upgrade packages (e.g. requests) before the audit, so the
# gate would pass a set the lock refresh never freezes. The script's in-image
# commands are captured from a stub ssh and EXECUTED against a fake image: a
# `python` that answers the site-packages question and builds a fake venv, and
# the image's own `pip` / `pip-audit`, which only log. Any call of the image's
# pip is the bug.

_FAKE_SITE = "/opt/venv/lib/python3.11/site-packages"

_CAPTURING_SSH = r"""#!/bin/sh
printf '%s\n' "$*" > "$STUB_DIR/ssh.args"
cat > "$STUB_DIR/ssh.stdin"
exit "${STUB_SSH_RC:-0}"
"""

_FAKE_PYTHON = r"""#!/bin/sh
case "$1" in
  -c) echo "$FAKE_SITE" ;;
  -m) [ "$2" = venv ] || { echo "IMAGE python $*" >> "$STUB_LOG"; exit 1; }
      mkdir -p "$3/bin"
      for t in pip pip-audit; do
        printf '#!/bin/sh\necho "TOOL %s $*" >> "$STUB_LOG"\n' "$t" > "$3/bin/$t"
        chmod +x "$3/bin/$t"
      done ;;
  *) echo "IMAGE python $*" >> "$STUB_LOG"; exit 1 ;;
esac
"""

_IMAGE_TOOL = '#!/bin/sh\necho "IMAGE $(basename "$0") $*" >> "$STUB_LOG"\n'


def _run_audit(tmp_path: Path, rc: int = 0) -> tuple[subprocess.CompletedProcess, str, str]:
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "ssh").write_text(_CAPTURING_SSH)
    (stub / "ssh").chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in _REQUIRED}
    env.update(_REG, RENFIELD_BUILD_HOST="stub@build", STUB_DIR=str(stub),
               STUB_SSH_RC=str(rc), PATH=f"{stub}:/usr/bin:/bin")
    proc = subprocess.run(["bash", str(_AUDIT), "img:1"], capture_output=True, text=True,
                          env=env, timeout=30, stdin=subprocess.DEVNULL)
    return proc, (stub / "ssh.args").read_text(), (stub / "ssh.stdin").read_text()


def _execute_in_fake_image(tmp_path: Path, script: str) -> list[str]:
    image = tmp_path / "image"
    image.mkdir()
    (image / "python").write_text(_FAKE_PYTHON)
    for tool in ("pip", "pip-audit"):
        (image / tool).write_text(_IMAGE_TOOL)
    for f in image.iterdir():
        f.chmod(0o755)
    log = tmp_path / "image.log"
    log.write_text("")
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    env = {"PATH": f"{image}:/usr/bin:/bin", "STUB_LOG": str(log),
           "FAKE_SITE": _FAKE_SITE, "TMPDIR": str(tmp)}
    proc = subprocess.run(["sh", "-s"], input=script, capture_output=True, text=True,
                          env=env, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return log.read_text().splitlines()


def _installs_into_the_image(calls: list[str]) -> list[str]:
    return [c for c in calls if c.startswith("IMAGE pip ")]


def test_pip_audit_runs_from_its_own_venv_and_audits_the_image_by_path(tmp_path):
    proc, args, script = _run_audit(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert args.split()[0] == "stub@build"
    assert "docker run --rm -i --entrypoint sh 'img:1' -s" in args

    calls = _execute_in_fake_image(tmp_path, script)
    assert _installs_into_the_image(calls) == []
    assert not [c for c in calls if c.startswith("IMAGE")]
    assert any(c.startswith("TOOL pip install") and c.endswith(" pip-audit") for c in calls), calls
    audit = [c for c in calls if c.startswith("TOOL pip-audit")]
    assert len(audit) == 1, calls
    assert f"--path {_FAKE_SITE}" in audit[0]
    # The reviewed-accepted list still reaches the audit.
    for vuln in ("PYSEC-2025-217", "PYSEC-2026-3804", "PYSEC-2026-4298", "PYSEC-2026-1325"):
        assert f"--ignore-vuln {vuln}" in audit[0]


def test_negative_control_the_old_in_place_install_is_caught(tmp_path):
    """The detector flags the pre-fix command, so the test above can fail."""
    old = "pip install -q pip-audit && pip-audit --progress-spinner off\n"
    calls = _execute_in_fake_image(tmp_path, old)
    assert _installs_into_the_image(calls) == ["IMAGE pip install -q pip-audit"]


@pytest.mark.parametrize("rc", [0, 1])
def test_pip_audit_exit_code_is_the_audits(tmp_path, rc):
    proc, _, _ = _run_audit(tmp_path, rc=rc)
    assert proc.returncode == rc
