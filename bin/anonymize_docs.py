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
_NOT_IN_NUMBER = r"(?<![\d.])"
_END_OF_ADDRESS = r"(?![\d]|\.\d)"

# (pattern, replacement) — the main LAN and every other subnet land in different
# RFC 5737 blocks; the host part is kept so two machines stay distinguishable.
_BUILTIN: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(rf"{_NOT_IN_NUMBER}192\.168\.1\.({_OCTET}){_END_OF_ADDRESS}"), r"192.0.2.\1"),
    (re.compile(rf"{_NOT_IN_NUMBER}192\.168\.{_OCTET}\.({_OCTET}){_END_OF_ADDRESS}"), r"198.51.100.\1"),
    (re.compile(r"/Users/[A-Za-z0-9._-]+/"), "~/"),
)


def load_private_map(path: Path) -> list[tuple[str, str]]:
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
    # Longest first, so that a longer name wins over a name it contains.
    pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
    return pairs


def _private_pattern(internal: str) -> re.Pattern[str]:
    # A name must not match inside a longer word or number, and not as the owner
    # in a GitHub address: rewriting that would break a link that works.
    return re.compile(
        rf"(?<![A-Za-z0-9])(?<!github\.com/){re.escape(internal)}(?![A-Za-z0-9])"
    )


def anonymize_line(line: str, private_map: list[tuple[str, str]]) -> str:
    if ALLOW_MARKER in line:
        return line
    for pattern, replacement in _BUILTIN:
        line = pattern.sub(replacement, line)
    for internal, neutral in private_map:
        line = _private_pattern(internal).sub(lambda _m, n=neutral: n, line)
    return line


def anonymize_text(text: str, private_map: list[tuple[str, str]]) -> tuple[str, list[int]]:
    """Return the anonymised text and the 1-based numbers of the lines that changed."""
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
    private_map = load_private_map(map_path) if map_path else []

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
        if args.staged:
            # The commit takes the INDEX, not the working tree.
            text = _git("show", f":{name}", cwd=root)
            partly_staged = bool(_git("diff", "--name-only", "--", name, cwd=root).strip())
        else:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            partly_staged = False
        new, changed = anonymize_text(text, private_map)
        if not changed:
            continue
        findings += len(changed)
        if args.fix and not partly_staged:
            path.write_text(new, encoding="utf-8")
            if args.staged:
                _git("add", "--", name, cwd=root)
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
