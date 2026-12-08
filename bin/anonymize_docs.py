#!/usr/bin/env python3
"""Keep the Markdown documentation free of internal details.

The documentation is public; the deployment it describes is not. This tool
replaces internal details (private network addresses, home-directory paths,
and whatever the private map names) with neutral values, or reports them.

    bin/anonymize_docs.py                 # check every tracked doc, exit 1 on a finding
    bin/anonymize_docs.py --fix           # rewrite the files in place
    bin/anonymize_docs.py --staged --fix  # what the pre-commit hook runs
    bin/anonymize_docs.py FILE...         # only these files

Two sources of rules:

* Built in, generic: ``192.168.x.y`` is mapped into the documentation ranges
  of RFC 5737, and ``/Users/<name>/`` becomes ``~/``. The ``10.x`` and
  ``172.16-31.x`` ranges are left alone on purpose: in these docs they are
  container and pod networks (Docker's default bridge, cluster CIDRs) and
  placeholders, not somebody's home network.
* ``bin/docs_anonymize_map.private`` (gitignored): one ``internal<TAB>neutral``
  pair per line for the names of THIS deployment — hosts, cluster, accounts.
  The real names must never be committed, so they cannot live in this file.
  A worktree without its own copy uses the one of the main checkout.

Scope: tracked ``*.md`` files, except the ones in ``EXCLUDED``. Code, manifests
and the agent instructions keep the real values because they are functional
there. A line that must keep a matching value on purpose carries the marker
``anonymize-ok``.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ALLOW_MARKER = "anonymize-ok"
PRIVATE_MAP_NAME = "bin/docs_anonymize_map.private"

# Not documentation in the sense of this tool: agent instructions need the real
# values to work, changelogs are a record, vendored files are not ours.
EXCLUDED = (
    "CLAUDE.md",
    ".claude/",
    "CHANGELOG",
    "src/backend/vendor/",
    "node_modules/",
)

_OCTET = r"(?:25[0-5]|2[0-4]\d|1?\d?\d)"
# Not the tail of a longer number or of a longer dotted number ("1192.168.1.5",
# "7.192.168.1.5"), but fine after a sentence's full stop or a host label.
_NOT_IN_NUMBER = r"(?<!\d)(?<!\d\.)"
_END_OF_ADDRESS = r"(?![\d]|\.\d)"
_NAME = r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*"

# (pattern, replacement) — the main LAN and every other subnet land in different
# RFC 5737 blocks; the host part is kept so two machines stay distinguishable.
_BUILTIN: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(rf"{_NOT_IN_NUMBER}192\.168\.1\.({_OCTET}){_END_OF_ADDRESS}"), r"192.0.2.\1"),
    (re.compile(rf"{_NOT_IN_NUMBER}192\.168\.{_OCTET}\.({_OCTET}){_END_OF_ADDRESS}"), r"198.51.100.\1"),
    # A home directory, with or without something after it. The left boundary
    # keeps an API path such as /api/v2/Users/42 out of it.
    (re.compile(rf"(?<![\w.~-])/Users/{_NAME}"), "~"),
)


class PrivateMap:
    """The names of this deployment and their neutral replacements.

    All names are matched in ONE pass, so a replacement is never fed to the
    next rule. A name only matches as a whole word, in any letter case, and not
    as the owner in a GitHub address: rewriting that would break a working link.
    """

    def __init__(self, pairs: list[tuple[str, str]]):
        # Longest first, so that a longer name wins over a name it contains.
        self.pairs = sorted(pairs, key=lambda pair: len(pair[0]), reverse=True)
        self._neutral = {internal.lower(): neutral for internal, neutral in self.pairs}
        self._pattern: re.Pattern[str] | None = None
        if self.pairs:
            names = "|".join(re.escape(internal) for internal, _ in self.pairs)
            self._pattern = re.compile(
                rf"(?<![A-Za-z0-9])(?<!github\.com/)(?:{names})(?![A-Za-z0-9])", re.IGNORECASE
            )
            for internal, neutral in self.pairs:
                # Otherwise every run would rewrite its own output again.
                if self._pattern.search(neutral):
                    raise ValueError(
                        f"neutral value {neutral!r} (for {internal!r}) still contains an "
                        "internal name — a second run would change it again"
                    )

    def apply(self, line: str) -> str:
        if self._pattern is None:
            return line
        return self._pattern.sub(lambda m: self._neutral[m.group(0).lower()], line)


NO_PRIVATE_MAP = PrivateMap([])


def load_private_map(path: Path) -> PrivateMap:
    """Read ``internal<TAB>neutral`` pairs; blank lines and ``#`` comments are skipped."""
    pairs: list[tuple[str, str]] = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "\t" not in raw:
            raise ValueError(f"{path}:{number}: expected 'internal<TAB>neutral'")
        internal, neutral = (part.strip() for part in raw.split("\t", 1))
        if not internal:
            raise ValueError(f"{path}:{number}: empty internal value")
        pairs.append((internal, neutral))
    return PrivateMap(pairs)


def anonymize_line(line: str, private_map: PrivateMap = NO_PRIVATE_MAP) -> str:
    if ALLOW_MARKER in line:
        return line
    for pattern, replacement in _BUILTIN:
        line = pattern.sub(replacement, line)
    return private_map.apply(line)


def anonymize_text(text: str, private_map: PrivateMap = NO_PRIVATE_MAP) -> tuple[str, list[int]]:
    """Return the anonymised text and the 1-based numbers of the lines that changed.

    Line endings are kept exactly as they are.
    """
    changed: list[int] = []
    out: list[str] = []
    for number, line in enumerate(text.splitlines(keepends=True), start=1):
        new = anonymize_line(line, private_map)
        if new != line:
            changed.append(number)
        out.append(new)
    return "".join(out), changed


def is_documentation(path: str) -> bool:
    if not path.endswith(".md"):
        return False
    return not any(path.startswith(prefix) or f"/{prefix}" in path for prefix in EXCLUDED)


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


def _git_bytes(*args: str, cwd: Path) -> bytes:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True).stdout


def find_private_map(root: Path) -> Path | None:
    own = root / PRIVATE_MAP_NAME
    if own.is_file():
        return own
    # The first entry of the worktree list is the main checkout.
    for line in _git("worktree", "list", "--porcelain", cwd=root).splitlines():
        if line.startswith("worktree "):
            candidate = Path(line[len("worktree "):]) / PRIVATE_MAP_NAME
            return candidate if candidate.is_file() else None
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("files", nargs="*", help="only these files (default: every tracked doc)")
    parser.add_argument("--fix", action="store_true", help="rewrite instead of reporting")
    parser.add_argument("--staged", action="store_true", help="only the docs staged for commit")
    args = parser.parse_args(argv)

    root = Path(_git("rev-parse", "--show-toplevel", cwd=Path.cwd()).strip())
    map_path = find_private_map(root)
    private_map = load_private_map(map_path) if map_path else NO_PRIVATE_MAP

    if args.staged:
        names = _git("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z", cwd=root).split("\0")
    elif args.files:
        names = [str(Path(f).resolve().relative_to(root)) for f in args.files]
    else:
        names = _git("ls-files", "-z", "*.md", cwd=root).split("\0")
    names = [n for n in names if n and is_documentation(n)]

    findings = 0
    blocked = 0
    for name in names:
        path = root / name
        if path.is_symlink():
            continue  # the target is checked under its own name, or is not ours
        if args.staged:
            # The commit takes the INDEX, not the working tree.
            raw = _git_bytes("show", f":{name}", cwd=root)
            partly_staged = bool(_git("diff", "--name-only", "--", f":(literal){name}", cwd=root).strip())
        else:
            if not path.is_file():
                continue
            raw = path.read_bytes()
            partly_staged = False
        try:
            # Bytes in, bytes out: no newline translation, a CRLF file stays CRLF.
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            print(f"⚠ {name}: not UTF-8 — NOT checked", file=sys.stderr)
            continue
        new, changed = anonymize_text(text, private_map)
        if not changed:
            continue
        findings += len(changed)
        if args.fix and not partly_staged:
            path.write_bytes(new.encode("utf-8"))
            if args.staged:
                _git("add", "--", f":(literal){name}", cwd=root)
            print(f"anonymised {name}: line {', '.join(map(str, changed))}")
            continue
        if args.fix:
            blocked += 1
            print(f"{name}: internal detail on line {', '.join(map(str, changed))}, "
                  "but the file also has unstaged changes — stage or fix it by hand")
        else:
            for number in changed:
                print(f"{name}:{number}: internal detail")

    if map_path is None:
        # A check that did not run must not read as a pass.
        print(f"⚠ {PRIVATE_MAP_NAME} not found — only the generic rules ran; "
              "the names of this deployment were NOT checked", file=sys.stderr)
    if args.fix:
        return 1 if blocked else 0
    if findings:
        print(f"\n{findings} line(s) with internal details. Run: bin/anonymize_docs.py --fix",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
