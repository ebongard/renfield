"""``bin/deploy-production.sh`` -- the pre-flight gate that puts the Alembic
head IN THE BUILT IMAGE against the running database (#1392).

On 2026-10-11 a deploy rolled out without ``--migrate``, because the PR
contained no migration; the image, however, was built from ``main``, where
``pc20260929_kg_validity`` sat. The ORM selects every column unconditionally ->
~35 min of production damage, and ``/health/ready`` reported ``healthy``
throughout.

What is checked here is not THAT there is a gate but that it BITES: every case
runs the real script without ``--dry-run`` against stubs for
``ssh``/``kubectl``/``rsync`` and checks TWO things -- the return code AND that
``kubectl set image`` never happened. A gate whose biting has not been shown is
not a gate.

For this the isolated copy on the build box needs ``bin/`` AND ``k8s/`` (the
``--migrate`` step reads ``k8s/alembic-upgrade-job.yaml``).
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
# The --migrate branch reads this manifest. If it is missing from the
# isolated copy, the script fails with code 2 and the test would otherwise
# claim the gate had refused to let it through -- a finding about the wrong
# object. Here it aborts with the true cause instead.
_MIGRATION_JOB = _REPO / "k8s" / "alembic-upgrade-job.yaml"

# The stub for the build box. Answers the gate's two queries and swallows
# everything else (docker build/push, rsync preparation, cleanup).
_SSH_STUB = r"""#!/bin/bash
args="$*"
case "$args" in
  # Step 2a, the lock parity check (#1788), pipes the checker in on stdin:
  # drain it (see the kubectl stub on SIGPIPE) and answer parity -- these tests
  # are about the migration gate; tests/backend/test_deploy_lock_gate.py has
  # the lock cases.
  *"constraints.lock.txt"*)
    cat >/dev/null
    echo "RENFIELD_LOCK_CHECK result=parity moved=0 unlocked=0"; exit 0 ;;
  *"alembic heads"*)
    if [[ "${STUB_IMG_FAIL:-0}" == 1 ]]; then
      echo "docker: error during connect"
      exit 125
    fi
    printf '%s\n' "${STUB_IMG_HEADS}"; exit 0 ;;
  *"image inspect"*) exit "${STUB_IMG_PRESENT_EXIT:-0}" ;;
  # The plugin half of the gate (#1742) asks the image which plugin chains it
  # holds. Default: the plugin loads and registers none -- these tests are
  # about the core chain; the plugin cases are further down in this file.
  *"plugin_migrations describe"*)
    printf '%s\n' "${STUB_PLUGIN_DESCRIBE:-RENFIELD_PLUGIN_DESCRIBE_OK plugins=0 chains=0}"; exit 0 ;;
  # The direction probe asks for BOTH revisions in ONE call and returns the
  # exit codes as text. `STUB_PROBE_SILENT=1` plays the case where ssh/docker
  # do not answer at all -- exactly the fail-open path from the review of
  # 2026-10-11.
  *"alembic show"*)
    if [[ "${STUB_PROBE_SILENT:-0}" == 1 ]]; then
      echo "ssh: connect to host ... port 22: Operation timed out" >&2
      exit 255
    fi
    echo "head=${STUB_SHOW_HEAD_EXIT:-0}"
    echo "db=${STUB_SHOW_EXIT:-0}"
    exit 0 ;;
esac
exit 0
"""

# The kubectl stub logs EVERY call -- the proof that the abort happens
# BEFORE the first `set image` hangs on that.
_KUBECTL_STUB = r"""#!/bin/bash
printf '%s\n' "$*" >> "$STUB_LOG"
# 🛑 MUST drain stdin -- on EVERY call, not per branch. The script pipes
# `sed <manifest> | kubectl apply -f -` under `set -o pipefail`; a reader that
# exits without reading leaves `sed` writing into a closed pipe, so `sed` dies
# of SIGPIPE and the pipeline -- and with it the script -- returns 141.
# Measured on the build box with the real 3041-byte manifest: 614 of 3000
# runs, a 20% race that made `..._with_migrate_proceeds` flaky in the full
# suite and green in isolation. Real `kubectl ... -f -` always reads stdin;
# the stub has to as well, or it invents a failure mode the tool does not
# have. Draining here rather than in the `apply` branch means a future
# `replace -f -` or `create -f -` cannot reopen the race. Calls that are not
# piped read the runner's stdin, which `_run` pins to /dev/null, so this
# never blocks.
# `wc -c` reads everything like `cat >/dev/null` did and keeps the size: the
# plugin revision probe (#1742) arrives over stdin, and a test must be able to
# tell that the script really was piped in.
stdin_bytes="$(wc -c | tr -d ' ')"
args="$*"
case "$args" in
  *"alembic current"*)
    if [[ "${STUB_DB_FAIL:-0}" == 1 ]]; then
      echo 'Error from server (NotFound): deployments.apps "backend" not found'
      exit 1
    fi
    printf '%s\n' "${STUB_DB_OUT}"; exit 0 ;;
  # The plugin revision probe: `exec -i ... python - <tables>` with the probe
  # script on stdin. BEFORE the `*version*` branch below, which the table
  # names (`alembic_version_...`) would otherwise match.
  *"exec -i "*"python - "*)
    printf 'probe-stdin=%s\n' "$stdin_bytes" >> "$STUB_LOG"
    if [[ "${STUB_PLUGIN_DB_FAIL:-0}" == 1 ]]; then
      echo 'error: unable to upgrade connection: container not found ("backend")'
      exit 1
    fi
    printf '%s\n' "${STUB_PLUGIN_DB:-}"; exit 0 ;;
  *"get cm renfield-env"*)
    # The plugins the instance names. `STUB_PLUGIN_MODULES=""` is an instance
    # WITHOUT plugins (unset: one plugin package, as before); only the
    # PLUGIN_MODULES key answers, PLUGIN_MODULE (singular) is empty.
    [[ "${STUB_CM_FAIL:-0}" == 1 ]] && { echo 'Error from server (NotFound): configmaps "renfield-env" not found' >&2; exit 1; }
    case "$args" in *PLUGIN_MODULES*) printf '%s' "${STUB_PLUGIN_MODULES-stubpkg}" ;; esac
    exit 0 ;;
  *version*) echo '{}'; exit 0 ;;
esac
exit 0
"""


@pytest.fixture
def deploy(tmp_path):
    """Returns a caller that runs the real script against the stubs."""
    if shutil.which("bash") is None:  # pragma: no cover - environment guard
        pytest.skip("bash not available")
    assert _SCRIPT.is_file(), f"incomplete copy: {_SCRIPT} is missing (rsync bin/ too)"
    assert _MIGRATION_JOB.is_file(), (
        f"incomplete copy: {_MIGRATION_JOB} is missing (rsync k8s/ too) — "
        "without the manifest the --migrate branch fails for a different reason"
    )

    stub_dir = tmp_path / "stub"
    stub_dir.mkdir()
    for name, body in (("ssh", _SSH_STUB), ("kubectl", _KUBECTL_STUB), ("rsync", "#!/bin/bash\nexit 0\n")):
        path = stub_dir / name
        path.write_text(body)
        path.chmod(0o755)
    log = tmp_path / "kubectl.log"
    log.write_text("")

    def _run(*args, backend_tag="stub-tag", **stub_env):
        env = dict(os.environ)
        env["PATH"] = f"{stub_dir}{os.pathsep}{env.get('PATH', '')}"
        env["RENFIELD_REGISTRY"] = "stub.example/renfield"
        env["RENFIELD_BUILD_HOST"] = "stub@build"
        # Keeps the drift step from touching real manifests.
        env["RENFIELD_MANIFESTS_DIR"] = str(tmp_path / "no-manifests")
        env["STUB_LOG"] = str(log)
        env.update({k: str(v) for k, v in stub_env.items()})
        if backend_tag is None:  # frontend-only: there is no new backend image
            flags = ["--frontend-tag", "v0.0.0-stub", "--skip-backend"]
        else:
            flags = ["--backend-tag", backend_tag, "--skip-frontend"]
        proc = subprocess.run(
            ["bash", str(_SCRIPT), *flags, *args],
            capture_output=True, text=True, env=env, timeout=120,
            stdin=subprocess.DEVNULL,
        )
        rolled_out = "set image" in log.read_text()
        return proc, rolled_out

    return _run


def test_image_ahead_of_db_without_migrate_aborts_before_rollout(deploy):
    """The damage case of 2026-10-11: image AHEAD of the DB, no --migrate."""
    proc, rolled_out = deploy(
        STUB_IMG_HEADS="pc20260929_kg_validity (head)",
        STUB_DB_OUT="INFO  [alembic.runtime.migration] Context impl PostgresqlImpl.\npc20260927_voice2fa",
        STUB_SHOW_EXIT=0,
    )
    assert proc.returncode == 1
    assert not rolled_out, "the gate must abort BEFORE the first `set image`"
    # Both revisions in plain text, or the message is no use.
    assert "pc20260929_kg_validity" in proc.stderr
    assert "pc20260927_voice2fa" in proc.stderr
    assert "--migrate" in proc.stderr


def test_image_ahead_of_db_with_migrate_proceeds(deploy):
    """With --migrate the decision has been made -- the rollout may run."""
    proc, rolled_out = deploy(
        "--migrate",
        STUB_IMG_HEADS="pc20260929_kg_validity (head)",
        STUB_DB_OUT="pc20260927_voice2fa",
        STUB_SHOW_EXIT=0,
    )
    assert proc.returncode == 0
    assert rolled_out


def test_multiple_heads_in_image_abort_even_with_migrate(deploy):
    """A forked chain: an abort on the rollout side as well."""
    proc, rolled_out = deploy(
        "--migrate",
        STUB_IMG_HEADS="aaa111_erste (head)\nbbb222_zweite (head)",
        STUB_DB_OUT="aaa111_erste",
    )
    assert proc.returncode == 1
    assert not rolled_out
    assert "aaa111_erste" in proc.stderr and "bbb222_zweite" in proc.stderr


def test_unreadable_image_head_aborts(deploy):
    """A gate that lets through on uncertainty is exactly the #1392 defect."""
    proc, rolled_out = deploy(STUB_IMG_FAIL=1, STUB_DB_OUT="pc20260929_kg_validity")
    assert proc.returncode == 1
    assert not rolled_out


def test_unreadable_db_revision_aborts(deploy):
    proc, rolled_out = deploy(STUB_IMG_HEADS="pc20260929_kg_validity (head)", STUB_DB_FAIL=1)
    assert proc.returncode == 1
    assert not rolled_out


def test_empty_alembic_version_without_migrate_aborts(deploy):
    """Empty `alembic_version`: without --migrate the situation is unclear."""
    proc, rolled_out = deploy(
        STUB_IMG_HEADS="pc20260929_kg_validity (head)",
        STUB_DB_OUT="INFO  [alembic.runtime.migration] Context impl PostgresqlImpl.",
    )
    assert proc.returncode == 1
    assert not rolled_out


def test_explicit_bypass_proceeds(deploy):
    """The emergency exit exists, but it has to be typed."""
    proc, rolled_out = deploy(
        "--skip-migration-gate",
        STUB_IMG_HEADS="pc20260929_kg_validity (head)",
        STUB_DB_OUT="pc20260927_voice2fa",
        STUB_SHOW_EXIT=0,
    )
    assert proc.returncode == 0
    assert rolled_out
    assert "NOT checked against" in proc.stderr  # the waiver is logged


def test_db_ahead_of_image_warns_but_proceeds(deploy):
    """A rollback to an older image: allowed, but not passed over in silence."""
    proc, rolled_out = deploy(
        STUB_IMG_HEADS="pc20260927_voice2fa (head)",
        STUB_DB_OUT="pc20260929_kg_validity",
        STUB_SHOW_EXIT=1,  # the image does NOT know the DB revision
    )
    assert proc.returncode == 0
    assert rolled_out
    assert "ROLLBACK" in proc.stderr


def test_heads_equal_proceeds_with_one_log_line(deploy):
    proc, rolled_out = deploy(
        STUB_IMG_HEADS="pc20260929_kg_validity (head)",
        STUB_DB_OUT="pc20260929_kg_validity (head)",
    )
    assert proc.returncode == 0
    assert rolled_out
    assert "no migration pending" in proc.stdout


def test_skip_backend_skips_the_gate(deploy):
    """Without a new backend image there is no head to compare."""
    proc, _ = deploy(backend_tag=None)
    assert proc.returncode == 0
    assert "Preflight gate" not in proc.stdout


def test_dry_run_shows_the_verdict_but_never_aborts(deploy):
    """The dry run is the only way to rehearse the gate beforehand -- so it
    has to EXECUTE it and must still not fail."""
    proc, rolled_out = deploy(
        "--dry-run",
        STUB_IMG_HEADS="pc20260929_kg_validity (head)",
        STUB_DB_OUT="pc20260927_voice2fa",
        STUB_SHOW_EXIT=0,
    )
    assert proc.returncode == 0
    assert not rolled_out, "a dry run rolls nothing out"
    assert "GATE WOULD ABORT" in proc.stdout
    assert "pc20260927_voice2fa" in proc.stdout


# ---------------------------------------------------------------------------
# The direction probe must not open when it fails ITSELF
# (review finding of 2026-10-11)
# ---------------------------------------------------------------------------
#
# 🛑 The only fail-open path the gate had -- and it sat in the dangerous
# branch. The first version asked only `alembic show <db-rev>` and read EVERY
# return code != 0 as "revision unknown" -> rollback -> WARNING -> rollout.
# Measured: a database behind plus a probe exiting 255 gave rc=0 and four
# `kubectl set image` -- exactly the outage this gate is built against, only
# with a warning line in front of it.
#
# The old test wrote the gap down as INTENT: `STUB_SHOW_EXIT=1` with rc=0 plus
# a rollout did not separate "unknown revision" from "probe broken".


def test_a_silent_probe_aborts(deploy):
    """ssh/docker do not answer -> the direction is UNKNOWN, not a
    "rollback". In doubt, nothing is rolled out."""
    proc, rolled_out = deploy(
        STUB_IMG_HEADS="neu_kopf (head)",
        STUB_DB_OUT="alt_rev",
        STUB_PROBE_SILENT=1,
    )
    assert proc.returncode == 1, "a silent probe must not let it through"
    assert not rolled_out, "the abort must come BEFORE the first `set image`"
    assert "UNKNOWN" in proc.stderr


def test_a_probe_that_fails_on_its_own_head_aborts(deploy):
    """The image MUST know its own head. If it does not, the probe is
    broken, and no conclusion can be drawn from its failure on the DB
    revision."""
    proc, rolled_out = deploy(
        STUB_IMG_HEADS="neu_kopf (head)",
        STUB_DB_OUT="alt_rev",
        STUB_SHOW_HEAD_EXIT=1,
        STUB_SHOW_EXIT=1,
    )
    assert proc.returncode == 1, "a broken probe must not count as a fallback"
    assert not rolled_out
    assert "BROKEN" in proc.stderr


def test_a_genuine_rollback_still_proceeds(deploy):
    """🛑 A negative control, and the more important half: a GENUINE rollback
    -- the image knows its own head but not the DB revision -- has to keep
    going through. Otherwise the gate blocks every rollback to an older image,
    gets bypassed, and has no effect."""
    proc, rolled_out = deploy(
        STUB_IMG_HEADS="alt_kopf (head)",
        STUB_DB_OUT="neu_rev",
        STUB_SHOW_HEAD_EXIT=0,
        STUB_SHOW_EXIT=1,
    )
    assert proc.returncode == 0, "a real fallback must let it through"
    assert rolled_out, "and roll out"
    assert "ROLLBACK" in proc.stderr


def test_a_missing_image_in_dry_run_is_not_an_abort(deploy):
    """In --dry-run a tag that has not been built yet is the NORMAL case
    (build and push are only printed there). The gate reported an abort for it
    that would never happen in a real run -- and `docker run` would have pulled
    4.08 GB from the registry for it."""
    proc, _ = deploy("--dry-run", STUB_IMG_PRESENT_EXIT=1)
    assert proc.returncode == 0
    assert "GATE WOULD ABORT" not in proc.stdout, (
        f"no false abort in a dry run, was: {proc.stdout}"
    )
    assert "NOT testable" in proc.stdout


def test_a_missing_image_in_a_real_run_aborts(deploy):
    """In a real run step 2 has just built the image. If it is missing then,
    the build or the push went wrong -- and then nothing is rolled out."""
    proc, rolled_out = deploy(STUB_IMG_PRESENT_EXIT=1)
    assert proc.returncode == 1
    assert not rolled_out


@pytest.mark.parametrize("subcommand", ["apply -f -", "replace -f -", "get pods"])
def test_the_kubectl_stub_drains_stdin_on_every_call(tmp_path, subcommand):
    """The 20% race above, made deterministic: with more than a pipe buffer
    (64 KiB) in flight, a stub that does not read makes the writer die of
    SIGPIPE every time, not one run in five. Covers a subcommand the script
    does not pipe into today, so the guard is the stub's contract, not the
    one branch that happens to be used."""
    if shutil.which("bash") is None:  # pragma: no cover - environment guard
        pytest.skip("bash not available")
    stub = tmp_path / "kubectl"
    stub.write_text(_KUBECTL_STUB)
    stub.chmod(0o755)
    proc = subprocess.run(
        ["bash", "-c", f'set -o pipefail; head -c 262144 /dev/zero | "{stub}" {subcommand}'],
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "STUB_LOG": str(tmp_path / "kubectl.log")},
    )
    assert proc.returncode == 0, f"exit {proc.returncode} (141 = SIGPIPE: the stub did not read stdin)"


# ---------------------------------------------------------------------------
# The plugin chains (#1742)
#
# A plugin with tables has its own Alembic chain and its own version table.
# The gate asks the IMAGE which chains the instance's plugins bring
# (`python -m utils.plugin_migrations describe`) and the LIVE database which
# revision each version table holds (a probe piped into the old pod). The core
# chain is at its head in every case below, so whatever stops the rollout is
# the plugin half.
# ---------------------------------------------------------------------------

_CORE_AT_HEAD = {
    "STUB_IMG_HEADS": "pc20260929_kg_validity (head)",
    "STUB_DB_OUT": "pc20260929_kg_validity (head)",
}
_SAMPLE_CHAIN = (
    "RENFIELD_PLUGIN_UI id=sample ok=1 api_version=1 entry=plugin-0123456789.js\n"
    "RENFIELD_PLUGIN_CHAIN id=sample table=alembic_version_sample "
    "heads=sample_0002 known=sample_0001,sample_0002\n"
    "RENFIELD_PLUGIN_DESCRIBE_OK plugins=1 chains=1"
)


# How the revision probe shows up in the kubectl log (`python -m alembic ...`
# of the core gate must not be mistaken for it).
_PROBE_CALL = "exec -i deploy/backend -c backend -- sh -c cd /app && python - "


def _db(revs: str) -> str:
    return f"RENFIELD_PLUGIN_DB table=alembic_version_sample revs={revs}\nRENFIELD_PLUGIN_DB_OK tables=1"


def _plugin_case(deploy, *args, **env):
    return deploy(*args, **{**_CORE_AT_HEAD, "STUB_PLUGIN_DESCRIBE": _SAMPLE_CHAIN, **env})


def test_plugin_head_ahead_of_db_without_migrate_aborts_before_rollout(deploy):
    """The case the gate exists for: the image brings sample_0002, the database
    holds sample_0001, and nobody typed --migrate."""
    proc, rolled_out = _plugin_case(deploy, STUB_PLUGIN_DB=_db("sample_0001"))
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert not rolled_out, "the gate did NOT bite: the rollout happened anyway"
    assert "sample_0002" in proc.stderr and "sample_0001" in proc.stderr
    assert "--migrate" in proc.stderr


def test_plugin_head_ahead_of_db_with_migrate_runs_the_job_and_proceeds(deploy):
    proc, rolled_out = _plugin_case(deploy, "--migrate", STUB_PLUGIN_DB=_db("sample_0001"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert rolled_out
    assert "the plugin chain is upgraded before the rollout" in proc.stdout


def test_plugin_tables_never_applied_without_migrate_abort(deploy):
    """First rollout of a plugin: its version table does not exist yet."""
    proc, rolled_out = _plugin_case(deploy, STUB_PLUGIN_DB=_db(""))
    assert proc.returncode == 1
    assert not rolled_out
    assert "not applied" in proc.stderr


def test_plugin_at_its_head_proceeds(deploy):
    """The control for the three cases above: the same image, a database at
    the plugin head -- the rollout happens."""
    proc, rolled_out = _plugin_case(deploy, STUB_PLUGIN_DB=_db("sample_0002"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert rolled_out
    assert "OK: at sample_0002" in proc.stdout


def test_the_probe_is_piped_into_the_old_pod_with_the_version_tables(deploy, tmp_path):
    """The old pod may predate plugin chains, so the probe script comes over
    stdin from this checkout -- and it must really arrive."""
    proc, _ = _plugin_case(deploy, STUB_PLUGIN_DB=_db("sample_0002"))
    assert proc.returncode == 0, proc.stderr
    log = (tmp_path / "kubectl.log").read_text()
    probe = next(line for line in log.splitlines() if _PROBE_CALL in line)
    assert probe.endswith("alembic_version_sample")
    script_size = (_REPO / "src" / "backend" / "utils" / "plugin_db_revisions.py").stat().st_size
    assert f"probe-stdin={script_size}" in log


def test_plugin_db_ahead_of_image_warns_but_proceeds(deploy):
    """Rollback to an older plugin: the database holds a revision the image's
    chain does not contain. Permitted like the core's rollback, not silent."""
    proc, rolled_out = _plugin_case(deploy, STUB_PLUGIN_DB=_db("sample_0003"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert rolled_out
    assert "ROLLBACK" in proc.stderr


def test_no_plugin_named_by_the_instance_changes_nothing(deploy, tmp_path):
    """An instance without plugins: the image is never asked, the database is
    never probed, the rollout happens. (It also died silently between build
    and push before -- the old push guard could not handle the empty list.)"""
    proc, rolled_out = deploy(**_CORE_AT_HEAD, STUB_PLUGIN_MODULES="", STUB_PLUGIN_DESCRIBE="garbage")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert rolled_out
    assert "loads none" in proc.stdout
    assert _PROBE_CALL not in (tmp_path / "kubectl.log").read_text()


def test_plugins_without_a_chain_change_nothing(deploy, tmp_path):
    """The usual case today: the instance loads plugins, none registers a
    chain. No database probe, rollout as before."""
    proc, rolled_out = deploy(**_CORE_AT_HEAD)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert rolled_out
    assert _PROBE_CALL not in (tmp_path / "kubectl.log").read_text()


def test_an_image_from_before_plugin_chains_is_a_finding_not_a_doubt(deploy):
    proc, rolled_out = deploy(
        **_CORE_AT_HEAD,
        STUB_PLUGIN_DESCRIBE="/usr/local/bin/python: No module named 'utils.plugin_migrations'",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert rolled_out
    assert "predates plugin chains" in proc.stdout


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        # `describe` died: no closing line.
        ({"STUB_PLUGIN_DESCRIBE": "Traceback (most recent call last):"}, "cannot be determined"),
        # A plugin the instance loads does not load in the image.
        (
            {
                "STUB_PLUGIN_DESCRIBE": "RENFIELD_PLUGIN_LOAD_FAILED spec=sample.plugin:register "
                "error=ImportError\nRENFIELD_PLUGIN_DESCRIBE_OK plugins=0 chains=0"
            },
            "does not load in the image",
        ),
        # The plugin's page was not built into the image.
        (
            {
                "STUB_PLUGIN_DESCRIBE": "RENFIELD_PLUGIN_UI id=sample ok=0 error=no_manifest.json\n"
                "RENFIELD_PLUGIN_DESCRIBE_OK plugins=1 chains=0"
            },
            "is broken in the image",
        ),
        # A forked plugin chain.
        (
            {
                "STUB_PLUGIN_DESCRIBE": "RENFIELD_PLUGIN_CHAIN id=sample table=alembic_version_sample "
                "heads=a_0002,b_0002 known=a_0002,b_0002\nRENFIELD_PLUGIN_DESCRIBE_OK plugins=1 chains=1"
            },
            "forked chain",
        ),
        # The old pod does not answer.
        ({"STUB_PLUGIN_DESCRIBE": _SAMPLE_CHAIN, "STUB_PLUGIN_DB_FAIL": 1}, "cannot be determined"),
        # The probe answered, but not for this table.
        (
            {"STUB_PLUGIN_DESCRIBE": _SAMPLE_CHAIN, "STUB_PLUGIN_DB": "RENFIELD_PLUGIN_DB_OK tables=0"},
            "did not answer for alembic_version_sample",
        ),
        # Which plugins the instance loads cannot be read at all.
        ({"STUB_PLUGIN_DESCRIBE": _SAMPLE_CHAIN, "STUB_CM_FAIL": 1}, "cannot be read"),
    ],
)
def test_an_unclear_plugin_situation_never_rolls_out(deploy, env, expected):
    """When in doubt, nothing is rolled out -- with --migrate set as well: the
    switch answers "the database is behind", not "I could not find out"."""
    proc, rolled_out = deploy("--migrate", **_CORE_AT_HEAD, **env)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert not rolled_out
    assert expected in proc.stderr


def test_the_explicit_bypass_skips_the_plugin_half_too(deploy):
    proc, rolled_out = _plugin_case(deploy, "--skip-migration-gate", STUB_PLUGIN_DB=_db("sample_0001"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert rolled_out


def test_dry_run_shows_the_plugin_verdict_but_never_aborts(deploy):
    proc, rolled_out = _plugin_case(deploy, "--dry-run", STUB_PLUGIN_DB=_db("sample_0001"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not rolled_out
    assert "GATE WOULD ABORT" in proc.stdout and "sample_0002" in proc.stdout


def test_the_migration_job_runs_the_plugin_chains_after_the_core_chain():
    """`--migrate` applies this manifest; it has to upgrade the core chain
    FIRST and must carry the Secret an instance may keep PLUGIN_MODULES in."""
    import yaml

    job = yaml.safe_load(_MIGRATION_JOB.read_text())
    container = job["spec"]["template"]["spec"]["containers"][0]
    script = container["command"][-1]
    assert container["command"][:2] == ["sh", "-c"]
    assert script.index("alembic upgrade head") < script.index("python -m utils.plugin_migrations upgrade")
    assert "&&" in script, "a failed core upgrade must not be followed by the plugin step"
    sources = [next(iter(entry.values()))["name"] for entry in container["envFrom"]]
    assert sources == ["renfield-env", "renfield-env-private"]
    assert container["envFrom"][1]["secretRef"]["optional"] is True
    assert "namespace" not in job["metadata"]
