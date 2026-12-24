"""Load and chunk files for the knowledge base.

PDF, Word and Excel use their libraries; PowerPoint, OpenDocument, RTF, email, HTML and EPUB
use the standard library (utils/document_formats.py); images are read by Gemini at upload
(services/image_reader.py, called by the knowledge base before this loader); everything else
is read as text. Keep SUPPORTED_EXTENSIONS in step with UPLOAD_ACCEPT in frontend/src/lib/uploads.ts
(tests/test_formats_and_images.py checks that they match).
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter

from agentic_chatbot.utils.document_formats import LOADERS as FORMAT_LOADERS
from agentic_chatbot.utils.document_formats import decode_text

TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".rst", ".csv", ".tsv", ".json", ".jsonl", ".xml", ".yaml", ".yml",
    ".toml", ".ini", ".cfg", ".log", ".sql", ".css",
    ".py", ".js", ".ts", ".jsx", ".tsx", ".java", ".go", ".rs", ".c", ".cpp", ".h", ".hpp",
    ".rb", ".php", ".sh", ".bat", ".ps1", ".r", ".kt", ".swift", ".scala",
}
PDF_EXTENSIONS = {".pdf"}
EXCEL_EXTENSIONS = {".xlsx", ".xlsm", ".xls"}  # openpyxl; old binary .xls needs xlrd
WORD_EXTENSIONS = {".docx"}  # needs python-docx; old binary .doc isn't supported
# PowerPoint, OpenDocument, RTF, email, HTML, EPUB: standard library only (utils/document_formats.py)
FORMAT_EXTENSIONS = set(FORMAT_LOADERS)
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}  # read by Gemini (services/image_reader.py)
# Rows only make sense next to each other, and calculations read the file itself (services/spreadsheets.py), so
# tables keep large passages: small ones would only cost more embedding calls.
TABLE_EXTENSIONS = {".csv", ".tsv", ".ods"} | EXCEL_EXTENSIONS
TABLE_CHUNK = (1000, 150)
# Files whose "# " lines are headings (these loaders write them for HTML, EPUB, OpenDocument…); in code they're comments.
HEADING_EXTENSIONS = ({".md", ".markdown"} | FORMAT_EXTENSIONS) - TABLE_EXTENSIONS
PROSE_EXTENSIONS = HEADING_EXTENSIONS | PDF_EXTENSIONS | WORD_EXTENSIONS | {".txt", ".rst"}
SUPPORTED_EXTENSIONS = (TEXT_EXTENSIONS | PDF_EXTENSIONS | EXCEL_EXTENSIONS | WORD_EXTENSIONS
                        | FORMAT_EXTENSIONS | IMAGE_EXTENSIONS)


def _cell_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float):
        return f"{value:.10g}"
    if hasattr(value, "isoformat"):
        return value.isoformat()  # dates and times
    return str(value).strip()


def _load_excel(path: Path) -> list[Document]:
    """One document per sheet; each row as `a | b | c`, with computed values rather than formulas."""
    import warnings

    with warnings.catch_warnings():
        # openpyxl warns about unsupported extras ("Data Validation extension is not
        # supported"); they don't affect the cell values, so keep the logs quiet.
        warnings.simplefilter("ignore", UserWarning)
        if path.suffix.lower() == ".xls":
            return _read_xls(path)
        return _read_excel(path)


def _read_xls(path: Path) -> list[Document]:
    """Old binary Excel (97-2003) through xlrd, in the same text form as .xlsx."""
    import xlrd

    book = xlrd.open_workbook(str(path))
    docs = []
    for sheet in book.sheets():
        rows = []
        for r in range(sheet.nrows):
            cells = []
            for c in range(sheet.ncols):
                cell = sheet.cell(r, c)
                value = cell.value
                if cell.ctype == xlrd.XL_CELL_DATE:
                    try:
                        value = xlrd.xldate.xldate_as_datetime(value, book.datemode)
                    except Exception:
                        pass
                cells.append(_cell_text(value if value != "" else None))
            while cells and not cells[-1]:
                cells.pop()
            if any(cells):
                rows.append(" | ".join(cells))
        if rows:
            docs.append(Document(page_content=f"Sheet: {sheet.name}\n" + "\n".join(rows), metadata={"sheet": sheet.name}))
    return docs


def _read_excel(path: Path) -> list[Document]:
    from openpyxl import load_workbook

    workbook = load_workbook(path, read_only=True, data_only=True)
    docs = []
    try:
        for sheet in workbook.worksheets:
            rows = []
            for row in sheet.iter_rows(values_only=True):
                cells = [_cell_text(v) for v in row]
                while cells and not cells[-1]:
                    cells.pop()
                if any(cells):
                    rows.append(" | ".join(cells))
            if rows:
                docs.append(Document(page_content=f"Sheet: {sheet.title}\n" + "\n".join(rows), metadata={"sheet": sheet.title}))
    finally:
        workbook.close()
    return docs


def _load_word(path: Path) -> list[Document]:
    """Paragraphs in order, then each table with rows as `a | b | c`."""
    import docx

    document = docx.Document(str(path))
    parts = [p.text.strip() for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    text = "\n".join(parts)
    return [Document(page_content=text, metadata={})] if text else []


def safe_filename(name: str, max_length: int = 120) -> str:
    """Strip directories and unsafe characters from an uploaded filename.

    ``../../etc/passwd`` -> ``passwd``; ``my report (v2).pdf`` -> ``my report (v2).pdf``.
    """
    name = unicodedata.normalize("NFKC", name or "")
    name = name.replace("\\", "/").split("/")[-1]
    name = re.sub(r"[^\w.\- ()\[\]]+", "_", name).strip(" .")
    if not name:
        name = "upload"
    stem, dot, ext = name.rpartition(".")
    if dot and len(ext) <= 10:
        return f"{stem[: max_length - len(ext) - 1]}.{ext}"
    return name[:max_length]


_HEADING = re.compile(r"^(#{1,6}) +(\S.*?)[ #]*$")
_MAX_HEADING = 100


def _headings(text: str) -> list[tuple[int, int, str]]:
    """(position, level, text) of each Markdown heading outside ``` blocks."""
    found, at, fenced = [], 0, False
    for line in text.splitlines(keepends=True):
        bare = line.strip()
        if bare.startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced and (m := _HEADING.match(bare)):
            found.append((at, len(m.group(1)), m.group(2)[:_MAX_HEADING]))
        at += len(line)
    return found


def _title_from_name(name: str) -> str:
    return " ".join(re.split(r"[\s_\-]+", Path(name).stem)).strip()[:_MAX_HEADING]


def without_heading(doc: Document) -> str:
    """The passage as it stands in the file, without the line ``add_headings`` put in front."""
    return doc.page_content.partition("\n")[2] if doc.metadata.get("heading") else doc.page_content


def add_headings(chunks: list[Document], text: str, name: str, *, markdown: bool) -> None:
    """Start each passage with where it comes from: "Kestrel Handbook > 3. Delivery and retries".

    A small passage often doesn't name its subject ("kept for 14 days"), so neither the vector search nor the
    reranker can tell two documents apart. Needs ``start_index`` in the metadata, and removes it."""
    headings = _headings(text) if markdown else []
    title = headings[0][2] if headings and headings[0][1] == 1 else _title_from_name(name)
    for chunk in chunks:
        start = chunk.metadata.pop("start_index", 0)
        section = next((h for at, _, h in reversed(headings) if at <= start), "")
        first_line = chunk.page_content.partition("\n")[0]
        # What the passage already says in its first line isn't repeated.
        parts = [p for p in dict.fromkeys((title, section)) if p and p not in first_line]
        if parts:
            chunk.metadata["heading"] = " > ".join(parts)
            chunk.page_content = f"{chunk.metadata['heading']}\n{chunk.page_content}"


class DocumentLoader:
    def __init__(self, chunk_size: int = 1000, chunk_overlap: int = 150):
        self.splitter = RecursiveCharacterTextSplitter(chunk_size=chunk_size, chunk_overlap=chunk_overlap,
                                                       add_start_index=True)
        self.table_splitter = RecursiveCharacterTextSplitter(chunk_size=max(chunk_size, TABLE_CHUNK[0]),
                                                             chunk_overlap=max(chunk_overlap, TABLE_CHUNK[1]))

    @staticmethod
    def supported_extensions() -> set[str]:
        return SUPPORTED_EXTENSIONS

    @staticmethod
    def is_supported(filename: str) -> bool:
        return Path(filename).suffix.lower() in SUPPORTED_EXTENSIONS

    def _load(self, path: Path) -> list[Document]:
        ext = path.suffix.lower()
        if ext in PDF_EXTENSIONS:
            from pypdf import PdfReader

            reader = PdfReader(str(path))
            docs = []
            for i, page in enumerate(reader.pages, start=1):
                text = (page.extract_text() or "").strip()
                if text:
                    docs.append(Document(page_content=text, metadata={"page": i}))
            return docs
        if ext in EXCEL_EXTENSIONS:
            return _load_excel(path)
        if ext in WORD_EXTENSIONS:
            return _load_word(path)
        if ext in FORMAT_LOADERS:
            return FORMAT_LOADERS[ext](path)
        if ext in IMAGE_EXTENSIONS:
            raise ValueError("images are read by services/image_reader.py, not by the document loader")
        text = decode_text(path.read_bytes())
        if "\x00" in text[:2000]:
            return []  # binary file with a text-looking extension
        return [Document(page_content=text, metadata={})] if text.strip() else []

    def load_documents(self, file_path: str | Path, name: str = "") -> list[Document]:
        """The file as passages. ``name`` is what the user called it (the saved copy has another name)."""
        path = Path(file_path)
        ext = path.suffix.lower()
        docs = self._load(path)
        if ext in TABLE_EXTENSIONS:
            return self.table_splitter.split_documents(docs)
        chunks: list[Document] = []
        for doc in docs:
            part = self.splitter.split_documents([doc])
            if ext in PROSE_EXTENSIONS:
                add_headings(part, doc.page_content, name or path.name, markdown=ext in HEADING_EXTENSIONS)
            for chunk in part:
                chunk.metadata.pop("start_index", None)
            chunks.extend(part)
        return chunks
