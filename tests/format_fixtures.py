"""Tiny real files of each new upload format, built in memory for tests/test_formats_and_images.py (no sample files)."""

from __future__ import annotations

import io
import zipfile
from email.message import EmailMessage

P = "http://schemas.openxmlformats.org/presentationml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PR = "http://schemas.openxmlformats.org/package/2006/relationships"


def _zip(files: dict[str, str | bytes], *, stored_first: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        if stored_first:
            zf.writestr(zipfile.ZipInfo(stored_first), files[stored_first], compress_type=zipfile.ZIP_STORED)
        for name, data in files.items():
            if name != stored_first:
                zf.writestr(name, data)
    return buf.getvalue()


def _slide(*paragraphs: str) -> str:
    ps = "".join(f"<a:p><a:r><a:t>{t}</a:t></a:r></a:p>" for t in paragraphs)
    return (f'<p:sld xmlns:p="{P}" xmlns:a="{A}"><p:cSld><p:spTree><p:sp><p:txBody>{ps}'
            "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>")


def pptx_bytes() -> bytes:
    """Two slides stored as slide1/slide2 but shown in the order 2, 1; slide 2 has speaker notes."""
    files = {
        "[Content_Types].xml": '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        "ppt/presentation.xml": (f'<p:presentation xmlns:p="{P}" xmlns:r="{R}"><p:sldIdLst>'
                                 '<p:sldId id="256" r:id="rId3"/><p:sldId id="257" r:id="rId2"/></p:sldIdLst></p:presentation>'),
        "ppt/_rels/presentation.xml.rels": (f'<Relationships xmlns="{PR}">'
                                            '<Relationship Id="rId2" Target="slides/slide1.xml"/>'
                                            '<Relationship Id="rId3" Target="slides/slide2.xml"/></Relationships>'),
        "ppt/slides/slide1.xml": _slide("Pricing", "Pro plan costs 49 EUR a month"),
        "ppt/slides/slide2.xml": _slide("Kestrel roadmap", "Launch in Q3"),
        "ppt/slides/_rels/slide2.xml.rels": (f'<Relationships xmlns="{PR}">'
                                             '<Relationship Id="rId1" Target="../notesSlides/notesSlide1.xml"/></Relationships>'),
        "ppt/notesSlides/notesSlide1.xml": (f'<p:notes xmlns:p="{P}" xmlns:a="{A}"><p:cSld><p:spTree><p:sp><p:txBody>'
                                            "<a:p><a:r><a:t>Mention the beta waitlist</a:t></a:r></a:p>"
                                            "<a:p><a:fld><a:t>2</a:t></a:fld></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:notes>"),
    }
    return _zip(files)


_ODF_NS = ('xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
           'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
           'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
           'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"')
ODF_MIME = {"odt": "application/vnd.oasis.opendocument.text",
            "ods": "application/vnd.oasis.opendocument.spreadsheet",
            "odp": "application/vnd.oasis.opendocument.presentation"}


def odf_bytes(kind: str) -> bytes:
    if kind == "odt":
        body = ('<office:text><text:h text:outline-level="2">Refund policy</text:h>'
                '<text:p>Refunds take<text:s text:c="2"/>14 days.<text:line-break/>Ask support.</text:p>'
                "<text:list><text:list-item><text:p>Keep the receipt</text:p></text:list-item></text:list></office:text>")
    elif kind == "ods":
        body = ('<office:spreadsheet><table:table table:name="Orders">'
                "<table:table-row><table:table-cell><text:p>region</text:p></table:table-cell>"
                "<table:table-cell><text:p>amount</text:p></table:table-cell></table:table-row>"
                "<table:table-row><table:table-cell><text:p>North</text:p></table:table-cell>"
                "<table:table-cell><text:p>120</text:p></table:table-cell>"
                '<table:table-cell table:number-columns-repeated="16384"/></table:table-row>'
                '<table:table-row table:number-rows-repeated="1048570"><table:table-cell/></table:table-row>'
                "</table:table></office:spreadsheet>")
    else:
        body = ('<office:presentation><draw:page draw:name="p1"><draw:frame><draw:text-box>'
                "<text:p>Quarterly review</text:p></draw:text-box></draw:frame></draw:page>"
                '<draw:page draw:name="p2"><draw:frame><draw:text-box><text:p>Next steps</text:p>'
                "</draw:text-box></draw:frame></draw:page></office:presentation>")
    content = f"<office:document-content {_ODF_NS}><office:body>{body}</office:body></office:document-content>"
    return _zip({"mimetype": ODF_MIME[kind], "content.xml": content,
                 "META-INF/manifest.xml": "<manifest/>"}, stored_first="mimetype")


def epub_bytes() -> bytes:
    opf = ('<package xmlns="http://www.idpf.org/2007/opf" xmlns:dc="http://purl.org/dc/elements/1.1/">'
           "<metadata><dc:title>The Kestrel Book</dc:title></metadata><manifest>"
           '<item id="c2" href="text/ch2.xhtml" media-type="application/xhtml+xml"/>'
           '<item id="c1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>'
           '<item id="css" href="style.css" media-type="text/css"/></manifest>'
           '<spine><itemref idref="c1"/><itemref idref="c2"/></spine></package>')
    page = '<html xmlns="http://www.w3.org/1999/xhtml"><body><h1>{}</h1><p>{}</p></body></html>'
    return _zip({
        "mimetype": "application/epub+zip",
        "META-INF/container.xml": ('<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
                                   '<rootfile full-path="OEBPS/content.opf"/></rootfiles></container>'),
        "OEBPS/content.opf": opf,
        "OEBPS/text/ch1.xhtml": page.format("Chapter one", "Messages are kept for fourteen days in the queue."),
        "OEBPS/text/ch2.xhtml": page.format("Chapter two", "Retries back off exponentially up to eight times."),
        "OEBPS/style.css": "p{}",
    }, stored_first="mimetype")


RTF = (r"{\rtf1\ansi\ansicpg1252\deff0{\fonttbl{\f0 Calibri;}}{\colortbl;\red0\green0\blue0;}"
       r"{\*\generator Msftedit;}\f0\fs22 Invoice for Caf\'e9 \u8364?49\par"
       r"{\b Total:} 49 EUR\par\pard Thanks \emdash  see you\par}")


def eml_bytes() -> bytes:
    msg = EmailMessage()
    msg["From"] = "Asha <asha@example.com>"
    msg["To"] = "team@example.com"
    msg["Subject"] = "Kestrel outage report"
    msg["Date"] = "Wed, 16 Dec 2026 10:00:00 +0530"
    msg.set_content("Plain body: the queue stalled for 12 minutes.")
    msg.add_alternative("<p>HTML body: the queue <b>stalled</b> for 12 minutes.</p>", subtype="html")
    msg.add_attachment(b"%PDF-1.7", maintype="application", subtype="pdf", filename="timeline.pdf")
    return msg.as_bytes()


HTML = ("<html><head><title>Status page</title><style>p{color:red}</style><script>alert(1)</script></head>"
        "<body><h2>Incidents</h2><p>All systems&nbsp;normal &amp; fast.</p>"
        "<table><tr><th>Service</th><th>Uptime</th></tr><tr><td>API</td><td>99.9%</td></tr></table>"
        '<ul><li>Queue</li><li>Billing</li></ul><img src="x.png" alt="status chart"></body></html>')
