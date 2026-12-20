"""The committed dependency lock agrees with the declarations it locks (#1788).

``src/backend/constraints.lock.txt`` is the second ``--constraint`` of every
heavy Dockerfile layer. A requirement added without a lock refresh, or a
specifier tightened past a locked version, is caught by the deploy's lock
parity step (2a) only after a 10-minute build -- or by pip as a
ResolutionImpossible. This file catches both in the normal suite, from the
DECLARATIONS alone (like ``test_async_stack_requirements.py``): an
environment check would be green precisely where it proves nothing.

Every check is a function applied to the real files AND to a mutated copy:
the mutation proves the check can fail.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet

from utils import dependency_lock as dl

pytestmark = [pytest.mark.unit, pytest.mark.backend]

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
_REQUIREMENTS = _BACKEND / "requirements.txt"
_CONSTRAINTS = _BACKEND / "constraints.txt"
_LOCK = _BACKEND / "constraints.lock.txt"
_DOCKERFILE = _BACKEND / "Dockerfile"
_LOCK_FLAG = "--constraint constraints.lock.txt"


def _requirements(text: str) -> list[Requirement]:
    """The requirement lines (comments, options and URL installs left out)."""
    reqs = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        req = Requirement(line)
        if req.url:
            continue  # pinned by archive SHA; a constraint cannot carry a URL
        if req.marker is not None and not req.marker.evaluate():
            continue
        reqs.append(req)
    return reqs


def missing_from_lock(requirements_text: str, lock_text: str) -> list[str]:
    locked = dl.parse(lock_text)
    return [r.name for r in _requirements(requirements_text) if dl.normalize(r.name) not in locked]


def unsatisfied_pins(declaration_text: str, lock_text: str) -> list[str]:
    """Lock entries whose version the declaration's specifier does not allow."""
    locked = dl.parse(lock_text)
    bad = []
    for req in _requirements(declaration_text):
        version = locked.get(dl.normalize(req.name))
        if version is None or not req.specifier:
            continue
        if not SpecifierSet(str(req.specifier)).contains(version, prereleases=True):
            bad.append(f"{req.name}: locked {version}, declared {req.specifier}")
    return bad


def lock_problems(lock_text: str) -> list[str]:
    problems = []
    try:
        locked = dl.parse(lock_text)
    except dl.LockError as exc:
        return [str(exc)]
    if not lock_text.startswith(dl.HEADER_FIRST_LINE + "\n"):
        problems.append("the generated header is missing")
    source = dl.source_of(lock_text)
    if not source:
        problems.append("no '# source:' line")
    elif "/" in source:
        problems.append(f"the source names a path: {source!r}")
    if re.search(r"https?://", lock_text):
        problems.append("a URL in the lock")
    if not locked:
        problems.append("no entries")
    return problems


def _instructions(dockerfile_text: str) -> list[str]:
    """Logical Dockerfile instructions: continuation lines joined, comments dropped."""
    out, current = [], ""
    for raw in dockerfile_text.splitlines():
        line = raw.strip()
        if line.startswith("#") and not current:
            continue
        if line.startswith("#"):
            continue  # a comment inside a continued RUN
        if line.endswith("\\"):
            current += line[:-1] + " "
            continue
        current += line
        if current.strip():
            out.append(" ".join(current.split()))
        current = ""
    return out


def dockerfile_problems(dockerfile_text: str) -> list[str]:
    problems = []
    instructions = _instructions(dockerfile_text)
    copy_at = next(
        (i for i, ins in enumerate(instructions) if ins.startswith("COPY ") and "constraints.lock.txt" in ins), None
    )
    installs = [
        (i, ins) for i, ins in enumerate(instructions)
        if ins.startswith("RUN ") and "pip install" in ins
        and "--upgrade pip" not in ins and "--no-deps" not in ins
    ]
    if copy_at is None:
        problems.append("no COPY of constraints.lock.txt")
    if len(installs) < 4:
        problems.append(f"expected the 4 locked install layers, found {len(installs)}")
    for i, ins in installs:
        if _LOCK_FLAG not in ins:
            problems.append(f"pip install without {_LOCK_FLAG}: {ins[:90]}")
        if copy_at is not None and copy_at > i:
            problems.append(f"constraints.lock.txt is copied after a locked install: {ins[:90]}")
    return problems


# --- the real files ------------------------------------------------------------


def test_every_requirement_is_in_the_lock():
    assert missing_from_lock(_REQUIREMENTS.read_text(), _LOCK.read_text()) == [], (
        "requirements.txt names packages the lock does not hold -- run bin/refresh-backend-lock.sh --keep"
    )


def test_every_locked_version_satisfies_requirements_and_constraints():
    lock = _LOCK.read_text()
    assert unsatisfied_pins(_REQUIREMENTS.read_text(), lock) == []
    assert unsatisfied_pins(_CONSTRAINTS.read_text(), lock) == []


def test_the_lock_is_a_generated_lock():
    assert lock_problems(_LOCK.read_text()) == []


def test_the_dockerfile_installs_every_heavy_layer_under_the_lock():
    assert dockerfile_problems(_DOCKERFILE.read_text()) == []


# --- the same checks on mutated copies: each must bite ---------------------------


def test_a_new_requirement_without_refresh_is_caught():
    reqs = _REQUIREMENTS.read_text() + "\nbrand-new-pkg>=1\n"
    assert missing_from_lock(reqs, _LOCK.read_text()) == ["brand-new-pkg"]


def test_a_lock_version_outside_the_specifier_is_caught():
    lock = re.sub(r"(?m)^loguru==.*$", "loguru==0.7.1", _LOCK.read_text())
    assert lock != _LOCK.read_text(), "loguru must be locked for this mutation to mean anything"
    assert any(p.startswith("loguru:") for p in unsatisfied_pins(_REQUIREMENTS.read_text(), lock))


def test_a_lock_version_outside_constraints_txt_is_caught():
    lock = re.sub(r"(?m)^transformers==.*$", "transformers==5.0.0", _LOCK.read_text())
    assert any(p.startswith("transformers:") for p in unsatisfied_pins(_CONSTRAINTS.read_text(), lock))


@pytest.mark.parametrize(("mutate", "expected"), [
    (lambda t: t.replace(dl.HEADER_FIRST_LINE + "\n", "", 1), "header"),
    (lambda t: re.sub(r"(?m)^# source: .*$", "# source: registry.example/renfield/backend:x", t), "path"),
    (lambda t: t + "foo @ https://example.invalid/foo.tar.gz\n", "not 'name==version'"),
    (lambda t: re.sub(r"(?m)^# source: .*\n", "", t), "source"),
])
def test_a_hand_edited_lock_is_caught(mutate, expected):
    problems = lock_problems(mutate(_LOCK.read_text()))
    assert any(expected in p for p in problems), problems


def test_a_layer_without_the_lock_constraint_is_caught():
    text = _DOCKERFILE.read_text()
    # Drop the flag from Layer 2 only (the second locked install).
    first = text.index("      --constraint constraints.lock.txt \\\n")
    second = text.index("      --constraint constraints.lock.txt \\\n", first + 1)
    mutated = text[:second] + text[second:].replace("      --constraint constraints.lock.txt \\\n", "", 1)
    problems = dockerfile_problems(mutated)
    assert len(problems) == 1 and "without --constraint constraints.lock.txt" in problems[0], problems


def test_a_dockerfile_without_the_lock_copy_is_caught():
    mutated = _DOCKERFILE.read_text().replace(
        "COPY constraints.txt constraints.lock.txt ./", "COPY constraints.txt ./"
    )
    assert "no COPY of constraints.lock.txt" in dockerfile_problems(mutated)


def test_a_lock_copied_too_late_is_caught():
    text = _DOCKERFILE.read_text().replace(
        "COPY constraints.txt constraints.lock.txt ./", "COPY constraints.txt ./"
    )
    mutated = text.replace("COPY requirements.txt ./", "COPY requirements.txt constraints.lock.txt ./")
    assert any("copied after" in p for p in dockerfile_problems(mutated))
