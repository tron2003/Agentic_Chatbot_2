"""
Text from more document formats, with the Python standard library only (nothing new to install,
nothing heavy on Render): PowerPoint, OpenDocument, RTF, email, HTML and EPUB.

Each reader returns LangChain ``Document``s the way the PDF and Excel readers do, so the
knowledge base splits, embeds and cites them the same way:

* ``.pptx``: one document per slide, in the order the deck shows them, with the speaker
  notes; ``page`` is the slide number, so citations read "deck.pptx, page 3".
* ``.odt`` / ``.odp`` / ``.ods``: LibreOffice and Google Docs exports. Text documents keep
  headings and lists; presentations give one document per slide; spreadsheets one per sheet,
  rows as ``a | b | c`` like Excel.
* ``.rtf``: WordPad and older Word exports.
* ``.eml``: a saved email: sender, recipients, date, subject, the body (plain text, or the
  HTML version as text), and the names of its attachments.
* ``.html`` / ``.htm``: the visible text, without tags, scripts and styles.
* ``.epub``: e-books, chapter by chapter in reading order.

These are zip and XML formats, so two guards apply before anything is parsed: utils/file_sniff.py
has already refused zip bombs and files that aren't what their name says, and XML with a DTD
(the "billion laughs" trick) is refused here.
"""

from __future__ import annotations

import email
import email.policy
import posixpath
import re
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree as ET

from langchain_core.documents import Document

MAX_XML_BYTES = 50 * 1024 * 1024   # one XML part of an Office/EPUB file; bigger isn't a real document
MAX_REPEAT = 200                   # OpenDocument "repeated" rows/cells: blank padding to the sheet's edge


class FormatError(ValueError):
    """The file is damaged or not what it claims; the message is safe to show."""


# ── shared helpers ────────────────────────────────────────────────────────────

def decode_text(raw: bytes) -> str:
    """Bytes of a text-like file as text: UTF-16 with a BOM, UTF-8, else Windows-1252 (Excel and Outlook exports)."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def _xml(data: bytes) -> ET.Element:
    if re.search(rb"<!(?:doctype|entity)", data, re.I):
        raise FormatError("contains a DTD, which documents of this kind never need")
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise FormatError(f"has damaged XML ({exc})") from exc


def _read(zf: zipfile.ZipFile, name: str) -> bytes:
    info = zf.getinfo(name)
    if info.file_size > MAX_XML_BYTES:
        raise FormatError(f"has a part ({name}) that is far too large")
    return zf.read(name)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _clean(text: str) -> str:
    lines = [re.sub(r"[ \t\u00a0]+", " ", line).strip() for line in text.splitlines()]
    out, blank = [], False
    for line in lines:
        if not line:
            if not blank and out:
                out.append("")
            blank = True
            continue
        out.append(line)
        blank = False
    return "\n".join(out).strip()


# ── HTML ──────────────────────────────────────────────────────────────────────

class _HTMLText(HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "svg", "head", "iframe", "object"}
    BLOCK = {"p", "div", "section", "article", "header", "footer", "main", "aside", "nav", "ul", "ol",
             "table", "tr", "blockquote", "pre", "figure", "figcaption", "dl", "dt", "dd", "form", "hr",
             "h1", "h2", "h3", "h4", "h5", "h6", "li", "br", "title", "caption", "address"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0
        self.pre = 0
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag == "title":
            self._in_title = True
        if tag in self.SKIP:
            self.skip += 1
            return
        if tag == "pre":
            self.pre += 1
        if tag in self.BLOCK:
            self.parts.append("\n")
        if tag == "li":
            self.parts.append("- ")
        elif tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("#" * int(tag[1]) + " ")
        elif tag in {"td", "th"}:
            self.parts.append(" | ")
        elif tag == "img" and not self.skip:
            alt = dict(attrs).get("alt")
            if alt:
                self.parts.append(f" [image: {alt}] ")

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
            return
        if tag == "pre":
            self.pre = max(0, self.pre - 1)
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in {"img"}:
            self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        if self.skip:
            return
        self.parts.append(data if self.pre else re.sub(r"\s+", " ", data))


def html_to_text(html: str) -> str:
    """The visible text of an HTML page: block elements on their own lines, table cells as ``a | b``."""
    parser = _HTMLText()
    parser.feed(html)
    parser.close()
    text = "".join(parser.parts)
    text = re.sub(r"\n[ \t]*\|[ \t]*", "\n", text)  # a row's first cell starts the line, not with "|"
    text = re.sub(r"\n\s*\n", "\n", text)  # an element's end and the next one's start are one line break
    title = " ".join(parser.title.split())
    body = _clean(text)
    if title and not body.startswith(title):
        body = f"{title}\n\n{body}" if body else title
    return body


def load_html(path: Path) -> list[Document]:
    text = html_to_text(decode_text(path.read_bytes()))
    return [Document(page_content=text, metadata={})] if text else []


# ── RTF ───────────────────────────────────────────────────────────────────────

_RTF_TOKEN = re.compile(r"\\([a-z]{1,32})(-?\d{1,10})? ?|\\'([0-9a-fA-F]{2})|\\([^a-zA-Z])|([{}])|[\r\n]+|(.)", re.S)
# Groups whose content isn't body text (font and colour tables, pictures, document info, ...).
_RTF_SKIP = {"fonttbl", "colortbl", "stylesheet", "info", "pict", "object", "header", "footer", "headerl",
             "headerr", "headerf", "footerl", "footerr", "footerf", "listtable", "listoverridetable",
             "revtbl", "rsidtbl", "generator", "xmlnstbl", "themedata", "colorschememapping",
             "datastore", "latentstyles", "fldinst", "filetbl", "pgdsctbl", "bkmkstart", "bkmkend"}
_RTF_CHARS = {"\n": "\n", "\r": "\n", "par": "\n", "line": "\n", "sect": "\n\n", "page": "\n\n", "row": "\n",
              "cell": " | ", "tab": "\t", "emdash": "\u2014", "endash": "\u2013", "bullet": "\u2022", "lquote": "\u2018",
              "rquote": "\u2019", "ldblquote": "\u201c", "rdblquote": "\u201d", "emspace": " ", "enspace": " ",
              "qmspace": " ", "~": "\u00a0", "_": "\u2011", "-": ""}


def rtf_to_text(rtf: str) -> str:
    if not rtf.lstrip().startswith("{\\rtf"):
        raise FormatError("isn't an RTF document")
    codepage = "cp1252"
    if m := re.search(r"\\ansicpg(\d+)", rtf[:2000]):
        codepage = f"cp{m.group(1)}"
    stack: list[tuple[bool, int]] = []
    skipping, uc_skip, to_skip = False, 1, 0
    out: list[str] = []
    pending: bytearray = bytearray()

    def flush() -> None:
        if pending:
            try:
                out.append(bytes(pending).decode(codepage))
            except (UnicodeDecodeError, LookupError):
                out.append(bytes(pending).decode("cp1252", errors="replace"))
            pending.clear()

    for m in _RTF_TOKEN.finditer(rtf):
        word, arg, hexcode, symbol, brace, char = m.groups()
        if brace:
            flush()
            to_skip = 0
            if brace == "{":
                stack.append((skipping, uc_skip))
            elif stack:
                skipping, uc_skip = stack.pop()
            continue
        if symbol:
            flush()
            to_skip = 0
            if symbol == "*":
                skipping = True  # an "ignorable destination": a group this reader doesn't know
            elif symbol in "\\{}":
                if not skipping:
                    out.append(symbol)
            elif symbol in _RTF_CHARS and not skipping:
                out.append(_RTF_CHARS[symbol])
            continue
        if word:
            flush()
            if word in _RTF_SKIP:
                skipping = True
            elif word == "uc":
                uc_skip = int(arg or 1)
            elif word == "u":
                if not skipping:
                    code = int(arg or 0)
                    out.append(chr(code + 65536 if code < 0 else code))
                to_skip = uc_skip  # the fallback characters after \uN
            elif word in _RTF_CHARS and not skipping:
                out.append(_RTF_CHARS[word])
            continue
        if hexcode:
            if to_skip:
                to_skip -= 1
            elif not skipping:
                pending.append(int(hexcode, 16))
            continue
        if char is not None:
            flush()
            if to_skip:
                to_skip -= 1
            elif not skipping:
                out.append(char)
    flush()
    return _clean("".join(out))


def load_rtf(path: Path) -> list[Document]:
    text = rtf_to_text(path.read_bytes().decode("latin-1"))
    return [Document(page_content=text, metadata={})] if text else []


# ── email ─────────────────────────────────────────────────────────────────────

def load_eml(path: Path) -> list[Document]:
    msg = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
    head = [f"{name}: {msg[name]}" for name in ("From", "To", "Cc", "Date", "Subject") if msg[name]]
    body = ""
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is not None:
        try:
            content = part.get_content()
        except (LookupError, UnicodeDecodeError):
            content = decode_text(part.get_payload(decode=True) or b"")
        body = html_to_text(content) if part.get_content_type() == "text/html" else _clean(content)
    names = [a.get_filename() for a in msg.iter_attachments() if a.get_filename()]
    parts = ["\n".join(head), body]
    if names:
        parts.append("Attachments (not read): " + ", ".join(names))
    text = "\n\n".join(p for p in parts if p).strip()
    return [Document(page_content=text, metadata={})] if body or head else []


# ── PowerPoint ────────────────────────────────────────────────────────────────

_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _ooxml_paragraphs(root: ET.Element) -> list[str]:
    """Text of each DrawingML paragraph (``a:p``): its runs joined, in document order."""
    lines = []
    for p in root.iter():
        if _local(p.tag) != "p" or not p.tag.startswith("{http://schemas.openxmlformats.org/drawingml"):
            continue
        text = "".join(t.text or "" for t in p.iter() if _local(t.tag) == "t")
        if text.strip():
            lines.append(text.strip())
    return lines


def _rels(zf: zipfile.ZipFile, part: str) -> dict[str, str]:
    """A part's relationships: id -> target path inside the zip."""
    folder, name = posixpath.split(part)
    rels_name = posixpath.join(folder, "_rels", name + ".rels")
    if rels_name not in zf.namelist():
        return {}
    out = {}
    for rel in _xml(_read(zf, rels_name)):
        target = rel.get("Target") or ""
        if rel.get("TargetMode") == "External" or not target:
            continue
        out[rel.get("Id") or ""] = posixpath.normpath(posixpath.join(folder, target)).lstrip("/")
    return out


def _slide_order(zf: zipfile.ZipFile) -> list[str]:
    names = set(zf.namelist())
    ordered: list[str] = []
    if "ppt/presentation.xml" in names:
        rels = _rels(zf, "ppt/presentation.xml")
        pres = _xml(_read(zf, "ppt/presentation.xml"))
        for sld in pres.iter():
            if _local(sld.tag) == "sldId":
                target = rels.get(sld.get(f"{{{_REL_NS}}}id") or "")
                if target in names:
                    ordered.append(target)
    if not ordered:  # no usable order: by file number
        found = [n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)]
        ordered = sorted(found, key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)))
    return ordered


def load_pptx(path: Path) -> list[Document]:
    docs = []
    with zipfile.ZipFile(path) as zf:
        for number, slide in enumerate(_slide_order(zf), start=1):
            lines = _ooxml_paragraphs(_xml(_read(zf, slide)))
            notes = []
            for target in _rels(zf, slide).values():
                if re.fullmatch(r"ppt/notesSlides/notesSlide\d+\.xml", target) and target in zf.namelist():
                    # Notes slides repeat the slide number as text; drop a lone number.
                    notes = [n for n in _ooxml_paragraphs(_xml(_read(zf, target))) if not n.isdigit()]
            if not lines and not notes:
                continue
            text = f"Slide {number}\n" + "\n".join(lines)
            if notes:
                text += "\n\nSpeaker notes:\n" + "\n".join(notes)
            docs.append(Document(page_content=text, metadata={"page": number}))
    return docs


# ── OpenDocument ──────────────────────────────────────────────────────────────

_ODF_TEXT = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
_ODF_TABLE = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
_ODF_DRAW = "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
_ODF_OFFICE = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"


def _odf_inline(el: ET.Element) -> str:
    """Text of a paragraph, with ODF's encoded spaces, tabs and line breaks."""
    parts = [el.text or ""]
    for child in el:
        tag = child.tag
        if tag == f"{{{_ODF_TEXT}}}s":
            parts.append(" " * int(child.get(f"{{{_ODF_TEXT}}}c") or 1))
        elif tag == f"{{{_ODF_TEXT}}}tab":
            parts.append("\t")
        elif tag == f"{{{_ODF_TEXT}}}line-break":
            parts.append("\n")
        elif tag in (f"{{{_ODF_TEXT}}}note", f"{{{_ODF_OFFICE}}}annotation"):
            pass  # footnotes and comments would interrupt the sentence
        else:
            parts.append(_odf_inline(child))
        parts.append(child.tail or "")
    return "".join(parts)


def _odf_blocks(el: ET.Element) -> list[str]:
    """Paragraphs and headings under ``el``, in order (lists and frames included)."""
    lines = []
    for node in el.iter():
        if node.tag == f"{{{_ODF_TEXT}}}h":
            level = int(node.get(f"{{{_ODF_TEXT}}}outline-level") or 1)
            text = _odf_inline(node).strip()
            if text:
                lines.append("#" * min(level, 6) + " " + text)
        elif node.tag == f"{{{_ODF_TEXT}}}p":
            text = _odf_inline(node).strip()
            if text:
                lines.append(text)
    return lines


def _odf_sheet_rows(table: ET.Element) -> list[str]:
    rows = []
    for row in table.iter(f"{{{_ODF_TABLE}}}table-row"):
        cells = []
        for cell in row:
            if _local(cell.tag) not in ("table-cell", "covered-table-cell"):
                continue
            text = " ".join(_odf_inline(p).strip() for p in cell.iter(f"{{{_ODF_TEXT}}}p")).strip()
            repeat = min(int(cell.get(f"{{{_ODF_TABLE}}}number-columns-repeated") or 1), MAX_REPEAT)
            cells.extend([text] * repeat)
        while cells and not cells[-1]:
            cells.pop()
        if any(cells):
            repeat = min(int(row.get(f"{{{_ODF_TABLE}}}number-rows-repeated") or 1), MAX_REPEAT)
            rows.extend([" | ".join(cells)] * repeat)
    return rows


def load_odf(path: Path) -> list[Document]:
    with zipfile.ZipFile(path) as zf:
        root = _xml(_read(zf, "content.xml"))
    body = next((b for b in root.iter(f"{{{_ODF_OFFICE}}}body")), root)
    kind = path.suffix.lower()
    docs: list[Document] = []
    if kind == ".ods":
        for table in body.iter(f"{{{_ODF_TABLE}}}table"):
            name = table.get(f"{{{_ODF_TABLE}}}name") or f"Sheet{len(docs) + 1}"
            rows = _odf_sheet_rows(table)
            if rows:
                docs.append(Document(page_content=f"Sheet: {name}\n" + "\n".join(rows), metadata={"sheet": name}))
        return docs
    if kind == ".odp":
        for number, page in enumerate(body.iter(f"{{{_ODF_DRAW}}}page"), start=1):
            lines = _odf_blocks(page)
            if lines:
                docs.append(Document(page_content=f"Slide {number}\n" + "\n".join(lines), metadata={"page": number}))
        return docs
    text = _clean("\n".join(_odf_blocks(body)))
    return [Document(page_content=text, metadata={})] if text else []


# ── EPUB ──────────────────────────────────────────────────────────────────────

def load_epub(path: Path) -> list[Document]:
    docs = []
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        container = _xml(_read(zf, "META-INF/container.xml"))
        rootfile = next((r.get("full-path") for r in container.iter() if _local(r.tag) == "rootfile"), None)
        if not rootfile or rootfile not in names:
            raise FormatError("is a damaged e-book (no package file)")
        opf = _xml(_read(zf, rootfile))
        base = posixpath.dirname(rootfile)
        manifest = {item.get("id"): item for item in opf.iter() if _local(item.tag) == "item"}
        title = next((t.text for t in opf.iter() if _local(t.tag) == "title" and t.text), "")
        spine = [ref.get("idref") for ref in opf.iter() if _local(ref.tag) == "itemref"]
        for idref in spine:
            item = manifest.get(idref)
            if item is None or "html" not in (item.get("media-type") or ""):
                continue
            href = unquote((item.get("href") or "").split("#", 1)[0])
            href = posixpath.normpath(posixpath.join(base, href)).lstrip("/")
            if href not in names:
                continue
            text = html_to_text(decode_text(_read(zf, href)))
            if len(text) > 20:  # skip covers and empty title pages
                docs.append(Document(page_content=text, metadata={}))
    if docs and title:
        docs[0].page_content = f"{title.strip()}\n\n{docs[0].page_content}"
    return docs


LOADERS = {
    ".pptx": load_pptx,
    ".odt": load_odf, ".odp": load_odf, ".ods": load_odf,
    ".rtf": load_rtf,
    ".eml": load_eml,
    ".html": load_html, ".htm": load_html,
    ".epub": load_epub,
}
