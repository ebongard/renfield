"""bin/anonymize_docs.py — the documentation stays free of internal details.

Each rule is tested in both directions: the internal value is replaced, and a
value that only looks similar is left alone. A rule that rewrote everything
would pass the first half and wreck the docs.
"""
import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "bin" / "anonymize_docs.py"
_spec = importlib.util.spec_from_file_location("anonymize_docs", _SCRIPT)
anonymize_docs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(anonymize_docs)

PRIVATE = anonymize_docs.PrivateMap(
    [("gpubox.local", "gpu-server.local"), ("gpubox1.local", "gpu-server-1.local"), ("jdoe", "user")]
)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("ssh pi@192.168.1.82", "ssh pi@192.0.2.82"),
        ("VLAN 192.168.90.7:8000", "VLAN 198.51.100.7:8000"),
        ("subnet 192.168.1.0/24", "subnet 192.0.2.0/24"),
        ("see /Users/jane/projects/x.md", "see ~/projects/x.md"),
        ("http://gpubox.local:8081/health", "http://gpu-server.local:8081/health"),
        ("gpubox1.local and gpubox.local", "gpu-server-1.local and gpu-server.local"),
        ("rsync jdoe@host:/tmp", "rsync user@host:/tmp"),
        ("cd /Users/jane", "cd ~"),
        ("the path `/Users/jane` is local", "the path `~` is local"),
        ("open file:///Users/j.doe/notes.md.", "open file://~/notes.md."),
        ("It runs on 192.168.1.5.", "It runs on 192.0.2.5."),
        ("node.192.168.1.5.example", "node.192.0.2.5.example"),
        ("login JDOE on Gpubox.local", "login user on gpu-server.local"),
    ],
)
def test_internal_details_are_replaced(line, expected):
    assert anonymize_docs.anonymize_line(line, PRIVATE) == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    "line",
    [
        "already neutral: 192.0.2.82 and 198.51.100.7",
        "Docker bridge TRUSTED_PROXIES=172.18.0.0/16,127.0.0.1",
        "pod CIDR 10.42.0.0/16",
        "version 1192.168.1.5 is not an address",
        "192.168.1.5.7 is not an address either",
        "the word jdoextra contains the name but is another word",
        "https://github.com/jdoe/some-repo keeps working",
        "/usr/share/piper/voices is not a home directory",
        "GET /api/v2/Users/42/roles is an API path",
        "7.192.168.1.5 is the tail of a longer dotted number",
        "a deliberate example 192.168.1.1 <!-- anonymize-ok -->",
    ],
)
def test_similar_values_are_left_alone(line):
    assert anonymize_docs.anonymize_line(line, PRIVATE) == line


@pytest.mark.unit
def test_a_second_run_changes_nothing():
    text = "host 192.168.1.5\nuser jdoe\n/Users/jdoe/x\n"
    once, changed = anonymize_docs.anonymize_text(text, PRIVATE)
    twice, changed_again = anonymize_docs.anonymize_text(once, PRIVATE)
    assert changed == [1, 2, 3]
    assert twice == once
    assert changed_again == []


@pytest.mark.unit
def test_the_private_map_is_read_longest_name_first(tmp_path):
    path = tmp_path / "map.private"
    path.write_text("# comment\n\nbox\tserver\nbox-two\tserver-2\n", encoding="utf-8")
    assert anonymize_docs.load_private_map(path).pairs == [("box-two", "server-2"), ("box", "server")]


@pytest.mark.unit
def test_a_map_whose_neutral_value_contains_an_internal_name_is_refused():
    with pytest.raises(ValueError, match="second run would change it again"):
        anonymize_docs.PrivateMap([("box", "box-example")])
    with pytest.raises(ValueError, match="second run would change it again"):
        anonymize_docs.PrivateMap([("alpha", "beta"), ("beta", "gamma")])


@pytest.mark.unit
def test_line_endings_are_kept():
    text = "host 192.168.1.5\r\nplain line\r\n"
    new, changed = anonymize_docs.anonymize_text(text)
    assert new == "host 192.0.2.5\r\nplain line\r\n"
    assert changed == [1]


@pytest.mark.unit
def test_a_map_line_without_a_tab_is_an_error_not_a_skipped_rule(tmp_path):
    path = tmp_path / "map.private"
    path.write_text("box server\n", encoding="utf-8")
    with pytest.raises(ValueError, match="expected 'internal<TAB>neutral'"):
        anonymize_docs.load_private_map(path)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("docs/FEATURES.md", True),
        ("README.md", True),
        ("src/satellite/README.md", True),
        ("CLAUDE.md", False),
        (".claude/rules/deploy.md", False),
        ("CHANGELOG.md", False),
        ("src/backend/vendor/x/README.md", False),
        ("bin/deploy-production.sh", False),
    ],
)
def test_scope_is_the_documentation_only(path, expected):
    assert anonymize_docs.is_documentation(path) is expected


# The command-line tests drive a real git repository. The backend test container
# ships without git; the tool only ever runs next to one (a commit hook), so
# these three run wherever commits are made and are skipped in the container.
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed here")


def _repo(tmp_path: Path) -> Path:
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "t@example.org")
    git("config", "user.name", "t")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "docs_anonymize_map.private").write_text("jdoe\tuser\n", encoding="utf-8")
    return tmp_path


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["python3", str(_SCRIPT), *args], cwd=repo, capture_output=True, text=True
    )


@needs_git
@pytest.mark.unit
def test_check_fails_on_a_finding_and_fix_repairs_the_staged_file(tmp_path):
    repo = _repo(tmp_path)
    doc = repo / "guide.md"
    doc.write_text("ssh jdoe@192.168.1.9\n", encoding="utf-8")
    subprocess.run(["git", "add", "guide.md"], cwd=repo, check=True)

    check = _run(repo, "--staged")
    assert check.returncode == 1
    assert "guide.md:1" in check.stdout

    fix = _run(repo, "--staged", "--fix")
    assert fix.returncode == 0, fix.stdout + fix.stderr
    assert doc.read_text(encoding="utf-8") == "ssh user@192.0.2.9\n"
    staged = subprocess.run(
        ["git", "show", ":guide.md"], cwd=repo, capture_output=True, text=True
    ).stdout
    assert staged == "ssh user@192.0.2.9\n"
    assert _run(repo, "--staged").returncode == 0


@needs_git
@pytest.mark.unit
def test_fix_does_not_touch_a_file_with_unstaged_changes(tmp_path):
    repo = _repo(tmp_path)
    doc = repo / "guide.md"
    doc.write_text("host 192.168.1.9\n", encoding="utf-8")
    subprocess.run(["git", "add", "guide.md"], cwd=repo, check=True)
    doc.write_text("host 192.168.1.9\nwork in progress\n", encoding="utf-8")

    fix = _run(repo, "--staged", "--fix")
    assert fix.returncode == 1
    assert "unstaged changes" in fix.stdout
    assert doc.read_text(encoding="utf-8") == "host 192.168.1.9\nwork in progress\n"


@needs_git
@pytest.mark.unit
def test_a_missing_private_map_is_reported_not_silent(tmp_path):
    repo = _repo(tmp_path)
    (repo / "bin" / "docs_anonymize_map.private").unlink()
    (repo / "guide.md").write_text("nothing internal\n", encoding="utf-8")
    subprocess.run(["git", "add", "guide.md"], cwd=repo, check=True)

    result = _run(repo, "--staged")
    assert result.returncode == 0
    assert "NOT checked" in result.stderr
