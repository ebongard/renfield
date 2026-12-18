"""``utils/dependency_lock.py`` -- freeze an image's package set, check an image against it (#1788).

The module decides whether a deploy may push (``bin/deploy-production.sh``
step 2a) and whether an in-image suite run tests the shipped set. What is
pinned here is that it fails CLOSED: an unreadable lock, an empty probe or a
broken environment is never parity, and every refused form of a lock line is
refused with its line number. Each behaviour has its control next to it.
"""

from __future__ import annotations

import importlib.metadata
import json
from pathlib import Path

import pytest

from utils import dependency_lock as dl

pytestmark = [pytest.mark.unit]


# --- fake distributions over real dist-info directories ---------------------


def _dist(root: Path, name: str, version: str, *, direct_url: bool = False) -> importlib.metadata.Distribution:
    info = root / f"{name.replace('-', '_')}-{version}.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
    if direct_url:
        (info / "direct_url.json").write_text(json.dumps({"url": "https://example.invalid/a.tar.gz", "archive_info": {}}))
    return importlib.metadata.PathDistribution(info)


@pytest.fixture
def fake_dists(tmp_path):
    return [
        _dist(tmp_path / "a", "Foo_Bar", "1.0"),
        _dist(tmp_path / "b", "torch", "2.6.0+cpu"),
        _dist(tmp_path / "c", "renfield-mcp-demo", "0.1.0", direct_url=True),
        _dist(tmp_path / "d", "pip", "25.3"),
        _dist(tmp_path / "e", "setuptools", "80.0"),
        _dist(tmp_path / "f", "wheel", "0.45"),
        _dist(tmp_path / "g", "Alpha", "3"),
    ]


# --- normalize ----------------------------------------------------------------


def test_normalize_follows_pep_503():
    assert dl.normalize("Foo_Bar.baz") == "foo-bar-baz"
    assert dl.normalize("a--b__c..d") == "a-b-c-d"
    assert dl.normalize("plain") == "plain"


# --- installed ----------------------------------------------------------------


def test_installed_skips_direct_url_installs_and_installer_tooling(fake_dists):
    assert dl.installed(fake_dists) == {"foo-bar": "1.0", "torch": "2.6.0+cpu", "alpha": "3"}


def test_installed_keeps_a_package_without_direct_url(tmp_path):
    """Control: the same name without direct_url.json IS part of the set."""
    dists = [_dist(tmp_path, "renfield-mcp-demo", "0.1.0")]
    assert dl.installed(dists) == {"renfield-mcp-demo": "0.1.0"}


def test_two_versions_of_one_distribution_are_a_broken_environment(tmp_path):
    dists = [_dist(tmp_path / "a", "foo", "1.0"), _dist(tmp_path / "b", "Foo", "2.0")]
    with pytest.raises(dl.LockError, match="installed twice"):
        dl.installed(dists)


def test_the_same_version_seen_twice_is_not_an_error(tmp_path):
    """Control: one dist on two sys.path entries with one version is fine."""
    dists = [_dist(tmp_path / "a", "foo", "1.0"), _dist(tmp_path / "b", "Foo", "1.0")]
    assert dl.installed(dists) == {"foo": "1.0"}


def test_installed_reads_the_real_environment():
    """Without an argument it reads THIS interpreter's set -- never empty."""
    have = dl.installed()
    assert have
    assert "pip" not in have


# --- render -------------------------------------------------------------------


def test_render_is_sorted_deterministic_and_carries_the_header(fake_dists):
    pkgs = dl.installed(fake_dists)
    text = dl.render(pkgs, "backend:2026-01-01-x @ abc1234", "3.11.9", "linux-x86_64", "2026-01-01")
    assert text == dl.render(pkgs, "backend:2026-01-01-x @ abc1234", "3.11.9", "linux-x86_64", "2026-01-01")
    lines = text.splitlines()
    assert lines[0] == dl.HEADER_FIRST_LINE
    assert lines[1] == "# source: backend:2026-01-01-x @ abc1234"
    assert lines[2] == "# python: 3.11.9  platform: linux-x86_64  date: 2026-01-01"
    entries = [line for line in lines if not line.startswith("#")]
    assert entries == ["alpha==3", "foo-bar==1.0", "torch==2.6.0+cpu"]
    assert text.endswith("\n")
    assert dl.parse(text) == pkgs


def test_render_fills_python_platform_and_date_itself():
    text = dl.render({"x": "1"}, "src")
    assert "# python: " in text and "platform: " in text and "date: " in text


@pytest.mark.parametrize("source", [
    "registry.example/renfield/backend:tag",  # a hostname path must never reach git
    "a\nb",
    "",
    "x;rm",
])
def test_render_refuses_a_source_with_a_path_or_odd_characters(source):
    with pytest.raises(dl.LockError):
        dl.render({"x": "1"}, source)


def test_render_accepts_the_sources_the_refresh_writes():
    """Control: the forms bin/refresh-backend-lock.sh builds."""
    for source in ("backend:2026-12-17-redis @ 58399c4", "renfield-lockrefresh:20261217120000 --upgrade @ abc"):
        assert dl.source_of(dl.render({"x": "1"}, source)) == source


# --- parse --------------------------------------------------------------------


def test_parse_accepts_comments_blanks_and_local_versions():
    text = "# header\n\nfoo==1.0\nTorch==2.6.0+cpu\n  bar_baz==0.1.post1  \n"
    assert dl.parse(text) == {"foo": "1.0", "torch": "2.6.0+cpu", "bar-baz": "0.1.post1"}


@pytest.mark.parametrize(("line", "why"), [
    ("foo>=1.0", "range"),
    ("-r requirements.txt", "include"),
    ("--extra-index-url https://download.pytorch.org/whl/cpu", "option"),
    ("foo @ https://example.invalid/foo.tar.gz", "url"),
    ("foo==1.0 # comment", "trailing comment"),
    ("foo", "bare name"),
])
def test_parse_refuses_everything_but_exact_pins_with_the_line_number(line, why):
    with pytest.raises(dl.LockError, match=r"line 3"):
        dl.parse(f"# h\nok==1\n{line}\n")


def test_parse_refuses_a_name_locked_twice():
    with pytest.raises(dl.LockError, match=r"line 2: foo-bar is locked twice"):
        dl.parse("foo_bar==1\nFoo-Bar==1\n")


def test_source_of_reads_the_header_and_none_without():
    assert dl.source_of("# GEN\n# source: abc @ 1\nx==1\n") == "abc @ 1"
    assert dl.source_of("x==1\n") is None


# --- compare / diff -------------------------------------------------------------


def test_compare_parity():
    drift = dl.compare({"a": "1", "b": "2"}, {"a": "1", "b": "2"})
    assert drift.is_parity and drift.moved == [] and drift.unlocked == [] and drift.unused == 0


def test_compare_lists_moved_and_unlocked():
    drift = dl.compare({"a": "2", "b": "1", "new": "0.1"}, {"a": "1", "b": "1"})
    assert not drift.is_parity
    assert drift.moved == [("a", "1", "2")]
    assert drift.unlocked == [("new", "0.1")]


def test_a_locked_but_absent_entry_is_unused_not_drift():
    drift = dl.compare({"a": "1"}, {"a": "1", "gone": "3"})
    assert drift.is_parity
    assert drift.unused == 1


def test_the_same_entry_installed_at_another_version_is_drift():
    """Control of the test above: present with a different version IS drift."""
    drift = dl.compare({"a": "1", "gone": "4"}, {"a": "1", "gone": "3"})
    assert not drift.is_parity
    assert drift.moved == [("gone", "3", "4")]


def test_diff_reports_added_removed_changed():
    added, removed, changed = dl.diff({"a": "1", "b": "1", "c": "1"}, {"a": "1", "b": "2", "d": "1"})
    assert added == [("d", "1")]
    assert removed == [("c", "1")]
    assert changed == [("b", "1", "2")]


# --- CLI ------------------------------------------------------------------------


def _lock_file(tmp_path: Path, pkgs: dict[str, str], name: str = "lock.txt") -> Path:
    path = tmp_path / name
    path.write_text(dl.render(pkgs, "test"))
    return path


def _last_line(out: str) -> str:
    return out.strip().splitlines()[-1]


def test_check_parity_exits_0_with_the_closing_line(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(dl, "installed", lambda: {"a": "1", "b": "2"})
    assert dl.main(["check", str(_lock_file(tmp_path, {"a": "1", "b": "2", "unused": "9"}))]) == 0
    assert _last_line(capsys.readouterr().out) == "RENFIELD_LOCK_CHECK result=parity moved=0 unlocked=0"


def test_check_drift_exits_1_and_lists_it(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(dl, "installed", lambda: {"a": "2", "b": "2", "c": "1"})
    assert dl.main(["check", str(_lock_file(tmp_path, {"a": "1", "b": "2"}))]) == 1
    out = capsys.readouterr().out
    assert "MOVED a 1 -> 2" in out
    assert "UNLOCKED c==1" in out
    assert _last_line(out) == "RENFIELD_LOCK_CHECK result=drift moved=1 unlocked=1"


def test_check_allow_unlocked_counts_only_moved(tmp_path, monkeypatch, capsys):
    lock = _lock_file(tmp_path, {"a": "1"})
    monkeypatch.setattr(dl, "installed", lambda: {"a": "1", "pytest": "7.4.4"})
    assert dl.main(["check", str(lock), "--allow-unlocked"]) == 0
    out = capsys.readouterr().out
    assert "UNLOCKED" not in out
    assert _last_line(out) == "RENFIELD_LOCK_CHECK result=parity moved=0 unlocked=0"
    # Control: a moved package is still drift with the flag.
    monkeypatch.setattr(dl, "installed", lambda: {"a": "2", "pytest": "7.4.4"})
    assert dl.main(["check", str(lock), "--allow-unlocked"]) == 1
    assert _last_line(capsys.readouterr().out) == "RENFIELD_LOCK_CHECK result=drift moved=1 unlocked=0"


def test_check_max_lines_limits_the_list(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(dl, "installed", lambda: {f"p{i}": "2" for i in range(5)})
    assert dl.main(["check", str(_lock_file(tmp_path, {f"p{i}": "1" for i in range(5)})), "--max-lines", "2"]) == 1
    out = capsys.readouterr().out
    assert out.count("MOVED ") == 2
    assert "... and 3 more" in out
    assert _last_line(out) == "RENFIELD_LOCK_CHECK result=drift moved=5 unlocked=0"


def test_check_with_nothing_installed_is_an_error_not_parity(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(dl, "installed", lambda: {})
    assert dl.main(["check", str(_lock_file(tmp_path, {"a": "1"}))]) == 2
    assert _last_line(capsys.readouterr().out) == "RENFIELD_LOCK_CHECK result=error moved=0 unlocked=0"


def test_check_with_a_missing_lock_is_an_error(tmp_path, capsys):
    assert dl.main(["check", str(tmp_path / "absent.txt")]) == 2
    captured = capsys.readouterr()
    assert _last_line(captured.out) == "RENFIELD_LOCK_CHECK result=error moved=0 unlocked=0"
    assert "cannot read" in captured.err


def test_check_with_an_unparsable_lock_is_an_error(tmp_path, capsys):
    bad = tmp_path / "bad.txt"
    bad.write_text("foo>=1\n")
    assert dl.main(["check", str(bad)]) == 2
    assert _last_line(capsys.readouterr().out).startswith("RENFIELD_LOCK_CHECK result=error")


def test_check_with_a_broken_environment_is_an_error(tmp_path, monkeypatch, capsys):
    def broken():
        raise dl.LockError("foo is installed twice")

    monkeypatch.setattr(dl, "installed", broken)
    assert dl.main(["check", str(_lock_file(tmp_path, {"a": "1"}))]) == 2
    assert _last_line(capsys.readouterr().out).startswith("RENFIELD_LOCK_CHECK result=error")


def test_freeze_prints_a_valid_lock(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(dl, "installed", lambda: {"b": "2", "a": "1"})
    assert dl.main(["freeze", "--source", "backend:t @ abc"]) == 0
    out = capsys.readouterr().out
    path = tmp_path / "frozen.txt"
    path.write_text(out)
    assert dl.main(["validate", str(path)]) == 0
    assert dl.parse(out) == {"a": "1", "b": "2"}


def test_freeze_refuses_an_empty_set_and_a_bad_source(monkeypatch, capsys):
    monkeypatch.setattr(dl, "installed", lambda: {})
    assert dl.main(["freeze"]) == 2
    monkeypatch.setattr(dl, "installed", lambda: {"a": "1"})
    assert dl.main(["freeze", "--source", "host.example/x"]) == 2
    assert capsys.readouterr().out == ""


def test_diff_cli(tmp_path, capsys):
    old = _lock_file(tmp_path, {"a": "1", "gone": "1"}, "old.txt")
    new = _lock_file(tmp_path, {"a": "2", "fresh": "1"}, "new.txt")
    assert dl.main(["diff", str(old), str(new)]) == 0
    out = capsys.readouterr().out
    assert "added    fresh==1" in out
    assert "removed  gone==1" in out
    assert "changed  a 1 -> 2" in out
    assert _last_line(out) == "1 added, 1 removed, 1 changed"


def test_diff_against_an_absent_old_lock_via_dev_null(tmp_path, capsys):
    new = _lock_file(tmp_path, {"a": "1"}, "new.txt")
    assert dl.main(["diff", "/dev/null", str(new)]) == 0
    assert "1 added, 0 removed, 0 changed" in capsys.readouterr().out


def test_diff_with_an_unreadable_lock_is_an_error(tmp_path):
    assert dl.main(["diff", str(tmp_path / "nope"), str(tmp_path / "nope2")]) == 2


@pytest.mark.parametrize(("content", "ok"), [
    (None, True),  # what render writes
    ("x==1\n", False),  # no header
    (dl.HEADER_FIRST_LINE + "\n# source: a/b\nx==1\n", False),  # a path in the source
    (dl.HEADER_FIRST_LINE + "\nx==1\n", False),  # no source line
    (dl.HEADER_FIRST_LINE + "\n# source: s\n", False),  # no entries
    (dl.HEADER_FIRST_LINE + "\n# source: s\nx>=1\n", False),  # unparsable
])
def test_validate(tmp_path, content, ok):
    path = tmp_path / "lock.txt"
    path.write_text(dl.render({"x": "1"}, "s") if content is None else content)
    assert dl.main(["validate", str(path)]) == (0 if ok else 2)


def test_validate_missing_file(tmp_path):
    assert dl.main(["validate", str(tmp_path / "absent")]) == 2


def test_the_module_runs_piped_into_a_bare_interpreter(tmp_path):
    """Exactly how deploy-production.sh uses it: the FILE on stdin of
    ``python -``, from a directory where no project module is importable."""
    import subprocess
    import sys

    module = Path(dl.__file__).read_text()
    lock = tmp_path / "lock.txt"
    lock.write_text(dl.render({"surely-not-installed-pkg": "1"}, "t"))
    proc = subprocess.run(
        [sys.executable, "-I", "-", "check", str(lock)],
        input=module, capture_output=True, text=True, cwd=tmp_path, timeout=60,
    )
    # This interpreter's set is not that lock: drift, with the closing line.
    assert proc.returncode == 1, proc.stderr
    assert proc.stdout.strip().splitlines()[-1].startswith("RENFIELD_LOCK_CHECK result=drift ")


# --- edge cases (tester, #1788) ---------------------------------------------------


def test_a_distribution_without_a_name_is_skipped(tmp_path):
    """A dist-info without METADATA (a half-removed install) names nothing and
    must neither crash the probe nor enter the lock."""
    nameless = tmp_path / "x" / "ghost-1.0.dist-info"
    nameless.mkdir(parents=True)
    dists = [importlib.metadata.PathDistribution(nameless), _dist(tmp_path / "y", "real", "2")]
    assert dl.installed(dists) == {"real": "2"}


def test_check_allow_unlocked_says_how_many_it_let_through(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(dl, "installed", lambda: {"a": "1", "pytest": "8", "xdist": "3"})
    assert dl.main(["check", str(_lock_file(tmp_path, {"a": "1"})), "--allow-unlocked"]) == 0
    assert "(not locked, allowed here: 2 distributions)" in capsys.readouterr().out


def test_check_allow_unlocked_is_silent_when_nothing_is_unlocked(tmp_path, monkeypatch, capsys):
    """Control: no note without unlocked distributions."""
    monkeypatch.setattr(dl, "installed", lambda: {"a": "1"})
    assert dl.main(["check", str(_lock_file(tmp_path, {"a": "1"})), "--allow-unlocked"]) == 0
    assert "allowed here" not in capsys.readouterr().out


def test_a_header_only_lock_makes_every_installed_package_drift(tmp_path, monkeypatch, capsys):
    """The lock `refresh --upgrade` stages: header, no entries. An image built
    with it can never pass the deploy's parity check by accident."""
    lock = tmp_path / "lock.txt"
    lock.write_text(dl.render({}, "staged"))
    monkeypatch.setattr(dl, "installed", lambda: {"a": "1", "b": "2"})
    assert dl.main(["check", str(lock)]) == 1
    assert _last_line(capsys.readouterr().out) == "RENFIELD_LOCK_CHECK result=drift moved=0 unlocked=2"
    # ... and validate refuses to accept it as a lock to commit.
    assert dl.main(["validate", str(lock)]) == 2


@pytest.mark.parametrize("line", ["foo==1!2.0", "foo==2.0.post1.dev3", "foo==0.0.0+local.7", "a.b-c_d==1"])
def test_parse_accepts_every_pep_440_form_pip_freezes(line):
    assert len(dl.parse(line + "\n")) == 1


@pytest.mark.parametrize("line", ["-foo==1", "_foo==1", ".foo==1", "foo==", "foo===1", "foo==1 ; python_version>'3'"])
def test_parse_refuses_malformed_names_and_versions(line):
    with pytest.raises(dl.LockError, match="line 1"):
        dl.parse(line + "\n")


def test_compare_is_on_normalized_names_through_parse(tmp_path):
    """A lock written as `Foo_Bar==1` matches an installed `foo-bar 1`."""
    assert dl.compare({"foo-bar": "1"}, dl.parse("Foo_Bar==1\n")).is_parity


def _run_as_file(tmp_path: Path, *args: str, pythonpath: str | None = None):
    """``python <path>/dependency_lock.py ...`` -- how run-backend-tests.sh and
    the in-image run call it (the ``__main__`` block, with or without the
    project's log sink importable)."""
    import os
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    if pythonpath:
        env["PYTHONPATH"] = pythonpath
    return subprocess.run([sys.executable, dl.__file__, *args], capture_output=True, text=True,
                          cwd=tmp_path, env=env, timeout=60)


@pytest.mark.parametrize("with_project", [False, True])
def test_the_file_runs_as_a_script_with_and_without_the_log_sink(tmp_path, with_project):
    backend = str(Path(dl.__file__).resolve().parents[1]) if with_project else None
    have = dl.installed()
    lock = tmp_path / "lock.txt"
    lock.write_text(dl.render(have, "t"))
    proc = _run_as_file(tmp_path, "check", str(lock), pythonpath=backend)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip().splitlines()[-1] == "RENFIELD_LOCK_CHECK result=parity moved=0 unlocked=0"
    # Control: one moved package in the same lock is drift, exit 1.
    name = sorted(have)[0]
    lock.write_text(dl.render({**have, name: have[name] + ".999"}, "t"))
    proc = _run_as_file(tmp_path, "check", str(lock), pythonpath=backend)
    assert proc.returncode == 1, proc.stderr
    assert proc.stdout.strip().splitlines()[-1] == "RENFIELD_LOCK_CHECK result=drift moved=1 unlocked=0"


def test_an_unknown_command_is_a_usage_error():
    with pytest.raises(SystemExit) as exc:
        dl.main(["thaw"])
    assert exc.value.code == 2
