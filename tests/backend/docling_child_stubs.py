"""Stand-ins for the Docling child process of ``services/docling_conversion.py``.

Module-level functions in a module of their own: a spawned child imports them
by name, and it must not import Docling or a test module (#1828)."""
import os
import time


def init() -> None:
    """No converters to build."""


def echo(kind: str, file_path: str) -> dict:
    """A conversion that returns at once -- what a DoclingDocument round trip looks like."""
    return {"kind": kind, "file_path": file_path, "pid": os.getpid()}


def hang(kind: str, file_path: str) -> None:
    """A pathological PDF: the conversion never returns on its own.
    Writes its pid first so the test can check the process is gone."""
    with open(file_path, "w") as f:
        f.write(str(os.getpid()))
    time.sleep(600)


def die(kind: str, file_path: str) -> None:
    """The OOM killer took the child mid-conversion."""
    os._exit(137)
