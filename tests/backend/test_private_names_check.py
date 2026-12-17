"""bin/check_private_names.py — no real person's name in any committed file.

Each rule is tested in both directions: the name is found, and a value that
only looks similar is left alone. A check that flagged everything would pass
the first half and block every commit.
"""
import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "bin" / "check_private_names.py"
_spec = importlib.util.spec_from_file_location("check_private_names", _SCRIPT)
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

PATTERN = check.build_pattern(["Doe", "jdoe"])


@pytest.mark.unit
@pytest.mark.parametrize(
    "line",
    [
        'name="Jane Doe"',
        "the Does live here",          # plural
        "DOE in capitals",
        "user jdoe@host",
        "/home/jdoe/file",
        "Does-Haus",
    ],
)
def test_a_name_is_found(line):
    assert check.has_name(line, PATTERN)


@pytest.mark.unit
@pytest.mark.parametrize(
    "line",
    [
        "nothing here",
        "github.com/ejdoe/repo",        # inside a longer word
        "Macdoe is another word",
        "x = 1doe",
        'name="Jane Doe"  # anonymize-ok',
    ],
)
def test_similar_values_and_marked_lines_are_left_alone(line):
    assert not check.has_name(line, PATTERN)


@pytest.mark.unit
def test_an_empty_list_matches_nothing():
    assert check.build_pattern([]) is None
    assert not check.has_name("Jane Doe", check.build_pattern([]))


@pytest.mark.unit
def test_comments_and_blank_lines_in_the_list_are_not_names(tmp_path):
    path = tmp_path / "names"
    path.write_text("# the family\n\nDoe\n  jdoe  \n", encoding="utf-8")
    assert check.load_names(path) == ["Doe", "jdoe"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("tests/backend/test_x.py", True),
        ("src/backend/services/a.py", True),
        ("docs/FEATURES.md", True),
        ("CHANGELOG.md", True),
        ("k8s/configmap.yaml", True),
        ("CLAUDE.md", False),
        (".claude/rules/deploy.md", False),
        ("src/backend/vendor/x/a.js", False),
        ("tests/frontend/react/node_modules/a/b.js", False),
    ],
)
def test_scope_is_every_file_but_instructions_and_vendored_code(path, expected):
    assert check.is_checked(path) is expected


@pytest.mark.unit
def test_added_lines_carry_the_line_number_of_the_new_file():
    diff = (
        "diff --git a/f b/f\n--- a/f\n+++ b/f\n"
        "@@ -2,0 +3,2 @@\n+first\n+second\n"
        "@@ -9 +11 @@\n-old\n+third\n"
    )
    assert check.added_lines(diff) == [(3, "first"), (4, "second"), (11, "third")]


# The command-line tests drive a real git repository. The backend test container
# ships without git; the tool only ever runs next to one (a commit hook), so
# these run wherever commits are made and are skipped in the container.
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed here")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.org")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "private_names.private").write_text("Doe\n", encoding="utf-8")
    return tmp_path


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["python3", str(_SCRIPT), *args], cwd=repo, capture_output=True, text=True
    )


@needs_git
@pytest.mark.unit
def test_a_staged_name_in_a_test_file_blocks_and_is_not_printed(tmp_path):
    repo = _repo(tmp_path)
    (repo / "test_x.py").write_text('a = 1\nname = "Jane Doe"\n', encoding="utf-8")
    _git(repo, "add", "test_x.py")

    result = _run(repo, "--staged")
    assert result.returncode == 1
    assert "test_x.py:2: private name" in result.stdout
    assert "Doe" not in result.stdout + result.stderr

    # Negative control: the same commit without the name passes.
    (repo / "test_x.py").write_text('a = 1\nname = "Jane Roe"\n', encoding="utf-8")
    _git(repo, "add", "test_x.py")
    assert _run(repo, "--staged").returncode == 0


@needs_git
@pytest.mark.unit
def test_a_commit_is_judged_by_what_it_adds_not_by_what_the_file_holds(tmp_path):
    repo = _repo(tmp_path)
    (repo / "old.py").write_text('legacy = "Doe"\n', encoding="utf-8")
    _git(repo, "add", "old.py")
    _git(repo, "commit", "-q", "-m", "legacy")

    (repo / "old.py").write_text('legacy = "Doe"\nnew = 1\n', encoding="utf-8")
    _git(repo, "add", "old.py")
    assert _run(repo, "--staged").returncode == 0

    # The audit over the whole tree still finds the old line.
    audit = _run(repo)
    assert audit.returncode == 1
    assert "old.py:1: private name" in audit.stdout


@needs_git
@pytest.mark.unit
def test_a_name_in_a_file_name_is_found(tmp_path):
    repo = _repo(tmp_path)
    (repo / "invoice-doe.txt").write_text("nothing\n", encoding="utf-8")
    _git(repo, "add", "invoice-doe.txt")

    result = _run(repo, "--staged")
    assert result.returncode == 1
    assert "(file name)" in result.stdout


@needs_git
@pytest.mark.unit
def test_instructions_and_binary_files_are_skipped(tmp_path):
    repo = _repo(tmp_path)
    (repo / "CLAUDE.md").write_text("path of Doe\n", encoding="utf-8")
    (repo / "blob.bin").write_bytes(b"\xff\xfe Doe \x00\x01")
    _git(repo, "add", "CLAUDE.md", "blob.bin")

    assert _run(repo, "--staged").returncode == 0
    assert _run(repo).returncode == 0


@needs_git
@pytest.mark.unit
def test_a_missing_list_is_reported_not_silent(tmp_path):
    repo = _repo(tmp_path)
    (repo / "bin" / "private_names.private").unlink()
    (repo / "a.py").write_text('x = "Doe"\n', encoding="utf-8")
    _git(repo, "add", "a.py")

    result = _run(repo, "--staged")
    assert result.returncode == 0
    assert "NOT checked" in result.stderr
