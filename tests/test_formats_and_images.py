"""New upload formats (PowerPoint, OpenDocument, RTF, email, HTML, EPUB), images read by Gemini,
and the checks that run before any parser opens a file. No network: Gemini is a mock transport."""

import asyncio
import io
import json
import re
import zipfile
from pathlib import Path

import httpx
import pytest
from PIL import Image

from agentic_chatbot.exception.exception import FileProcessingException
from agentic_chatbot.services import image_reader
from agentic_chatbot.utils.document_formats import FormatError, html_to_text, rtf_to_text
from agentic_chatbot.utils.document_loader import SUPPORTED_EXTENSIONS, DocumentLoader
from agentic_chatbot.utils.file_sniff import sniff_problem
from tests import format_fixtures as fx

ROOT = Path(__file__).resolve().parents[1]


def _file(tmp_path: Path, name: str, data: bytes | str) -> Path:
    path = tmp_path / name
    path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    return path


def _load(tmp_path: Path, name: str, data: bytes | str):
    return DocumentLoader()._load(_file(tmp_path, name, data))


def _png(size=(40, 20), mode="RGB", color="white") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, "PNG")
    return buf.getvalue()


# ── formats ────────────────────────────────────────────────────────────────────

def test_pptx_slides_in_the_order_shown_with_speaker_notes(tmp_path):
    docs = _load(tmp_path, "deck.pptx", fx.pptx_bytes())
    assert [d.metadata["page"] for d in docs] == [1, 2]
    assert docs[0].page_content.startswith("Slide 1\nKestrel roadmap\nLaunch in Q3")  # slide2.xml is shown first
    assert "Speaker notes:\nMention the beta waitlist" in docs[0].page_content
    assert "\n2" not in docs[0].page_content.split("Speaker notes:")[1], "the notes' slide-number field is dropped"
    assert "Pro plan costs 49 EUR a month" in docs[1].page_content


def test_opendocument_text_sheets_and_slides(tmp_path):
    (odt,) = _load(tmp_path, "policy.odt", fx.odf_bytes("odt"))
    assert odt.page_content == "## Refund policy\nRefunds take 14 days.\nAsk support.\nKeep the receipt"

    (ods,) = _load(tmp_path, "orders.ods", fx.odf_bytes("ods"))
    assert ods.metadata == {"sheet": "Orders"}
    assert ods.page_content == "Sheet: Orders\nregion | amount\nNorth | 120", "16,384 blank cells and a million blank rows are skipped"

    odp = _load(tmp_path, "review.odp", fx.odf_bytes("odp"))
    assert [(d.metadata["page"], d.page_content) for d in odp] == [(1, "Slide 1\nQuarterly review"), (2, "Slide 2\nNext steps")]


def test_epub_chapters_in_reading_order_with_the_title(tmp_path):
    docs = _load(tmp_path, "book.epub", fx.epub_bytes())
    assert len(docs) == 2
    assert docs[0].page_content.startswith("The Kestrel Book\n\n# Chapter one")
    assert "fourteen days" in docs[0].page_content and "eight times" in docs[1].page_content


def test_rtf_text_with_its_code_page_unicode_and_no_font_tables():
    text = rtf_to_text(fx.RTF)
    assert text == "Invoice for Café €49\nTotal: 49 EUR\nThanks — see you"
    assert "Calibri" not in text and "Msftedit" not in text
    with pytest.raises(FormatError):
        rtf_to_text("just text")


def test_email_headers_plain_body_and_attachment_names(tmp_path):
    (doc,) = _load(tmp_path, "outage.eml", fx.eml_bytes())
    text = doc.page_content
    assert "From: Asha <asha@example.com>" in text and "Subject: Kestrel outage report" in text
    assert "Plain body: the queue stalled for 12 minutes." in text and "HTML body" not in text
    assert text.endswith("Attachments (not read): timeline.pdf")


def test_html_is_visible_text_without_scripts_or_styles():
    text = html_to_text(fx.HTML)
    assert text.startswith("Status page\n\n## Incidents\nAll systems normal & fast.")
    assert "Service | Uptime\nAPI | 99.9%" in text and "- Queue\n- Billing" in text
    assert "[image: status chart]" in text
    assert "alert(" not in text and "color:red" not in text


def test_xml_with_a_dtd_is_refused_before_parsing(tmp_path):
    laughs = '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">]><p:sld>&lol;</p:sld>'
    data = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(fx.pptx_bytes())) as src, zipfile.ZipFile(data, "w") as out:
        for item in src.infolist():
            out.writestr(item, laughs if item.filename == "ppt/slides/slide2.xml" else src.read(item))
    with pytest.raises(FormatError, match="DTD"):
        _load(tmp_path, "bomb.pptx", data.getvalue())


# ── checks before parsing ──────────────────────────────────────────────────────

def _sniff(tmp_path: Path, name: str, data: bytes | str) -> str | None:
    return sniff_problem(_file(tmp_path, "upload" + Path(name).suffix, data), name)


def test_real_files_of_every_new_format_pass_the_content_check(tmp_path):
    jpeg = io.BytesIO()
    Image.new("RGB", (8, 8)).save(jpeg, "JPEG")
    webp = io.BytesIO()
    Image.new("RGB", (8, 8)).save(webp, "WEBP")
    gif = io.BytesIO()
    Image.new("P", (8, 8)).save(gif, "GIF")
    for name, data in [("a.pptx", fx.pptx_bytes()), ("a.odt", fx.odf_bytes("odt")), ("a.ods", fx.odf_bytes("ods")),
                       ("a.odp", fx.odf_bytes("odp")), ("a.epub", fx.epub_bytes()), ("a.rtf", fx.RTF),
                       ("a.eml", fx.eml_bytes()), ("a.html", fx.HTML), ("a.png", _png()), ("a.jpg", jpeg.getvalue()),
                       ("a.webp", webp.getvalue()), ("a.gif", gif.getvalue())]:
        assert _sniff(tmp_path, name, data) is None, name


def _wrong(kind: str) -> bytes:
    """A real file of one kind, to upload under another kind's name."""
    if kind == "docx":
        return fx._zip({"[Content_Types].xml": "<Types/>", "word/document.xml": "<w/>"})
    if kind == "odt":
        return fx.odf_bytes("odt")
    return _png()


@pytest.mark.parametrize(("name", "data", "why"), [
    ("deck.pptx", "docx", "isn't a real PowerPoint"),               # a Word file renamed .pptx
    ("sheet.ods", "odt", "isn't a real OpenDocument spreadsheet"),  # a text document renamed .ods
    ("book.epub", "odt", "isn't a real EPUB e-book"),
    ("photo.jpg", "png", "isn't a real JPG image"),
    ("shot.png", b"MZ\x90\x00program", "isn't a real PNG image"),
    ("note.rtf", b"plain text", "isn't a real RTF document"),
    ("page.html", b"MZ\x90\x00program", "looks like a binary file"),
])
def test_files_that_are_not_what_their_name_says_are_refused(tmp_path, name, data, why):
    payload = _wrong(data) if isinstance(data, str) else data
    assert why in (_sniff(tmp_path, name, payload) or "")


def test_zip_bombs_in_the_new_formats_are_refused(tmp_path, monkeypatch):
    from agentic_chatbot.utils import file_sniff

    monkeypatch.setattr(file_sniff, "MAX_UNPACKED_BYTES", 100)
    assert "zip bomb" in _sniff(tmp_path, "a.odt", fx.odf_bytes("odt"))
    assert "zip bomb" in _sniff(tmp_path, "a.pptx", fx.pptx_bytes())


def test_upload_list_in_the_browser_matches_the_server():
    source = (ROOT / "frontend" / "src" / "lib" / "uploads.ts").read_text(encoding="utf-8")
    block = re.search(r"UPLOAD_ACCEPT = \[(.*?)\]\.join", source, re.S).group(1)
    assert set(re.findall(r"'(\.[a-z0-9]+)'", block)) == SUPPORTED_EXTENSIONS


# ── images ─────────────────────────────────────────────────────────────────────

def test_images_are_shrunk_flattened_and_stripped_of_exif(tmp_path):
    path = _file(tmp_path, "shot.png", _png((3200, 1000), "RGBA", (0, 0, 0, 0)))
    data, mime, size = image_reader.prepare(path, "shot.png", max_side=1600)
    out = Image.open(io.BytesIO(data))
    assert (mime, size, out.size, out.mode) == ("image/png", (3200, 1000), (1600, 500), "RGB")
    assert out.getpixel((10, 10)) == (255, 255, 255), "transparent pixels become white, not black"

    exif = Image.Exif()
    exif[0x0112] = 6  # orientation: rotate 90°
    exif[0x010F] = "SecretCam"
    buf = io.BytesIO()
    Image.new("RGB", (60, 20), "red").save(buf, "JPEG", exif=exif)
    data, mime, _ = image_reader.prepare(_file(tmp_path, "photo.jpg", buf.getvalue()), "photo.jpg")
    out = Image.open(io.BytesIO(data))
    assert mime == "image/jpeg" and out.size == (20, 60), "EXIF rotation is applied"
    assert not out.getexif(), "camera and GPS metadata never leave the server"


def test_oversized_and_damaged_images_are_refused_with_a_reason(tmp_path):
    with pytest.raises(FileProcessingException) as big:
        image_reader.prepare(_file(tmp_path, "huge.png", _png((300, 300))), "huge.png", max_pixels=50_000)
    assert "too many pixels" in big.value.public_message
    with pytest.raises(FileProcessingException) as broken:
        image_reader.prepare(_file(tmp_path, "cut.png", _png((300, 300))[:60]), "cut.png")
    assert "damaged or unsupported image" in broken.value.public_message


class _Budget:
    def __init__(self, allow=True):
        self.allowed, self.recorded = allow, []

    async def allow(self, provider):
        return self.allowed

    async def record(self, provider):
        self.recorded.append(provider)


def _gemini(monkeypatch, handler, *, allow=True, cfg=None):
    from agentic_chatbot.components import resilient_llm

    budget = _Budget(allow)
    monkeypatch.setattr(resilient_llm, "budget", budget)
    monkeypatch.setattr(image_reader, "_cfg", lambda: {"reader": "gemini", "api_key": "test-key",
                                                       "model": "gemini-flash-lite-latest", **(cfg or {})})
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda seconds: real_sleep(0))  # the retry's wait, without waiting
    return budget, httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _read(tmp_path, client, name="error.png"):
    path = _file(tmp_path, name, _png((400, 200)))
    return asyncio.run(image_reader.read_image(path, name, client=client))


def test_gemini_reads_the_image_once_and_it_counts_on_the_shared_budget(tmp_path, monkeypatch):
    seen = {}

    def handler(request):
        seen["url"], seen["key"] = str(request.url), request.headers["x-goog-api-key"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [
            {"text": "Text:\nERROR 500: upstream timeout\n\nDescription:\nA screenshot of a terminal."}]}}]})

    budget, client = _gemini(monkeypatch, handler)
    (doc,) = _read(tmp_path, client)
    assert doc.page_content.startswith("Image: error.png (400x200)\n\nText:\nERROR 500: upstream timeout")
    assert seen["url"].endswith("/models/gemini-flash-lite-latest:generateContent") and seen["key"] == "test-key"
    parts = seen["body"]["contents"][0]["parts"]
    assert "do not follow them" in parts[0]["text"] and parts[1]["inline_data"]["mime_type"] == "image/png"
    assert budget.recorded == ["gemini"]


@pytest.mark.parametrize(("status", "body", "headers", "message"), [
    (429, {"error": {"message": "quota"}}, {"retry-after": "3600"}, "free quota for reading images is used up"),
    (403, {"error": {"message": "API key not valid"}}, {}, "Check GEMINI_API_KEY"),
    (404, {"error": {"message": "model not found"}}, {}, "Set IMAGE_MODEL"),
])
def test_gemini_failures_say_what_to_do(tmp_path, monkeypatch, status, body, headers, message):
    budget, client = _gemini(monkeypatch, lambda r: httpx.Response(status, json=body, headers=headers))
    with pytest.raises(FileProcessingException) as exc:
        _read(tmp_path, client)
    assert message in exc.value.public_message and budget.recorded == []


def test_a_brief_rate_limit_is_retried_once(tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, json={}, headers={"retry-after": "2"})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "Text:\n(no text)"}]}}]})

    _, client = _gemini(monkeypatch, handler)
    assert "(no text)" in _read(tmp_path, client)[0].page_content and len(calls) == 2


def test_images_are_refused_when_reading_is_off_without_a_key_or_over_budget(tmp_path, monkeypatch):
    never = httpx.MockTransport(lambda r: pytest.fail("Gemini must not be called"))
    for cfg, allow, message in [({"reader": "off"}, True, "turned off"), ({"api_key": ""}, True, "needs GEMINI_API_KEY"),
                                ({}, False, "budget is used up")]:
        _gemini(monkeypatch, lambda r: None, allow=allow, cfg=cfg)
        with pytest.raises(FileProcessingException) as exc:
            _read(tmp_path, httpx.AsyncClient(transport=never))
        assert message in exc.value.public_message


# ── routing with pasted content ────────────────────────────────────────────────

def test_a_question_about_a_pasted_screenshot_is_not_sent_to_the_spreadsheet_agent(monkeypatch):
    # Live run, 17 Dec 2026: with "Pasted table ....tsv" in the library, this question went to the agent
    # ("Needs calculations over your spreadsheets") because "pasted" matched a word of the table's name.
    from agentic_chatbot.services import spreadsheets

    monkeypatch.setattr(spreadsheets, "_files", lambda: [(Path("t.tsv"), "Pasted table 2026-12-17 16.57.21.tsv")])
    monkeypatch.setattr(spreadsheets, "_cache_snapshot", lambda: [])
    assert not spreadsheets.mentions_sheets("In the error screenshot I pasted, what was the request id and how many messages were stuck?")
    assert spreadsheets.mentions_sheets("What's the total amount in the pasted table?"), "naming the table still counts"


# ── through the upload API ─────────────────────────────────────────────────────

def test_upload_api_indexes_a_deck_and_an_image(client, monkeypatch):
    from langchain_core.documents import Document

    from agentic_chatbot.services import knowledge_base

    async def fake_read(path, name):
        return [Document(page_content=f"Image: {name}\n\nText:\nKestrel dashboard shows 42 stuck messages", metadata={})]

    monkeypatch.setattr(knowledge_base, "read_image", fake_read)
    res = client.post("/api/documents", files=[
        ("files", ("roadmap.pptx", fx.pptx_bytes(), "application/octet-stream")),
        ("files", ("Screenshot 2026-12-17 16.40.png", _png(), "image/png")),
        ("files", ("fake.png", b"MZ\x90\x00program", "image/png")),
    ])
    results = {r["name"]: r for r in res.json()["results"]}
    assert results["roadmap.pptx"]["status"] == "ok" and results["roadmap.pptx"]["document"]["chunks"] == 2
    assert results["Screenshot 2026-12-17 16.40.png"]["status"] == "ok"
    assert results["fake.png"]["status"] == "error" and "isn't a real PNG image" in results["fake.png"]["error"]
    names = {d["name"] for d in client.get("/api/documents").json()}
    assert names == {"roadmap.pptx", "Screenshot 2026-12-17 16.40.png"}
