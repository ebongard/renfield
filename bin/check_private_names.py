#!/usr/bin/env python3
"""Keep the names of real people out of EVERY committed file.

``bin/anonymize_docs.py`` rewrites the Markdown documentation only: in code and
manifests a host name or an address is functional and must stay. The name of a
real person is functional nowhere — not in a test fixture, not in a comment,
not in an example sentence — so this check covers every text file.

    bin/check_private_names.py --staged   # the lines a commit ADDS (pre-commit hook)
    bin/check_private_names.py            # every tracked file (audit)
    bin/check_private_names.py FILE...    # only these files

It reports and fails; it never rewrites. Replacing a name in code can change
what a test asserts, so that stays a decision of whoever commits.

The names come from ``bin/private_names.private`` (gitignored, one name per
line, ``#`` comments). They must never be committed, so they cannot live in
this file. A worktree without its own copy uses the one of the main checkout.
Run from another repository (a plugin), it uses the list of the core checkout
the script itself lives in. The report names file and line, never the name itself.

A name matches in any letter case at the start of a word; what follows is
free, so a plural or genitive ending is caught as well. It does not match
inside a longer word (the owner in the repository address stays untouched). A
line that must keep a name on purpose carries the marker ``anonymize-ok``.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ALLOW_MARKER = "anonymize-ok"
NAMES_FILE = "bin/private_names.private"

# Agent instructions carry real paths to work, vendored files are not ours.
EXCLUDED = (
    "CLAUDE.md",
    ".claude/",
    "src/backend/vendor/",
    "node_modules/",
)

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def build_pattern(names: list[str]) -> re.Pattern[str] | None:
    names = sorted({n for n in names if n}, key=len, reverse=True)
    if not names:
        return None
    alternatives = "|".join(re.escape(n) for n in names)
    return re.compile(rf"(?<![A-Za-z0-9])(?:{alternatives})", re.IGNORECASE)


def load_names(path: Path) -> list[str]:
    names = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            names.append(line)
    return names


def has_name(line: str, pattern: re.Pattern[str] | None) -> bool:
    if pattern is None or ALLOW_MARKER in line:
        return False
    return pattern.search(line) is not None


def is_checked(path: str) -> bool:
    return not any(path.startswith(prefix) or f"/{prefix}" in path for prefix in EXCLUDED)


def added_lines(diff: str) -> list[tuple[int, str]]:
    """The (new line number, text) of every line a unified diff adds."""
    out: list[tuple[int, str]] = []
    number = 0
    in_hunk = False
    for line in diff.splitlines():
        hunk = _HUNK.match(line)
        if hunk:
            number = int(hunk.group(1))
            in_hunk = True
        elif not in_hunk:
            continue  # file header ("+++ b/...") is not content
        elif line.startswith("+"):
            out.append((number, line[1:]))
            number += 1
        elif line.startswith(" "):
            number += 1
    return out


def _git(*args: str, cwd: Path) -> bytes:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True).stdout


def _names_file_of_checkout(root: Path) -> Path | None:
    own = root / NAMES_FILE
    if own.is_file():
        return own
    # The first entry of the worktree list is the main checkout.
    for line in _git("worktree", "list", "--porcelain", cwd=root).decode().splitlines():
        if line.startswith("worktree "):
            candidate = Path(line[len("worktree "):]) / NAMES_FILE
            return candidate if candidate.is_file() else None
    return None


def find_names_file(root: Path, script_dir: Path | None = None) -> Path | None:
    """The list of the repository checked, else the one of the core checkout this
    script lives in: a plugin repository has no list of its own, and its commits
    are checked against the core's."""
    found = _names_file_of_checkout(root)
    if found is not None or script_dir is None:
        return found
    try:
        core = Path(_git("rev-parse", "--show-toplevel", cwd=script_dir).decode().strip())
    except subprocess.CalledProcessError:
        return None  # the script was copied out of any checkout
    if core.resolve() == root.resolve():
        return None
    return _names_file_of_checkout(core)


def _split(raw: bytes) -> list[str]:
    return [n for n in raw.decode("utf-8", "surrogateescape").split("\0") if n]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("files", nargs="*", help="only these files (default: every tracked file)")
    parser.add_argument("--staged", action="store_true", help="only the lines staged for commit")
    args = parser.parse_args(argv)

    root = Path(_git("rev-parse", "--show-toplevel", cwd=Path.cwd()).decode().strip())
    names_path = find_names_file(root, Path(__file__).resolve().parent)
    if names_path is None:
        # A check that did not run must not read as a pass.
        print(f"⚠ {NAMES_FILE} not found — private names were NOT checked", file=sys.stderr)
        return 0
    pattern = build_pattern(load_names(names_path))

    findings: list[tuple[str, int]] = []
    if args.staged:
        staged = _split(_git("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z", cwd=root))
        for name in staged:
            if not is_checked(name):
                continue
            diff = _git("diff", "--cached", "-U0", "--no-color", "--no-ext-diff",
                        "--", f":(literal){name}", cwd=root)
            for number, text in added_lines(diff.decode("utf-8", "replace")):
                if has_name(text, pattern):
                    findings.append((name, number))
            # A name in the path is a name in the commit too.
            if has_name(name, pattern):
                findings.append((name, 0))
    else:
        if args.files:
            names = [str(Path(f).resolve().relative_to(root)) for f in args.files]
        else:
            names = _split(_git("ls-files", "-z", cwd=root))
        for name in names:
            path = root / name
            if not is_checked(name) or path.is_symlink() or not path.is_file():
                continue
            try:
                text = path.read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                continue  # binary: nothing a reader could find a name in
            for number, line in enumerate(text.splitlines(), start=1):
                if has_name(line, pattern):
                    findings.append((name, number))
            if has_name(name, pattern):
                findings.append((name, 0))

    for name, number in findings:
        where = f"{name}:{number}" if number else f"{name} (file name)"
        print(f"{where}: private name")
    if findings:
        print(f"\n{len(findings)} place(s) with a private name. Replace it with an invented "
              f"one, or mark the line '{ALLOW_MARKER}' if it must stay.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
