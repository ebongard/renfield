"""The 5090 host keeps every NVIDIA driver package out of unattended-upgrades (#1717).

On 2026-12-04 unattended-upgrades replaced the NVIDIA userspace libraries while
the old kernel module stayed loaded; every new GPU container then failed with
"Driver/library version mismatch". ``deploy/cuda-host/52unattended-upgrades-no-nvidia``
blacklists the driver packages so they move only in a planned window.

There is no apt on the build box, so this test re-implements the two things
that decide whether the snippet works:

* the apt.conf list syntax of the one ``Package-Blacklist`` block, and
* unattended-upgrades' matching rule: every entry is a Python regex applied
  with ``re.match`` to the package name -- anchored at the start (a prefix
  match), neither a full match nor a search.

It then checks a realistic set of package names of one driver series against
the entries (every one covered), a set of unrelated packages (none covered,
incl. the kernel itself and the kernel-ABI-bound precompiled modules, which
are deliberately left out), and that the README's manual upgrade command names
every entry except the repo-dependent ``cuda-drivers`` (named in a note).
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

_REPO = Path(__file__).resolve().parents[2]
_HOST_DIR = _REPO / "deploy" / "cuda-host"
_SNIPPET = _HOST_DIR / "52unattended-upgrades-no-nvidia"
_README = _HOST_DIR / "README.md"

_BLOCK_RE = re.compile(
    r"Unattended-Upgrade::Package-Blacklist\s*\{(?P<body>[^{}]*)\}\s*;"
)
_ENTRY_RE = re.compile(r'\s*"(?P<value>[^"]*)"\s*;')

# Public Ubuntu package names of one driver series (580): driver metas, utils,
# DKMS + kernel parts, userspace libraries, X driver, container toolkit and the
# CUDA-repo meta package. Every one must be blacklisted.
_DRIVER_PACKAGES = (
    "nvidia-driver-580",
    "nvidia-driver-580-open",
    "nvidia-utils-580",
    "nvidia-compute-utils-580",
    "nvidia-dkms-580",
    "nvidia-dkms-580-open",
    "nvidia-kernel-common-580",
    "nvidia-kernel-source-580",
    "nvidia-kernel-source-580-open",
    "nvidia-firmware-580-580.196",
    "nvidia-headless-no-dkms-580",
    "libnvidia-compute-580",
    "libnvidia-gl-580",
    "libnvidia-extra-580",
    "libnvidia-decode-580",
    "libnvidia-encode-580",
    "libnvidia-fbc1-580",
    "libnvidia-cfg1-580",
    "libnvidia-common-580",
    "libnvidia-gpucomp-580",
    "xserver-xorg-video-nvidia-580",
    "nvidia-container-toolkit",
    "nvidia-container-toolkit-base",
    "libnvidia-container1",
    "libnvidia-container-tools",
    "cuda-drivers",
    "cuda-drivers-580",
)

# Must keep upgrading unattended. The kernel keeps its security updates
# (blacklisting it is an owner decision, README); the precompiled
# linux-*-nvidia-* modules are bound to the kernel ABI and must move together
# with linux-image-*.
_UNRELATED_PACKAGES = (
    "linux-image-generic",
    "linux-generic",
    "linux-headers-generic",
    "linux-image-6.8.0-151-generic",
    "linux-headers-6.8.0-151-generic",
    "linux-modules-6.8.0-151-generic",
    "dkms",
    "docker-ce",
    "containerd.io",
    "openssl",
    "libc6",
    "cuda-toolkit-12-8",
    "linux-modules-nvidia-580-generic",
    "linux-objects-nvidia-580-generic",
    "linux-signatures-nvidia-580-generic",
)


class SnippetSyntaxError(ValueError):
    """The snippet is not one well-formed Package-Blacklist block."""


def _strip_comments(text: str) -> str:
    return "\n".join(line.split("//", 1)[0] for line in text.splitlines())


def _parse_blacklist(text: str) -> list[str]:
    """Return the entries of the single ``Package-Blacklist`` block.

    Raises ``SnippetSyntaxError`` on anything apt would reject or read
    differently: no or several blocks, a missing ``};``, an unquoted entry or
    an entry without its ``;``.
    """
    code = _strip_comments(text)
    blocks = list(_BLOCK_RE.finditer(code))
    if len(blocks) != 1:
        raise SnippetSyntaxError(f"expected exactly one closed block, found {len(blocks)}")
    if code.count("Package-Blacklist") != 1:
        raise SnippetSyntaxError("Package-Blacklist named outside its one closed block")
    if _BLOCK_RE.sub("", code).strip():
        raise SnippetSyntaxError("text outside the block")
    body = blocks[0].group("body")
    entries: list[str] = []
    pos = 0
    while body[pos:].strip():
        m = _ENTRY_RE.match(body, pos)
        if m is None:
            raise SnippetSyntaxError(f"malformed entry near {body[pos:].strip()[:40]!r}")
        entries.append(m.group("value"))
        pos = m.end()
    return entries


def _blacklisted(pkg: str, patterns: list[str]) -> bool:
    """unattended-upgrades' ``is_pkgname_in_blacklist``: ``re.match`` per entry."""
    return any(re.match(p, pkg) for p in patterns)


def _uncovered(packages, patterns: list[str]) -> list[str]:
    return [p for p in packages if not _blacklisted(p, patterns)]


def _read(path: Path) -> str:
    assert path.is_file(), f"incomplete copy: {path} is missing (rsync deploy/ too)"
    return path.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def patterns() -> list[str]:
    return _parse_blacklist(_read(_SNIPPET))


# Entries whose packages exist only in a repository the host may not have. A
# glob for them in the manual command matches nothing there, and apt-get aborts
# the WHOLE command with "Unable to locate package" -- so the README names them
# in a note instead of in the command.
_REPO_DEPENDENT_ENTRIES = frozenset({"cuda-drivers"})


def _upgrade_globs(pats: list[str]) -> list[str]:
    """The shell glob the manual upgrade command must carry for each entry."""
    return [f"'{p}*'" for p in pats if p not in _REPO_DEPENDENT_ENTRIES]


def _upgrade_command_lines(readme: str) -> list[str]:
    lines = [ln for ln in readme.splitlines() if "apt-get" in ln and "--only-upgrade" in ln]
    assert lines, "README has no manual 'apt-get … --only-upgrade' command"
    return lines


def _missing_globs(readme: str, pats: list[str]) -> list[str]:
    lines = _upgrade_command_lines(readme)
    return [g for g in _upgrade_globs(pats) if not all(g in ln for ln in lines)]


def _repo_dependent_problems(readme: str, pats: list[str]) -> list[str]:
    """Each repo-dependent entry: out of the command, but named with its condition."""
    problems = []
    command = " ".join(_upgrade_command_lines(readme))
    for p in pats:
        if p not in _REPO_DEPENDENT_ENTRIES:
            continue
        glob = f"'{p}*'"
        if glob in command:
            problems.append(f"{glob} in the command")
        if glob not in readme or "Unable to locate package" not in readme:
            problems.append(f"{glob} not documented as optional")
    return problems


# --- the snippet --------------------------------------------------------------


def test_snippet_parses_as_one_blacklist_block(patterns):
    assert patterns == ["nvidia-", "libnvidia-", "xserver-xorg-video-nvidia-", "cuda-drivers"]
    for p in patterns:
        re.compile(p)


@pytest.mark.parametrize("pkg", _DRIVER_PACKAGES)
def test_all_driver_packages_are_blacklisted(pkg, patterns):
    assert _blacklisted(pkg, patterns), f"{pkg} would still upgrade unattended"


@pytest.mark.parametrize("pkg", _UNRELATED_PACKAGES)
def test_unrelated_packages_stay_upgradable(pkg, patterns):
    assert not _blacklisted(pkg, patterns), f"{pkg} is blacklisted but must keep upgrading"


# --- negative controls: the checks above can fail ------------------------------


def test_matcher_is_prefix_anchored():
    # With re.search semantics "nvidia-" alone would cover libnvidia-* and the
    # coverage test would pass without the libnvidia- entry.
    assert not _blacklisted("libnvidia-gl-580", ["nvidia-"])
    assert not _blacklisted("linux-modules-nvidia-580-generic", ["nvidia-"])
    assert _blacklisted("nvidia-utils-580", ["nvidia-"])


def test_coverage_check_catches_a_missing_pattern(patterns):
    without_lib = [p for p in patterns if p != "libnvidia-"]
    missing = _uncovered(_DRIVER_PACKAGES, without_lib)
    expected = [p for p in _DRIVER_PACKAGES if p.startswith("libnvidia-")]
    assert expected and missing == expected
    # The pre-#1717 single-pattern idea is caught too.
    assert _uncovered(_DRIVER_PACKAGES, ["nvidia-"])


def test_unrelated_check_catches_a_catch_all():
    assert _uncovered(_UNRELATED_PACKAGES, [".*"]) == []
    assert _uncovered(_UNRELATED_PACKAGES, ["linux-"]) != list(_UNRELATED_PACKAGES)


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(
            'Unattended-Upgrade::Package-Blacklist {\n "nvidia-"\n};\n', id="entry-without-semicolon"
        ),
        pytest.param('Unattended-Upgrade::Package-Blacklist {\n "nvidia-";\n', id="block-not-closed"),
        pytest.param(
            'Unattended-Upgrade::Package-Blacklist {\n "nvidia-";\n}\n', id="block-without-semicolon"
        ),
        pytest.param('Unattended-Upgrade::Package-Blacklist {\n nvidia-;\n};\n', id="unquoted-entry"),
        pytest.param("// only a comment\n", id="no-block"),
        pytest.param(
            'Unattended-Upgrade::Package-Blacklist { "a"; };\n'
            'Unattended-Upgrade::Package-Blacklist { "b"; };\n',
            id="two-blocks",
        ),
        pytest.param(
            'Unattended-Upgrade::Package-Blacklist { "a"; };\nAPT::Foo "1";\n', id="text-outside"
        ),
    ],
)
def test_parser_rejects_malformed_snippet(text):
    with pytest.raises(SnippetSyntaxError):
        _parse_blacklist(text)


def test_parser_ignores_quoted_names_in_comments():
    text = '// "linux-modules-nvidia-" stays out\nUnattended-Upgrade::Package-Blacklist {\n "a-"; // x\n};\n'
    assert _parse_blacklist(text) == ["a-"]


# --- the README ---------------------------------------------------------------


def test_readme_documents_install_and_manual_upgrade(patterns):
    readme = _read(_README)
    for needle in (_SNIPPET.name, "/etc/apt/apt.conf.d/", "dkms status", "initrd", "--dry-run"):
        assert needle in readme, f"README does not mention {needle!r}"
    assert _missing_globs(readme, patterns) == []


def test_readme_check_catches_a_missing_glob(patterns):
    readme = _read(_README).replace(" 'libnvidia-*'", "")
    assert _missing_globs(readme, patterns) == ["'libnvidia-*'"]


def test_readme_keeps_repo_dependent_globs_out_of_the_command(patterns):
    assert _repo_dependent_problems(_read(_README), patterns) == []


def test_repo_dependent_check_catches_the_glob_in_the_command(patterns):
    # Negative control: the pre-fix command carried 'cuda-drivers*' and aborted
    # on a host without the CUDA repo.
    readme = _read(_README).replace(
        "'xserver-xorg-video-nvidia-*'`", "'xserver-xorg-video-nvidia-*' 'cuda-drivers*'`", 1
    )
    assert _repo_dependent_problems(readme, patterns) == ["'cuda-drivers*' in the command"]
    # ...and a README that drops the note is caught too.
    no_note = _read(_README).replace("'cuda-drivers*'", "")
    assert _repo_dependent_problems(no_note, patterns) == ["'cuda-drivers*' not documented as optional"]


# --- edge cases: apt must read the file, entries must be plain prefixes ---------

# apt.conf(5): apt.conf.d reads only names made of alphanumerics, '-', '_' and
# '.', with no extension or the extension "conf"; anything else is skipped
# (silently for e.g. "~" or ".dpkg-old"), and the blacklist would never load.
_CONFD_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")


def _apt_reads_confd_name(name: str) -> bool:
    if not _CONFD_NAME_RE.fullmatch(name):
        return False
    return "." not in name or name.endswith(".conf")


# A plain package-name prefix: no regex metacharacter that would widen the match.
_LITERAL_PREFIX_RE = re.compile(r"[a-z0-9][a-z0-9+-]*")


def test_snippet_filename_is_read_by_apt():
    assert _apt_reads_confd_name(_SNIPPET.name)


@pytest.mark.parametrize(
    "name, read",
    [
        ("50unattended-upgrades", True),
        ("52no-nvidia.conf", True),
        ("52no-nvidia.txt", False),
        ("52no-nvidia~", False),
        ("52no-nvidia.dpkg-old", False),
        ("52 no nvidia", False),
    ],
)
def test_confd_name_rule_can_fail(name, read):
    assert _apt_reads_confd_name(name) is read


def test_entries_are_plain_literal_prefixes(patterns):
    assert len(set(patterns)) == len(patterns), "duplicate entry"
    bad = [p for p in patterns if not _LITERAL_PREFIX_RE.fullmatch(p)]
    assert bad == [], f"entries with regex metacharacters or empty: {bad}"


def test_empty_or_wildcard_entry_would_blacklist_everything():
    # Negative control for the literal-prefix guard: an empty string parses as
    # a valid apt value, and re.match("", name) matches every package - the
    # host would stop receiving security updates altogether.
    assert _parse_blacklist('Unattended-Upgrade::Package-Blacklist { ""; };\n') == [""]
    assert _uncovered(_UNRELATED_PACKAGES, [""]) == []
    for bad in ("", ".*", "nvidia.*", "lib.?nvidia-"):
        assert not _LITERAL_PREFIX_RE.fullmatch(bad), bad


def test_parser_rejects_a_clear_directive():
    # "#clear" in a later file wipes the list; outside a comment it is text
    # outside the block and must be refused.
    text = (
        "#clear Unattended-Upgrade::Package-Blacklist;\n"
        'Unattended-Upgrade::Package-Blacklist { "a-"; };\n'
    )
    with pytest.raises(SnippetSyntaxError):
        _parse_blacklist(text)


def test_readme_file_table_lists_the_snippet():
    rows = [ln for ln in _read(_README).splitlines() if ln.startswith("|")]
    assert any(f"`{_SNIPPET.name}`" in ln for ln in rows)
