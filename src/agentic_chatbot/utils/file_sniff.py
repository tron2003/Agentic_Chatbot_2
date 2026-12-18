"""
Check that an uploaded file is what its name says, before any parser opens it.

The upload route trusts nothing from the browser except the bytes: the file
name's extension picks the parser, so a program renamed to ``report.pdf``, or a
zip bomb renamed to ``sheet.xlsx``, would otherwise go straight into pypdf or
openpyxl. Here the first bytes (the "magic number") must match the extension:

* ``.pdf`` starts with ``%PDF-`` (within the first 1 KB, as readers allow);
* ``.docx`` / ``.xlsx`` / ``.xlsm`` / ``.pptx`` are zip files with ``[Content_Types].xml`` and a
  ``word/``, ``xl/`` or ``ppt/`` folder;
* ``.odt`` / ``.ods`` / ``.odp`` and ``.epub`` are zip files whose ``mimetype`` entry names the right kind;
* every zip-based file has its unpacked size and entry count capped (zip bombs);
* ``.xls`` is an OLE2 compound file;
* ``.rtf`` starts with ``{\\rtf``;
* images start with their format's signature (PNG, JPEG, GIF, WebP, BMP); Pillow then
  checks the pixels and size when the image is read (services/image_reader.py);
* text, code, HTML and email files contain no NUL bytes in their first 64 KB and don't start
  with an executable, archive or PDF signature. Any text encoding is accepted
  (Excel's CSV exports on Windows aren't UTF-8).

``sniff_problem`` returns a user-safe sentence, or None when the file is fine.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

PDF = (".pdf",)
OOXML = {".docx": ("word/", "Word"), ".xlsx": ("xl/", "Excel"), ".xlsm": ("xl/", "Excel"),
         ".pptx": ("ppt/", "PowerPoint")}
MIMETYPE_ZIPS = {
    ".odt": ("application/vnd.oasis.opendocument.text", "OpenDocument text"),
    ".ods": ("application/vnd.oasis.opendocument.spreadsheet", "OpenDocument spreadsheet"),
    ".odp": ("application/vnd.oasis.opendocument.presentation", "OpenDocument presentation"),
    ".epub": ("application/epub+zip", "EPUB e-book"),
}
OLE2 = (".xls",)
OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
ZIP_MAGIC = b"PK\x03\x04"
IMAGES = {
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",), ".jpeg": (b"\xff\xd8\xff",),
    ".gif": (b"GIF87a", b"GIF89a"),
    ".bmp": (b"BM",),
    ".webp": (),  # RIFF....WEBP, checked below
}
# Signatures a text file never starts with: Windows/Linux/macOS programs, archives, PDF, OLE2.
BINARY_SIGNATURES = (b"MZ", b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xca\xfe\xba\xbe",
                     ZIP_MAGIC, b"%PDF-", OLE2_MAGIC, b"\x1f\x8b", b"7z\xbc\xaf", b"Rar!")
MAX_UNPACKED_BYTES = 300 * 1024 * 1024   # an Office file this big unpacked is a zip bomb, not a document
MAX_ZIP_ENTRIES = 20_000


def _head(path: Path, n: int) -> bytes:
    with open(path, "rb") as fh:
        return fh.read(n)


def _open_zip(path: Path, label: str) -> tuple[zipfile.ZipFile | None, str | None]:
    """The zip, or why it can't be used: not a zip, damaged, or a zip bomb."""
    if not _head(path, 4).startswith(ZIP_MAGIC):
        return None, f"isn't a real {label} file (its contents don't match the name)"
    try:
        zf = zipfile.ZipFile(path)
        infos = zf.infolist()
    except (zipfile.BadZipFile, OSError):
        return None, f"is a damaged {label} file"
    if len(infos) > MAX_ZIP_ENTRIES or sum(i.file_size for i in infos) > MAX_UNPACKED_BYTES:
        zf.close()
        return None, f"unpacks to far more data than a {label} file should (refused as a possible zip bomb)"
    return zf, None


def _check_ooxml(path: Path, folder: str, label: str) -> str | None:
    zf, problem = _open_zip(path, label)
    if zf is None:
        return problem
    with zf:
        names = set(zf.namelist())
    if "[Content_Types].xml" not in names or not any(n.startswith(folder) for n in names):
        return f"isn't a real {label} file (its contents don't match the name)"
    return None


def _check_mimetype_zip(path: Path, mimetype: str, label: str) -> str | None:
    zf, problem = _open_zip(path, label)
    if zf is None:
        return problem
    with zf:
        try:
            info = zf.getinfo("mimetype")
            declared = zf.read(info).decode("ascii", "replace").strip() if info.file_size < 200 else ""
        except KeyError:
            declared = ""
        if declared != mimetype:
            return f"isn't a real {label} file (its contents don't match the name)"
        needed = "META-INF/container.xml" if mimetype == "application/epub+zip" else "content.xml"
        if needed not in zf.namelist():
            return f"is a damaged {label} file"
    return None


def _image_problem(ext: str, head: bytes) -> str | None:
    if ext == ".webp":
        ok = head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    else:
        ok = head.startswith(IMAGES[ext])
    return None if ok else f"isn't a real {ext.lstrip('.').upper()} image (its contents don't match the name)"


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
        return _check_ooxml(path, *OOXML[ext])
    if ext in MIMETYPE_ZIPS:
        return _check_mimetype_zip(path, *MIMETYPE_ZIPS[ext])
    if ext in OLE2:
        return None if head.startswith(OLE2_MAGIC) else "isn't a real .xls file (its contents don't match the name)"
    if ext in IMAGES:
        return _image_problem(ext, head)
    if ext == ".rtf":
        return None if head.lstrip()[:5] == b"{\\rtf" else "isn't a real RTF document (its contents don't match the name)"
    # Text and code: a UTF-16 file legitimately has NUL bytes, so let a BOM through.
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        return None
    if head.startswith(BINARY_SIGNATURES) or b"\x00" in head:
        return "looks like a binary file, not text (its contents don't match the name)"
    return None
