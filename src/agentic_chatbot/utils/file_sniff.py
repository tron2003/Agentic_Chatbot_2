"""
Check that an uploaded file is what its name says, before any parser opens it.

The upload route trusts nothing from the browser except the bytes: the file
name's extension picks the parser, so a program renamed to ``report.pdf``, or a
zip bomb renamed to ``sheet.xlsx``, would otherwise go straight into pypdf or
openpyxl. Here the first bytes (the "magic number") must match the extension:

* ``.pdf`` starts with ``%PDF-`` (within the first 1 KB, as readers allow);
* ``.docx`` / ``.xlsx`` / ``.xlsm`` are zip files with ``[Content_Types].xml`` and a
  ``word/`` or ``xl/`` folder, and their unpacked size is capped (zip bombs);
* ``.xls`` is an OLE2 compound file;
* text and code files contain no NUL bytes in their first 64 KB and don't start
  with an executable, archive or PDF signature. Any text encoding is accepted
  (Excel's CSV exports on Windows aren't UTF-8).

``sniff_problem`` returns a user-safe sentence, or None when the file is fine.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

PDF = (".pdf",)
OOXML = {".docx": "word/", ".xlsx": "xl/", ".xlsm": "xl/"}
OLE2 = (".xls",)
OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
ZIP_MAGIC = b"PK\x03\x04"
# Signatures a text file never starts with: Windows/Linux/macOS programs, archives, PDF, OLE2.
BINARY_SIGNATURES = (b"MZ", b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xca\xfe\xba\xbe",
                     ZIP_MAGIC, b"%PDF-", OLE2_MAGIC, b"\x1f\x8b", b"7z\xbc\xaf", b"Rar!")
MAX_UNPACKED_BYTES = 300 * 1024 * 1024   # an Office file this big unpacked is a zip bomb, not a document
MAX_ZIP_ENTRIES = 20_000


def _head(path: Path, n: int) -> bytes:
    with open(path, "rb") as fh:
        return fh.read(n)


def _check_ooxml(path: Path, folder: str, label: str) -> str | None:
    if not _head(path, 4).startswith(ZIP_MAGIC):
        return f"isn't a real {label} file (its contents don't match the name)"
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
    except (zipfile.BadZipFile, OSError):
        return f"is a damaged {label} file"
    if len(infos) > MAX_ZIP_ENTRIES or sum(i.file_size for i in infos) > MAX_UNPACKED_BYTES:
        return f"unpacks to far more data than a {label} file should (refused as a possible zip bomb)"
    names = {i.filename for i in infos}
    if "[Content_Types].xml" not in names or not any(n.startswith(folder) for n in names):
        return f"isn't a real {label} file (its contents don't match the name)"
    return None


def sniff_problem(path: Path, display_name: str) -> str | None:
    """Why this file can't be accepted under this name, or None."""
    ext = Path(display_name).suffix.lower()
    try:
        head = _head(path, 64 * 1024)
    except OSError:
        return "couldn't be read"
    if not head:
        return "is empty"
    if ext in PDF:
        return None if b"%PDF-" in head[:1024] else "isn't a real PDF (its contents don't match the name)"
    if ext in OOXML:
        return _check_ooxml(path, OOXML[ext], "Word" if ext == ".docx" else "Excel")
    if ext in OLE2:
        return None if head.startswith(OLE2_MAGIC) else "isn't a real .xls file (its contents don't match the name)"
    # Text and code: a UTF-16 file legitimately has NUL bytes, so let a BOM through.
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        return None
    if head.startswith(BINARY_SIGNATURES) or b"\x00" in head:
        return "looks like a binary file, not text (its contents don't match the name)"
    return None
