"""``bin/deploy-production.sh`` step 2a -- lock parity before the push, and
the opt-in ``--test-in-image`` suite (#1788).

A rebuild used to move ~30 packages across open lower bounds; twice that was
an outage (2026-10-04 sqlalchemy 2.1, 2026-12 FastAPI). The Dockerfile now
installs under ``constraints.lock.txt``, and step 2a proves every built image
runs exactly that set -- fail-closed, BEFORE ``docker push``.

Every case runs the real script (no ``--dry-run`` unless stated) in a scratch
copy of the repo, against stubs for ``ssh``/``kubectl``/``rsync`` and a stub
``bin/test-in-image.sh``, and checks the return code AND whether a push
happened. Stubs drain stdin (see test_deploy_migration_gate.py on SIGPIPE).
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

_REPO = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "bin" / "deploy-production.sh"
_MODULE = _REPO / "src" / "backend" / "utils" / "dependency_lock.py"

_SSH_STUB = r"""#!/bin/bash
printf 'ssh %s\n' "$*" >> "$STUB_LOG"
stdin_bytes="$(wc -c | tr -d ' ')"
case "$*" in
  *"constraints.lock.txt"*)
    printf 'lock-probe-stdin=%s\n' "$stdin_bytes" >> "$STUB_LOG"
    printf '%b' "${STUB_LOCK_OUT-RENFIELD_LOCK_CHECK result=parity moved=0 unlocked=0\n}"
    exit "${STUB_LOCK_RC:-0}" ;;
esac
exit 0
"""

_KUBECTL_STUB = r"""#!/bin/bash
cat >/dev/null
printf 'kubectl %s\n' "$*" >> "$STUB_LOG"
case "$*" in
  *version*) echo '{}' ;;
  # The smoke test greps this output; an empty answer ends the run under pipefail.
  *"alembic current"*) echo "stub_rev (head)" ;;
esac
exit 0
"""

# Records its arguments; exits with STUB_TEST_RC.
_TEST_IN_IMAGE_STUB = r"""#!/bin/bash
cat >/dev/null
printf 'test-in-image %s\n' "$*" >> "$STUB_LOG"
exit "${STUB_TEST_RC:-0}"
"""


@pytest.fixture
def deploy(tmp_path):
    if shutil.which("bash") is None:  # pragma: no cover - environment guard
        pytest.skip("bash not available")
    assert _SCRIPT.is_file() and _MODULE.is_file(), "incomplete copy (rsync bin/ and src/backend)"
    repo = tmp_path / "repo"
    (repo / "bin" / "lib").mkdir(parents=True)
    shutil.copy2(_SCRIPT, repo / "bin" / "deploy-production.sh")
    for library in (_REPO / "bin" / "lib").glob("*.sh"):
        shutil.copy2(library, repo / "bin" / "lib" / library.name)
    (repo / "src" / "backend" / "utils").mkdir(parents=True)
    shutil.copy2(_MODULE, repo / "src" / "backend" / "utils" / "dependency_lock.py")
    fake = repo / "bin" / "test-in-image.sh"
    fake.write_text(_TEST_IN_IMAGE_STUB)
    fake.chmod(0o755)

    stub_dir = tmp_path / "stub"
    stub_dir.mkdir()
    for name, body in (("ssh", _SSH_STUB), ("kubectl", _KUBECTL_STUB), ("rsync", "#!/bin/bash\nexit 0\n")):
        path = stub_dir / name
        path.write_text(body)
        path.chmod(0o755)
    log = tmp_path / "calls.log"

    def _run(*args, frontend_only=False, **stub_env):
        log.write_text("")
        env = dict(os.environ)
        env["PATH"] = f"{stub_dir}{os.pathsep}{env.get('PATH', '')}"
        env["RENFIELD_REGISTRY"] = "stub.example/renfield"
        env["RENFIELD_BUILD_HOST"] = "stub@build"
        env["RENFIELD_MANIFESTS_DIR"] = str(tmp_path / "no-manifests")
        env["STUB_LOG"] = str(log)
        env.update({k: str(v) for k, v in stub_env.items()})
        flags = (["--frontend-tag", "v0.0.0-stub", "--skip-backend"] if frontend_only
                 else ["--backend-tag", "stub-tag", "--skip-frontend", "--skip-migration-gate"])
        proc = subprocess.run(
            ["bash", str(repo / "bin" / "deploy-production.sh"), *flags, *args],
            capture_output=True, text=True, env=env, timeout=120, stdin=subprocess.DEVNULL,
        )
        calls = log.read_text().splitlines()
        return proc, calls

    return _run


def _pushed(calls: list[str]) -> bool:
    return any("docker push" in c and "backend" in c for c in calls)


def _rolled_out(calls: list[str]) -> bool:
    return any("set image" in c for c in calls)


def test_parity_pushes_and_the_probe_got_the_checker_on_stdin(deploy):
    proc, calls = deploy()
    assert proc.returncode == 0, proc.stderr
    assert _pushed(calls) and _rolled_out(calls)
    probe = [c for c in calls if c.startswith("lock-probe-stdin=")]
    assert probe == [f"lock-probe-stdin={_MODULE.stat().st_size}"], calls
    lock_call = next(c for c in calls if "constraints.lock.txt" in c)
    assert "stub.example/renfield/backend:stub-tag - check /app/constraints.lock.txt" in lock_call
    # The probe runs after the build and before the push.
    build = next(i for i, c in enumerate(calls) if "docker build" in c)
    push = next(i for i, c in enumerate(calls) if "docker push" in c)
    assert build < calls.index(lock_call) < push
    assert "OK: the image runs exactly the locked set." in proc.stdout


def test_drift_stops_before_the_push(deploy):
    proc, calls = deploy(
        STUB_LOCK_OUT="MOVED fastapi 0.168.1 -> 0.170.0\nUNLOCKED shiny==1.0\n"
                      "RENFIELD_LOCK_CHECK result=drift moved=1 unlocked=1\n",
        STUB_LOCK_RC=1,
    )
    assert proc.returncode == 1
    assert not _pushed(calls) and not _rolled_out(calls)
    assert "MOVED fastapi 0.168.1 -> 0.170.0" in proc.stdout
    assert "NOT pushed" in proc.stderr
    assert "bin/refresh-backend-lock.sh" in proc.stderr


@pytest.mark.parametrize(("out", "rc"), [
    ("", 255),  # ssh dropped: no closing line
    ("ssh: connect to host build port 22: Connection refused\n", 255),
    ("RENFIELD_LOCK_CHECK result=error moved=0 unlocked=0\n", 2),  # lock missing in the image
    ("RENFIELD_LOCK_CHECK result=parity moved=0 unlocked=0\n", 1),  # line and exit code disagree
    ("docker: Error response from daemon\n", 0),  # rc 0 without a line is no pass either
])
def test_no_usable_answer_is_a_refusal_not_a_pass(deploy, out, rc):
    proc, calls = deploy(STUB_LOCK_OUT=out, STUB_LOCK_RC=rc)
    assert proc.returncode == 1
    assert not _pushed(calls) and not _rolled_out(calls)
    assert "no usable answer" in proc.stderr


def test_dry_run_prints_the_probe_and_runs_nothing(deploy):
    proc, calls = deploy("--dry-run")
    assert proc.returncode == 0, proc.stderr
    assert not any("constraints.lock.txt" in c for c in calls if c.startswith("ssh "))
    assert "[dry-run] ssh stub@build: docker run --rm -i --entrypoint python" in proc.stdout
    assert "check /app/constraints.lock.txt" in proc.stdout


def test_a_frontend_only_deploy_checks_no_lock(deploy):
    proc, calls = deploy(frontend_only=True)
    assert proc.returncode == 0, proc.stderr
    assert not any("constraints.lock.txt" in c for c in calls)


# --- --test-in-image ------------------------------------------------------------


def test_without_the_flag_the_suite_is_skipped_and_says_so(deploy):
    proc, calls = deploy()
    assert proc.returncode == 0, proc.stderr
    assert not any(c.startswith("test-in-image") for c in calls)
    assert "in-image suite: skipped (opt-in: --test-in-image)" in proc.stdout


def test_a_green_suite_in_the_image_lets_the_push_through(deploy):
    proc, calls = deploy("--test-in-image")
    assert proc.returncode == 0, proc.stderr
    runs = [c for c in calls if c.startswith("test-in-image")]
    assert runs == ["test-in-image --image stub.example/renfield/backend:stub-tag --workers 4"]
    assert calls.index(runs[0]) < next(i for i, c in enumerate(calls) if "docker push" in c)
    assert _pushed(calls)


def test_a_red_suite_in_the_image_stops_before_the_push(deploy):
    proc, calls = deploy("--test-in-image", STUB_TEST_RC=1)
    assert proc.returncode == 1
    assert any(c.startswith("test-in-image") for c in calls)
    assert not _pushed(calls) and not _rolled_out(calls)
    assert "the suite is red" in proc.stderr


def test_drift_stops_before_the_suite_runs(deploy):
    proc, calls = deploy("--test-in-image", STUB_LOCK_OUT="RENFIELD_LOCK_CHECK result=drift moved=1 unlocked=0\n",
                         STUB_LOCK_RC=1)
    assert proc.returncode == 1
    assert not any(c.startswith("test-in-image") for c in calls)


def test_dry_run_hands_the_dry_run_on(deploy):
    proc, calls = deploy("--test-in-image", "--dry-run")
    assert proc.returncode == 0, proc.stderr
    assert "test-in-image --image stub.example/renfield/backend:stub-tag --workers 4 --dry-run" in calls


def test_the_help_lists_the_flag_and_the_whole_header():
    proc = subprocess.run(["bash", str(_SCRIPT), "--help"], capture_output=True, text=True, timeout=30,
                          stdin=subprocess.DEVNULL)
    assert proc.returncode == 0
    assert "--test-in-image" in proc.stdout
    assert "LOCK PARITY" in proc.stdout
    # The last header line, not a truncated slice.
    assert "Both also get :latest." in proc.stdout
    assert "set -euo pipefail" not in proc.stdout
