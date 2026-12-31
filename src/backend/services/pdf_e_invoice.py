"""The e-invoice inside a PDF (ZUGFeRD / Factur-X): a CII file attached to it.

poppler's ``pdfdetach`` reads the attachments in a process of its own, and its
output is capped while reading: a small PDF can unfold into gigabytes. The PDF is
only read. The CONTENT of an attachment decides, its name varies between profiles.
"""
from __future__ import annotations

import re
import subprocess
import threading
import time

from loguru import logger

from services.e_invoice import EInvoice, EInvoiceError, parse_e_invoice

MAX_FILES = 20
MAX_FILE_BYTES = 10 * 1024 * 1024
#: For all calls on one PDF together.
TIMEOUT_S = 30.0

_COUNT_RE = re.compile(rb"^(\d+) embedded files?", re.MULTILINE)


def _run(args: list[str], limit: int, deadline: float) -> bytes | None:
    """stdout of ``args``, or None when it fails, is too long or too slow."""
    left = deadline - time.monotonic()
    if left <= 0:
        return None
    try:
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError as exc:
        logger.warning(f"e-invoice in PDF: pdfdetach not runnable: {type(exc).__name__}")
        return None
    with proc:
        timer = threading.Timer(left, proc.kill)
        timer.start()
        try:
            out = proc.stdout.read(limit + 1)
            if len(out) > limit:
                proc.kill()
                return None
            return out if proc.wait() == 0 else None
        finally:
            timer.cancel()


def _squeezed(text: str) -> str:
    return "".join(c for c in text.casefold() if c.isalnum())


def embedded_e_invoice(file_path: str, printed_text: str) -> EInvoice | None:
    """The one CII invoice attached to the PDF, or None. Blocking.

    None as well when several are attached, or when the number in the XML is not
    printed in the PDF: the attachment then belongs to another invoice."""
    deadline = time.monotonic() + TIMEOUT_S
    listing = _run(["pdfdetach", "-list", file_path], 1024 * 1024, deadline)
    match = _COUNT_RE.search(listing or b"")
    count = int(match.group(1)) if match else 0
    if count > MAX_FILES:
        logger.warning(f"e-invoice in PDF: {count} attachments, reading the first {MAX_FILES}")
    found: list[EInvoice] = []
    for index in range(1, min(count, MAX_FILES) + 1):
        data = _run(
            ["pdfdetach", "-save", str(index), "-o", "/dev/stdout", file_path], MAX_FILE_BYTES, deadline,
        )
        if not data:
            continue
        try:
            invoice = parse_e_invoice(data)
        except EInvoiceError:
            continue
        if invoice.is_cii:
            found.append(invoice)
    if len(found) != 1:
        return None
    number = _squeezed(found[0].number or "")
    if not number or number not in _squeezed(printed_text):
        logger.warning("e-invoice in PDF: the number in the XML is not printed in the PDF; XML ignored")
        return None
    return found[0]
