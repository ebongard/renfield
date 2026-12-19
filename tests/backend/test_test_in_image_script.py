"""``bin/test-in-image.sh`` + ``bin/lib/run-suite-in-image.sh`` -- the backend
suite inside the image that ships (#1788).

The dev container on the build box was seven months behind the shipped image
(FastAPI 0.136 vs 0.168); a green run there proved the code against the wrong
packages. These tests pin what makes the in-image run trustworthy and safe:

- the laptop half refuses bad input before any ssh, never pulls an image, and
  hands pytest arguments over word for word;
- the box half gives the throwaway container exactly the environment compose
  supplied (container env MINUS image env), never ``--volumes-from``, a
  database of its own, refuses an image that drifts from the tree's lock, and
  removes container, env file (0600) and tree copy on every exit.

Both halves run for real against stubs for ``ssh``/``rsync``/``docker``.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

_REPO = Path(__file__).resolve().parents[2]
_LAPTOP = _REPO / "bin" / "test-in-image.sh"
_BOX = _REPO / "bin" / "lib" / "run-suite-in-image.sh"


def _bash() -> None:
    if shutil.which("bash") is None:  # pragma: no cover - environment guard
        pytest.skip("bash not available")


# =============================================================================
# The laptop half
# =============================================================================

_SSH_STUB = r"""#!/bin/bash
cat >/dev/null
printf 'ssh %s\n' "$*" >> "$STUB_LOG"
case "$*" in
  *"image inspect"*) exit "${STUB_IMAGE_RC:-0}" ;;
  *run-suite-in-image.sh*) exit "${STUB_REMOTE_RC:-0}" ;;
esac
exit 0
"""


@pytest.fixture
def laptop(tmp_path):
    _bash()
    assert _LAPTOP.is_file(), f"incomplete copy: {_LAPTOP} is missing (rsync bin/ too)"
    stub_dir = tmp_path / "stub"
    stub_dir.mkdir()
    (stub_dir / "ssh").write_text(_SSH_STUB)
    (stub_dir / "rsync").write_text("#!/bin/bash\nprintf 'rsync %s\\n' \"$*\" >> \"$STUB_LOG\"\nexit 0\n")
    for stub in stub_dir.iterdir():
        stub.chmod(0o755)
    log = tmp_path / "calls.log"

    def _run(*args, build_host="stub@build", **stub_env):
        log.write_text("")
        env = {k: v for k, v in os.environ.items() if k != "RENFIELD_BUILD_HOST"}
        env["PATH"] = f"{stub_dir}{os.pathsep}{env.get('PATH', '')}"
        if build_host:
            env["RENFIELD_BUILD_HOST"] = build_host
        env["STUB_LOG"] = str(log)
        env.update({k: str(v) for k, v in stub_env.items()})
        proc = subprocess.run(["bash", str(_LAPTOP), *args], capture_output=True, text=True,
                              env=env, timeout=60, stdin=subprocess.DEVNULL)
        return proc, log.read_text().splitlines()

    return _run


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_help_needs_no_build_host(laptop, flag):
    proc, calls = laptop(flag, build_host=None)
    assert proc.returncode == 0, proc.stderr
    assert "Usage:" in proc.stdout
    assert "Exit code:" in proc.stdout  # the whole header
    assert "set -euo" not in proc.stdout
    assert calls == []


def test_without_build_host_it_refuses_before_any_step(laptop):
    proc, calls = laptop("--image", "img:1", build_host=None)
    assert proc.returncode != 0
    assert "set RENFIELD_BUILD_HOST" in proc.stderr
    assert calls == []


def test_without_image_it_refuses(laptop):
    proc, calls = laptop()
    assert proc.returncode == 2
    assert "--image is required" in proc.stderr
    assert calls == []


@pytest.mark.parametrize("suffix", ["Upper", "x_prod", "live1", "_lead", "a-b", "a" * 41, "ä"])
def test_a_bad_suffix_is_refused_before_any_ssh(laptop, suffix):
    proc, calls = laptop("--image", "img:1", "--suffix", suffix)
    assert proc.returncode == 2
    assert "REFUSED" in proc.stderr
    assert calls == []


@pytest.mark.parametrize(("flag", "value"), [("--workers", "0"), ("--workers", "17"), ("--workers", "x"),
                                             ("--image", "img;rm -rf /"), ("--image", "-x")])
def test_bad_values_are_refused(laptop, flag, value):
    args = ["--image", "img:1", flag, value] if flag != "--image" else [flag, value]
    proc, calls = laptop(*args)
    assert proc.returncode == 2
    assert calls == []


def test_an_image_that_is_not_on_the_box_is_not_pulled(laptop):
    proc, calls = laptop("--image", "img:1", "--suffix", "s1", STUB_IMAGE_RC=1)
    assert proc.returncode == 2
    assert "is not on stub@build" in proc.stderr
    assert not any(c.startswith("rsync") for c in calls)
    assert not any("run-suite-in-image.sh" in c for c in calls)
    assert not any("pull" in c for c in calls)


def test_the_run_copies_the_tree_and_hands_the_arguments_over_word_for_word(laptop):
    proc, calls = laptop("--image", "reg.example/r/backend:t1", "--suffix", "s1", "--workers", "4",
                         "--", "/work/tests/backend/test_a.py", "-k", "a and not b")
    assert proc.returncode == 0, proc.stderr
    rsync = [c for c in calls if c.startswith("rsync")]
    assert len(rsync) == 1
    for part in ("src/backend", "tests", "bin", "config", "k8s", "stub@build:/tmp/renfield-imgtest-s1/",
                 "--exclude=/src/backend/satellite/", "--exclude=/src/backend/wakeword-models/"):
        assert part in rsync[0]
    remote = [c for c in calls if "run-suite-in-image.sh" in c]
    assert remote == [
        "ssh stub@build bash /tmp/renfield-imgtest-s1/bin/lib/run-suite-in-image.sh reg.example/r/backend:t1 s1 '4' 0 "
        "-- /work/tests/backend/test_a.py -k a\\ and\\ not\\ b"
    ]


def test_defaults_full_suite_own_suffix_and_drift_flag(laptop):
    proc, calls = laptop("--image", "img:1", "--allow-drift")
    assert proc.returncode == 0, proc.stderr
    remote = next(c for c in calls if "run-suite-in-image.sh" in c)
    assert " img:1 imgtest_" in remote
    assert remote.endswith("'' 1 -- /work/tests/backend -q")


@pytest.mark.parametrize("rc", [0, 1, 3])
def test_the_remote_exit_code_is_the_scripts(laptop, rc):
    proc, _ = laptop("--image", "img:1", "--suffix", "s1", STUB_REMOTE_RC=rc)
    assert proc.returncode == rc


def test_dry_run_runs_nothing(laptop):
    proc, calls = laptop("--image", "img:1", "--suffix", "s1", "--dry-run")
    assert proc.returncode == 0, proc.stderr
    assert calls == []
    assert "[dry-run] ssh stub@build: bash /tmp/renfield-imgtest-s1/bin/lib/run-suite-in-image.sh" in proc.stdout


# =============================================================================
# The box half
# =============================================================================

_DOCKER_STUB = r"""#!/bin/bash
# One log line per call: the suite's inner script spans several lines.
all="$*"
printf 'docker %s\n' "${all//$'\n'/ }" >> "$STUB_LOG"
case "$*" in
  "inspect --format {{.Image}} "*)
    [[ -n "${STUB_NO_DEV:-}" ]] && exit 1
    echo "sha256:devimage"; exit 0 ;;
  "inspect --format {{range .Config.Env}}"*)
    printf 'PATH=/old/bin\nPYTHON_VERSION=3.11.1\n'
    [[ -z "${STUB_NO_DBURL:-}" ]] && printf 'DATABASE_URL=postgresql://app:%s%s\n' PW '@postgres:5432/renfield'
    printf 'REDIS_URL=redis://redis:6379\nLANG=C.UTF-8\n'
    exit 0 ;;
  "image inspect --format {{range .Config.Env}}"*)
    printf 'PATH=/old/bin\nPYTHON_VERSION=3.11.1\nLANG=C.UTF-8\n'; exit 0 ;;
  "inspect --format {{range .Mounts}}"*)
    # The dev container's mounts: secrets and caches must come through,
    # the box checkout, the dev tests and the data volumes must not.
    printf '%s\n' \
      "bind||/opt/box/secrets/secret_key|/run/secrets/secret_key" \
      "bind||/opt/box/secrets/postgres_password|/run/secrets/postgres_password" \
      "volume|box_huggingface_cache|/var/lib/docker/volumes/box_huggingface_cache/_data|/root/.cache/huggingface" \
      "volume|box_whisper_models|/var/lib/docker/volumes/box_whisper_models/_data|/root/.cache/whisper" \
      "bind||/opt/box/src/backend|/app" \
      "bind||/opt/box/tests|/tests" \
      "volume|box_rag_uploads|/var/lib/docker/volumes/box_rag_uploads/_data|/app/data/uploads" \
      "bind||/opt/box/config/mcp_servers.yaml|/app/config/mcp_servers.yaml"
    exit 0 ;;
  "inspect --format {{range \$k, \$v := .NetworkSettings.Networks}}"*)
    [[ -n "${STUB_NO_NET:-}" ]] && exit 0
    echo "renfield_renfield-network"; exit 0 ;;
  *"dependency_lock.py check /work/src/backend/constraints.lock.txt"*)
    printf '%b' "${STUB_LOCK_OUT-RENFIELD_LOCK_CHECK result=parity moved=0 unlocked=0\n}"
    exit "${STUB_LOCK_RC:-0}" ;;
  "run --rm --name "*)
    # The suite run. Record the env file as the container would see it.
    prev=""
    for a in "$@"; do
      if [[ "$prev" == "--env-file" ]]; then
        printf 'envfile-mode %s\n' "$(ls -l "$a" | cut -c1-10)" >> "$STUB_LOG"
        printf 'envfile-path %s\n' "$a" >> "$STUB_LOG"
        sed 's/^/envfile-line /' "$a" >> "$STUB_LOG"
      fi
      [[ "$prev" == "-c" && -n "${STUB_INNER_FILE:-}" ]] && printf '%s' "$a" > "$STUB_INNER_FILE"
      prev="$a"
    done
    echo "suite-started" >> "$STUB_LOG"
    # A suite that is still running when a signal arrives.
    [[ -n "${STUB_SUITE_SLEEP:-}" ]] && exec sleep "$STUB_SUITE_SLEEP"
    exit "${STUB_SUITE_RC:-0}" ;;
esac
exit 0
"""


@pytest.fixture
def box(tmp_path):
    _bash()
    assert _BOX.is_file(), f"incomplete copy: {_BOX} is missing (rsync bin/ too)"
    stub_dir = tmp_path / "stub"
    stub_dir.mkdir()
    (stub_dir / "docker").write_text(_DOCKER_STUB)
    (stub_dir / "docker").chmod(0o755)
    log = tmp_path / "docker.log"

    def _run(*pytest_args, suffix="s1", workers="4", allow_drift="0", tree_name=None, **stub_env):
        tree = tmp_path / (tree_name or f"renfield-imgtest-{suffix}")
        (tree / "bin" / "lib").mkdir(parents=True, exist_ok=True)
        shutil.copy2(_BOX, tree / "bin" / "lib" / "run-suite-in-image.sh")
        log.write_text("")
        env = dict(os.environ)
        env["PATH"] = f"{stub_dir}{os.pathsep}{env.get('PATH', '')}"
        env["STUB_LOG"] = str(log)
        env["TMPDIR"] = str(tmp_path)
        env.update({k: str(v) for k, v in stub_env.items()})
        proc = subprocess.run(
            ["bash", str(tree / "bin" / "lib" / "run-suite-in-image.sh"), "img:1", suffix, workers, allow_drift,
             "--", *pytest_args],
            capture_output=True, text=True, env=env, timeout=60, stdin=subprocess.DEVNULL,
        )
        return proc, log.read_text().splitlines(), tree

    return _run


def _suite_call(calls: list[str]) -> str | None:
    return next((c for c in calls if c.startswith("docker run --rm --name ")), None)


def test_the_suite_container_is_built_from_the_dev_stack_without_volumes_from(box):
    proc, calls, _ = box("/work/tests/backend", "-q")
    assert proc.returncode == 0, proc.stderr
    run = _suite_call(calls)
    assert run is not None, calls
    for part in ("--name renfield-imgtest-s1", "--network renfield_renfield-network", "--env-file ",
                 "-e RENFIELD_TEST_DB_SUFFIX=s1", "-e RENFIELD_TEST_WORKERS=4", "-e PYTHONDONTWRITEBYTECODE=1",
                 "--entrypoint sh img:1 -c", "/work/tests/backend -q"):
        assert part in run, part
    assert "--volumes-from" not in run
    # Test tools under the image's own frozen set, then the moved-package check.
    assert "freeze --source imgtest > /tmp/image.lock" in run
    assert "--constraint /tmp/image.lock" in run
    assert "check /tmp/image.lock --allow-unlocked" in run
    assert "exec sh /work/bin/run-backend-tests.sh /work" in run


def test_without_workers_no_worker_variable(box):
    proc, calls, _ = box(workers="")
    assert proc.returncode == 0, proc.stderr
    assert "RENFIELD_TEST_WORKERS" not in _suite_call(calls)


def test_the_env_file_is_container_env_minus_image_env_and_private(box):
    proc, calls, _ = box()
    assert proc.returncode == 0, proc.stderr
    lines = sorted(c[len("envfile-line "):] for c in calls if c.startswith("envfile-line "))
    # The URL is split so the pre-push secret scanner does not read the stub password as a credential.
    assert lines == ["DATABASE_URL=postgresql://app:" + "PW@postgres:5432/renfield", "REDIS_URL=redis://redis:6379"]
    assert "envfile-mode -rw-------" in calls
    # Never printed.
    assert "PW@postgres" not in proc.stdout + proc.stderr


@pytest.mark.parametrize("rc", [0, 1, 5])
def test_the_suites_exit_code_is_propagated_and_everything_is_removed(box, rc):
    proc, calls, tree = box(STUB_SUITE_RC=rc)
    assert proc.returncode == rc
    env_file = next(c for c in calls if c.startswith("envfile-path ")).split(" ", 1)[1]
    assert not Path(env_file).exists(), "the env file must be removed on every exit"
    assert not tree.exists(), "the tree copy must be removed on every exit"
    assert "docker rm -f renfield-imgtest-s1" in calls


def test_drift_without_allow_drift_refuses_before_the_suite(box):
    proc, calls, tree = box(STUB_LOCK_OUT="MOVED fastapi 1 -> 2\nRENFIELD_LOCK_CHECK result=drift moved=1 unlocked=0\n",
                            STUB_LOCK_RC=1)
    assert proc.returncode == 3
    assert _suite_call(calls) is None
    assert "does not run the set of constraints.lock.txt" in proc.stderr
    assert not tree.exists()


def test_drift_with_allow_drift_runs(box):
    """Control of the test above: the refresh tests a new set on purpose."""
    proc, calls, _ = box(allow_drift="1",
                         STUB_LOCK_OUT="RENFIELD_LOCK_CHECK result=drift moved=1 unlocked=0\n", STUB_LOCK_RC=1)
    assert proc.returncode == 0, proc.stderr
    assert _suite_call(calls) is not None
    assert "drift ALLOWED" in proc.stdout


@pytest.mark.parametrize(("out", "rc"), [("", 125), ("RENFIELD_LOCK_CHECK result=error moved=0 unlocked=0\n", 2),
                                         ("RENFIELD_LOCK_CHECK result=parity moved=0 unlocked=0\n", 1)])
def test_no_usable_lock_answer_refuses_even_with_allow_drift(box, out, rc):
    proc, calls, _ = box(allow_drift="1", STUB_LOCK_OUT=out, STUB_LOCK_RC=rc)
    assert proc.returncode == 3
    assert _suite_call(calls) is None


def test_without_the_dev_container_nothing_runs(box):
    proc, calls, _ = box(STUB_NO_DEV="1")
    assert proc.returncode == 2
    assert "dev container" in proc.stderr
    assert _suite_call(calls) is None


def test_it_refuses_a_tree_that_is_not_a_renfield_imgtest_copy(box):
    """The cleanup removes the tree -- it must never be pointed at another directory."""
    proc, calls, tree = box(tree_name="some-checkout")
    assert proc.returncode == 2
    assert calls == []
    assert tree.exists()


def test_a_bad_suffix_is_refused_on_the_box_too(box):
    proc, calls, _ = box(suffix="x_prod")
    assert proc.returncode == 2
    assert calls == []


def test_exactly_the_secret_files_and_model_caches_come_through_read_only(box):
    proc, calls, _ = box()
    assert proc.returncode == 0, proc.stderr
    run = _suite_call(calls)
    for mount in ("-v /opt/box/secrets/secret_key:/run/secrets/secret_key:ro",
                  "-v /opt/box/secrets/postgres_password:/run/secrets/postgres_password:ro",
                  "-v box_huggingface_cache:/root/.cache/huggingface:ro",
                  "-v box_whisper_models:/root/.cache/whisper:ro"):
        assert mount in run, mount
    assert "mounts:   4 read-only" in proc.stdout


def test_the_box_checkout_dev_tests_and_data_volumes_stay_out(box):
    """Negative control of the test above: the same mount list also carries
    what --volumes-from would bring -- none of it may reach the container."""
    proc, calls, _ = box()
    assert proc.returncode == 0, proc.stderr
    run = _suite_call(calls)
    for forbidden in ("/opt/box/src/backend", "/opt/box/tests", "box_rag_uploads", "mcp_servers.yaml", ":/app "):
        assert forbidden not in run, forbidden


# =============================================================================
# Edge cases of both halves (tester, #1788)
# =============================================================================


def test_without_a_database_url_nothing_runs_and_the_env_file_is_gone(box):
    """A dev container without DATABASE_URL would let the suite fall back to
    whatever the image defaults to -- refuse instead."""
    proc, calls, tree = box(STUB_NO_DBURL="1")
    assert proc.returncode == 2
    assert "supplies no DATABASE_URL" in proc.stderr
    assert _suite_call(calls) is None
    assert not tree.exists()
    assert not list(tree.parent.glob("renfield-imgtest-env.*")), "the env file must be removed on a refusal too"


def test_with_a_database_url_the_same_call_runs(box):
    """Control of the test above: the only difference is the variable."""
    proc, calls, _ = box()
    assert proc.returncode == 0, proc.stderr
    assert _suite_call(calls) is not None


def test_a_dev_container_on_no_network_runs_nothing(box):
    proc, calls, tree = box(STUB_NO_NET="1")
    assert proc.returncode == 2
    assert "is on no network" in proc.stderr
    assert _suite_call(calls) is None
    assert not tree.exists()


@pytest.mark.parametrize(("signum", "code"), [(15, 143), (2, 130), (1, 129)])
def test_a_signal_during_the_suite_removes_container_env_file_and_tree(tmp_path, box, signum, code):
    """An interrupted in-image run must not leave the throwaway container
    running against the database, nor the secrets file on the box."""
    import time

    # Build the tree and stubs through the fixture once (a fast refusal), then
    # start the real run by hand so it can be signalled mid-suite.
    box(STUB_NO_DEV="1")
    tree = tmp_path / "renfield-imgtest-s1"
    (tree / "bin" / "lib").mkdir(parents=True, exist_ok=True)
    shutil.copy2(_BOX, tree / "bin" / "lib" / "run-suite-in-image.sh")
    log = tmp_path / "docker.log"
    log.write_text("")
    env = dict(os.environ)
    env["PATH"] = f"{tmp_path / 'stub'}{os.pathsep}{env.get('PATH', '')}"
    env.update(STUB_LOG=str(log), TMPDIR=str(tmp_path), STUB_SUITE_SLEEP="30")
    proc = subprocess.Popen(
        ["bash", str(tree / "bin" / "lib" / "run-suite-in-image.sh"), "img:1", "s1", "4", "0", "--"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, stdin=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 20
        while "suite-started" not in log.read_text():
            assert proc.poll() is None, proc.communicate()
            assert time.monotonic() < deadline, "the suite never started"
            time.sleep(0.05)
        started = time.monotonic()
        proc.send_signal(signum)
        proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:  # pragma: no cover - only on a hung script
            proc.kill()
            proc.communicate()
    assert proc.returncode == code
    assert time.monotonic() - started < 10, "the trap waited for the suite instead of stopping it"
    calls = log.read_text().splitlines()
    assert "docker rm -f renfield-imgtest-s1" in calls
    env_file = next(c for c in calls if c.startswith("envfile-path ")).split(" ", 1)[1]
    assert not Path(env_file).exists()
    assert not tree.exists()


# --- the inner script of the suite container, executed for real ------------------

_FAKE_PYTHON = r"""#!/bin/sh
# Stands in for the image's interpreter: dependency_lock.py freeze / check.
printf 'python %s\n' "$*" >> "$STUB_LOG"
case "$*" in
  *" freeze "*) echo "a==1"; exit 0 ;;
  *" check "*) exit "${STUB_CHECK_RC:-0}" ;;
esac
exit 0
"""


@pytest.fixture
def inner(tmp_path, box):
    """The exact ``sh -c`` text the box half hands the container, run under
    sh with /work pointing at a scratch tree and python/pip/the test script
    replaced by recorders."""
    inner_file = tmp_path / "inner.sh"
    proc, _, _ = box(STUB_INNER_FILE=str(inner_file))
    assert proc.returncode == 0, proc.stderr
    work = tmp_path / "work"
    (work / "src" / "backend").mkdir(parents=True)
    (work / "bin").mkdir()
    (work / "src" / "backend" / "requirements-test.txt").write_text(
        "-r requirements.txt\n  -r other.txt\npytest>=8\npytest-xdist\n")
    (work / "bin" / "run-backend-tests.sh").write_text('printf "suite %s\\n" "$*" >> "$STUB_LOG"\nexit 7\n')
    fakes = tmp_path / "fakes"
    fakes.mkdir()
    (fakes / "python").write_text(_FAKE_PYTHON)
    (fakes / "pip").write_text(
        "#!/bin/sh\nprintf 'pip %s\\n' \"$*\" >> \"$STUB_LOG\"\nexit \"${STUB_PIP_RC:-0}\"\n")
    for fake in fakes.iterdir():
        fake.chmod(0o755)
    # /tmp inside the script is the container's; a private one here.
    private_tmp = tmp_path / "ctmp"
    private_tmp.mkdir()
    # /tmp first: the scratch paths live under /tmp themselves.
    script = inner_file.read_text().replace("/tmp/", f"{private_tmp}/").replace("/work", str(work))
    log = tmp_path / "inner.log"

    def _run(*args, **stub_env):
        log.write_text("")
        env = dict(os.environ)
        env["PATH"] = f"{fakes}{os.pathsep}{env.get('PATH', '')}"
        env["STUB_LOG"] = str(log)
        env.update({k: str(v) for k, v in stub_env.items()})
        proc = subprocess.run(["sh", "-c", script, "sh", *args], capture_output=True, text=True,
                              env=env, timeout=30, stdin=subprocess.DEVNULL)
        stripped = private_tmp / "requirements-test.txt"
        seen = stripped.read_text() if stripped.exists() else ""
        return proc, log.read_text().splitlines(), seen, private_tmp

    return _run


def test_inner_installs_the_test_tools_under_the_images_own_set_then_runs_the_suite(inner):
    proc, calls, reqs, ctmp = inner("/work/tests/backend/test_x.py", "-k", "a b")
    # The suite's exit code is the container's (exec).
    assert proc.returncode == 7, proc.stderr
    assert calls[0].startswith("python ") and " freeze --source imgtest" in calls[0]
    assert (ctmp / "image.lock").read_text() == "a==1\n"
    pip = next(c for c in calls if c.startswith("pip "))
    assert f"--constraint {ctmp}/image.lock" in pip
    assert f"-r {ctmp}/requirements-test.txt" in pip
    # The -r includes are stripped (the runtime set is the image's, not re-resolved).
    assert reqs == "pytest>=8\npytest-xdist\n"
    check = next(c for c in calls if " check " in c)
    assert f"check {ctmp}/image.lock --allow-unlocked" in check
    assert calls.index(pip) < calls.index(check)
    suite = [c for c in calls if c.startswith("suite ")]
    assert len(suite) == 1, calls
    assert suite[0].startswith("suite /") and suite[0].endswith(" /work/tests/backend/test_x.py -k a b")


def test_inner_refuses_to_test_a_set_the_install_moved(inner):
    """Negative control of the run above: the same script, the post-install
    check reports a moved runtime package -> exit 3, the suite never starts."""
    proc, calls, _, _ = inner(STUB_CHECK_RC=1)
    assert proc.returncode == 3
    assert "moved a runtime package" in proc.stderr
    assert not any(c.startswith("suite ") for c in calls)


def test_inner_stops_when_the_install_fails(inner):
    proc, calls, _, _ = inner(STUB_PIP_RC=1)
    assert proc.returncode == 1
    assert not any(" check " in c for c in calls)
    assert not any(c.startswith("suite ") for c in calls)


def test_a_failed_copy_of_the_tree_removes_the_remote_copy_and_runs_nothing(laptop, tmp_path):
    stub = tmp_path / "stub" / "rsync"
    stub.write_text("#!/bin/bash\nprintf 'rsync %s\\n' \"$*\" >> \"$STUB_LOG\"\nexit 23\n")
    proc, calls = laptop("--image", "img:1", "--suffix", "s1")
    assert proc.returncode == 2
    assert "copying the tree to stub@build failed" in proc.stderr
    assert not any("run-suite-in-image.sh" in c for c in calls)
    assert calls[-1] == "ssh stub@build rm -rf /tmp/renfield-imgtest-s1"


@pytest.mark.parametrize("flag", ["--image", "--suffix", "--workers"])
def test_an_option_without_its_value_is_refused(laptop, flag):
    """`--suffix --dry-run` must not take the next flag as the value."""
    args = ["--image", "img:1", flag, "--dry-run"] if flag != "--image" else [flag, "--dry-run"]
    proc, calls = laptop(*args)
    assert proc.returncode == 2
    assert "needs a value" in proc.stderr
    assert calls == []
