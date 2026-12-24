"""Unit tests for chat/google_doc_export.py (Markdown -> Google Doc payload)."""

from __future__ import annotations

import io
import zipfile
from xml.etree import ElementTree as ET

import pytest
from PIL import Image

from chat import google_doc_export as gde

NS = {
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "wp": "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "pic": "http://schemas.openxmlformats.org/drawingml/2006/picture",
    "ct": "http://schemas.openxmlformats.org/package/2006/content-types",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
}


def _make_image(fmt: str, size: tuple[int, int] = (320, 160), color=(40, 120, 220)) -> bytes:
    mode = "RGB" if fmt == "JPEG" else "RGBA" if fmt in ("PNG", "WEBP") else "P"
    img = Image.new("RGB", size, color)
    if mode != "RGB":
        img = img.convert(mode)
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def _open_docx(payload: bytes) -> tuple[zipfile.ZipFile, ET.Element, dict[str, dict[str, str]]]:
    zf = zipfile.ZipFile(io.BytesIO(payload))
    # Every XML member in the archive must parse cleanly.
    for name in zf.namelist():
        if name.endswith(".xml") or name.endswith(".rels"):
            ET.fromstring(zf.read(name))
    doc_xml = ET.fromstring(zf.read("word/document.xml"))
    rels_xml = ET.fromstring(zf.read("word/_rels/document.xml.rels"))
    rels = {
        el.attrib["Id"]: dict(el.attrib)
        for el in rels_xml.findall("rel:Relationship", NS)
    }
    return zf, doc_xml, rels


class TestMarkdownFastPath:
    def test_text_only_stays_raw_markdown(self):
        md = "# Title\n\nJust text and a [link](https://example.com).\n"
        called = []
        payload, ctype = gde.prepare_google_doc_payload(
            md, lambda src: called.append(src) or None,
        )
        assert ctype == gde.MARKDOWN_CONTENT_TYPE
        assert payload == md.encode("utf-8")
        assert called == []

    def test_external_and_data_images_do_not_trigger_loader(self):
        md = "![ext](https://example.com/a.png)\n![d](data:image/png;base64,AAAA)\n"
        called = []
        payload, ctype = gde.prepare_google_doc_payload(
            md, lambda src: called.append(src) or None,
        )
        assert ctype == gde.MARKDOWN_CONTENT_TYPE
        assert payload == md.encode("utf-8")
        assert called == []

    def test_unresolved_local_images_fall_back_to_raw_markdown(self):
        md = "# Plan\n\n![missing](assets/nope.png)\n"
        payload, ctype = gde.prepare_google_doc_payload(md, lambda _src: None)
        assert ctype == gde.MARKDOWN_CONTENT_TYPE
        assert payload == md.encode("utf-8")


class TestDocxEmbedding:
    def test_embeds_png_jpeg_gif_and_transcodes_webp(self):
        png_bytes = _make_image("PNG", (400, 200))
        jpg_bytes = _make_image("JPEG", (2000, 1000))  # wider than page -> scaled
        gif_bytes = _make_image("GIF", (100, 100))
        webp_bytes = _make_image("WEBP", (240, 120))
        assets = {
            "assets/chart.png": png_bytes,
            "assets/photo.jpg": jpg_bytes,
            "assets/anim.gif": gif_bytes,
            "assets/diagram.webp": webp_bytes,
        }
        md = (
            "# Visual Report\n\n"
            "![Chart](assets/chart.png)\n\n"
            "![Photo](assets/photo.jpg)\n\n"
            "![Anim](assets/anim.gif)\n\n"
            "![Diagram](assets/diagram.webp)\n"
        )
        payload, ctype = gde.prepare_google_doc_payload(md, assets.get)
        assert ctype == gde.DOCX_CONTENT_TYPE

        zf, doc_xml, rels = _open_docx(payload)
        with zf:
            blips = doc_xml.findall(".//a:blip", NS)
            assert len(blips) == 4
            media_targets = []
            for blip in blips:
                rid = blip.attrib[f"{{{NS['r']}}}embed"]
                target = rels[rid]["Target"]
                media_targets.append(target)
                assert f"word/{target}" in zf.namelist()

            assert zf.read(f"word/{media_targets[0]}") == png_bytes
            assert zf.read(f"word/{media_targets[1]}") == jpg_bytes
            assert zf.read(f"word/{media_targets[2]}") == gif_bytes
            # WebP transcoded to valid PNG bytes for Google Docs compatibility.
            webp_embedded = zf.read(f"word/{media_targets[3]}")
            assert webp_embedded.startswith(b"\x89PNG\r\n\x1a\n")
            assert media_targets[3].endswith(".png")

            # Wide 2000x1000 JPEG must be scaled down to max page width (6.5") with 2:1 ratio.
            extents = doc_xml.findall(".//wp:extent", NS)
            jpg_cx = int(extents[1].attrib["cx"])
            jpg_cy = int(extents[1].attrib["cy"])
            assert jpg_cx == gde._MAX_IMAGE_WIDTH_EMU
            assert abs((jpg_cx / jpg_cy) - 2.0) < 0.01

            # Alt text preserved on wp:docPr descr and unique ids assigned.
            doc_prs = doc_xml.findall(".//wp:docPr", NS)
            assert [el.attrib.get("descr") for el in doc_prs] == [
                "Chart", "Photo", "Anim", "Diagram",
            ]
            assert len({el.attrib["id"] for el in doc_prs}) == 4

            # [Content_Types].xml declares png, jpeg, gif defaults.
            ct_xml = ET.fromstring(zf.read("[Content_Types].xml"))
            exts = {
                el.attrib["Extension"]: el.attrib["ContentType"]
                for el in ct_xml.findall("ct:Default", NS)
            }
            assert exts["png"] == "image/png"
            assert exts["jpeg"] == "image/jpeg"
            assert exts["gif"] == "image/gif"

    def test_duplicate_image_reuses_single_media_entry(self):
        png_bytes = _make_image("PNG", (200, 100))
        md = "![First](assets/a.png)\n\n![Second](assets/a.png)\n"
        payload, ctype = gde.prepare_google_doc_payload(
            md, lambda src: png_bytes if src == "assets/a.png" else None,
        )
        assert ctype == gde.DOCX_CONTENT_TYPE

        zf, doc_xml, rels = _open_docx(payload)
        with zf:
            media = [n for n in zf.namelist() if n.startswith("word/media/")]
            assert media == ["word/media/image1.png"]
            blips = doc_xml.findall(".//a:blip", NS)
            assert len(blips) == 2
            rids = [b.attrib[f"{{{NS['r']}}}embed"] for b in blips]
            assert rids[0] == rids[1]
            assert rels[rids[0]]["Target"] == "media/image1.png"
            # Even when rId is shared, docPr ids must be distinct.
            doc_pr_ids = [el.attrib["id"] for el in doc_xml.findall(".//wp:docPr", NS)]
            assert len(set(doc_pr_ids)) == 2

    def test_rich_markdown_formatting_and_safety(self):
        png_bytes = _make_image("PNG", (120, 80))
        md = (
            "# Heading One\n\n"
            "## Heading Two\n\n"
            "Paragraph with **bold**, *italic*, ~~strike~~, `inline`, "
            "[good](https://example.com/a?x=1&y=2), [bad](javascript:alert(1)), "
            "and <script>evil()</script>chars <&>.\n\n"
            "- Bullet 1\n"
            "  - Nested bullet\n"
            "- Bullet 2\n\n"
            "1. Step one\n"
            "2. Step two\n\n"
            "> Quoted line\n\n"
            "```python\n"
            "def f(x):\n"
            "    return x * 2\n"
            "```\n\n"
            "| Col A | Col B |\n"
            "| --- | --- |\n"
            "| v1 | v2 |\n\n"
            "---\n\n"
            "![Logo](assets/logo.png)\n"
        )
        payload, ctype = gde.prepare_google_doc_payload(
            md, lambda src: png_bytes if src == "assets/logo.png" else None,
        )
        assert ctype == gde.DOCX_CONTENT_TYPE

        zf, doc_xml, rels = _open_docx(payload)
        with zf:
            all_text = "".join(t.text or "" for t in doc_xml.findall(".//w:t", NS))
            assert "Heading One" in all_text
            assert "Heading Two" in all_text
            assert "bold" in all_text
            assert "strike" in all_text
            assert "def f(x):" in all_text
            assert "Col A" in all_text and "v2" in all_text
            assert "Quoted line" in all_text
            assert "evil()" not in all_text

            # Headings mapped to Heading1 / Heading2 styles.
            styles = [
                el.attrib[f"{{{NS['w']}}}val"]
                for el in doc_xml.findall(".//w:pStyle", NS)
            ]
            assert "Heading1" in styles
            assert "Heading2" in styles
            assert "CodeBlock" in styles

            # Strikethrough, bold, italic, table present.
            assert doc_xml.findall(".//w:strike", NS)
            assert doc_xml.findall(".//w:b", NS)
            assert doc_xml.findall(".//w:i", NS)
            assert len(doc_xml.findall(".//w:tbl", NS)) == 1

            # Only the safe https hyperlink gets an external relationship.
            ext_targets = [
                r["Target"]
                for r in rels.values()
                if r.get("TargetMode") == "External"
            ]
            assert ext_targets == ["https://example.com/a?x=1&y=2"]

    def test_non_image_bytes_ignored(self):
        md = "# Doc\n\n![fake](assets/fake.png)\n"
        payload, ctype = gde.prepare_google_doc_payload(
            md, lambda _src: b"<svg><script>alert(1)</script></svg>",
        )
        assert ctype == gde.MARKDOWN_CONTENT_TYPE

    def test_total_embedded_images_cap_enforced(self, monkeypatch):
        png_bytes = _make_image("PNG", (100, 100))
        monkeypatch.setattr(gde, "MAX_EMBEDDED_IMAGES_BYTES", len(png_bytes) - 1)
        md = "![a](assets/a.png)\n"
        with pytest.raises(gde.ExportPayloadTooLargeError):
            gde.prepare_google_doc_payload(md, lambda _src: png_bytes)
