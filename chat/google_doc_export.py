"""Markdown -> Google Doc upload payload builder with embedded local images.

Google Drive natively imports raw ``text/markdown`` into a Google Doc, but
Drive cannot fetch local Quest paths (Quest Doc ``assets/<name>`` or workspace
relative image paths) and does not reliably decode inline ``data:image/...``
base64 URIs during Markdown/HTML conversion. Uploading private images as
public Drive files would leak internal content and fails in orgs that block
public sharing.

Instead:
- When a markdown document references **no** resolvable local images, this
  module returns the original UTF-8 markdown with ``text/markdown; charset=UTF-8``
  so Google Drive's native Markdown importer runs unchanged.
- When at least one local image resolves, this module converts the markdown
  plus its embedded raster images into an in-memory OOXML ``.docx`` archive
  (``application/vnd.openxmlformats-officedocument.wordprocessingml.document``),
  which Google Drive converts natively into a Google Doc with all images
  embedded privately in a single authenticated multipart request.

Uses ``markdown`` (already a core dependency) plus the Python standard library
(``html.parser``, ``struct``, ``xml.etree.ElementTree``, ``zipfile``). PNG,
JPEG, and GIF are embedded natively with aspect-ratio-preserving dimensions;
WebP is transcoded to PNG when Pillow is installed (Google Docs' DOCX importer
does not support raw WebP) and otherwise falls back to the image's alt text.
"""

from __future__ import annotations

import io
import logging
import re
import struct
import zipfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Callable, Optional
from urllib.parse import unquote
from xml.etree import ElementTree as ET

import markdown as md_lib

from chat.docs.files import sniff_image_type

logger = logging.getLogger(__name__)

MARKDOWN_CONTENT_TYPE = "text/markdown; charset=UTF-8"
DOCX_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)

# Keep total embedded images well below Google Drive's 50 MB multipart cap.
MAX_EMBEDDED_IMAGES_BYTES = 35 * 1024 * 1024

# OOXML namespaces.
_NS_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
_NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_NS_PIC = "http://schemas.openxmlformats.org/drawingml/2006/picture"
_NS_XML = "http://www.w3.org/XML/1998/namespace"
_NS_CT = "http://schemas.openxmlformats.org/package/2006/content-types"
_NS_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"

_REL_OFFICE_DOC = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
)
_REL_STYLES = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles"
)
_REL_NUMBERING = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering"
)
_REL_IMAGE = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"
)
_REL_HYPERLINK = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
)

# 1 inch = 914400 EMU; 1 CSS px (at 96 DPI) = 9525 EMU.
_EMU_PER_PX = 9525
# US Letter (8.5" x 11") with 1" margins -> 6.5" wide x 8.5" max height.
_MAX_IMAGE_WIDTH_EMU = int(6.5 * 914400)
_MAX_IMAGE_HEIGHT_EMU = int(8.5 * 914400)
_DEFAULT_IMAGE_WIDTH_EMU = int(4.0 * 914400)
_DEFAULT_IMAGE_HEIGHT_EMU = int(3.0 * 914400)

_IMAGE_TYPE_META = {
    "png": ("png", "image/png"),
    "jpg": ("jpeg", "image/jpeg"),
    "gif": ("gif", "image/gif"),
}

_SAFE_LINK_SCHEMES = ("http://", "https://", "mailto:")

# GFM-style ~~strikethrough~~ outside fenced/inline code is handled cleanly by
# a lightweight regex pre-pass on non-code segments (python-markdown's built-in
# extensions do not ship strikethrough).
_STRIKE_RE = re.compile(r"(?<!~)~~(?!\s)(.+?)(?<!\s)~~(?!~)")
_CODE_SPAN_OR_FENCE_RE = re.compile(r"(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]+`)")

# Strip ASCII control characters forbidden in XML 1.0 (keep TAB, LF, CR).
_XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

ImageLoader = Callable[[str], Optional[bytes]]


class ExportPayloadTooLargeError(ValueError):
    """Raised when embedded images exceed ``MAX_EMBEDDED_IMAGES_BYTES``."""


# ---------------------------------------------------------------------------
# Image dimension & format helpers (pure stdlib + optional Pillow for WebP)
# ---------------------------------------------------------------------------


def _image_dimensions(data: bytes, fmt: str) -> Optional[tuple[int, int]]:
    """Return ``(width, height)`` in pixels from PNG/JPEG/GIF headers."""
    if fmt == "png" and len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", data[16:24])
        return (w, h) if w > 0 and h > 0 else None

    if fmt == "gif" and len(data) >= 10 and data[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", data[6:10])
        return (w, h) if w > 0 and h > 0 else None

    if fmt == "jpg" and len(data) >= 4 and data[:2] == b"\xff\xd8":
        pos = 2
        n = len(data)
        while pos < n - 1:
            if data[pos] != 0xFF:
                pos += 1
                continue
            while pos < n and data[pos] == 0xFF:
                pos += 1
            if pos >= n:
                break
            marker = data[pos]
            pos += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if pos + 2 > n:
                break
            (seg_len,) = struct.unpack(">H", data[pos:pos + 2])
            if seg_len < 2 or pos + seg_len > n:
                break
            # SOF0..SOF3, SOF5..SOF7, SOF9..SOF11, SOF13..SOF15
            if marker in (
                0xC0, 0xC1, 0xC2, 0xC3,
                0xC5, 0xC6, 0xC7,
                0xC9, 0xCA, 0xCB,
                0xCD, 0xCE, 0xCF,
            ):
                if seg_len >= 7:
                    h, w = struct.unpack(">HH", data[pos + 3:pos + 7])
                    return (w, h) if w > 0 and h > 0 else None
                break
            pos += seg_len
    return None


def _scale_to_emu(dims: Optional[tuple[int, int]]) -> tuple[int, int]:
    """Convert pixel dimensions to OOXML EMUs, scaled to fit the page."""
    if not dims:
        return _DEFAULT_IMAGE_WIDTH_EMU, _DEFAULT_IMAGE_HEIGHT_EMU
    w_px, h_px = dims
    cx = w_px * _EMU_PER_PX
    cy = h_px * _EMU_PER_PX
    scale = min(
        1.0,
        _MAX_IMAGE_WIDTH_EMU / cx if cx > 0 else 1.0,
        _MAX_IMAGE_HEIGHT_EMU / cy if cy > 0 else 1.0,
    )
    return max(1, int(round(cx * scale))), max(1, int(round(cy * scale)))


def _prepare_docx_image(raw: bytes) -> Optional[tuple[bytes, str, str, tuple[int, int]]]:
    """Validate and normalize raw image bytes for OOXML embedding.

    Returns ``(bytes, ext, mime, (cx_emu, cy_emu))`` or ``None`` if unsupported.
    WebP is transcoded to PNG when Pillow is available because Google Docs'
    DOCX importer does not support WebP inside ``word/media/``.
    """
    fmt = sniff_image_type(raw)
    if fmt is None:
        return None
    if fmt == "webp":
        try:
            from PIL import Image

            with Image.open(io.BytesIO(raw)) as img:
                out = io.BytesIO()
                img.save(out, format="PNG")
                raw = out.getvalue()
            fmt = "png"
        except Exception:
            logger.debug("[google_doc_export] Skipping WebP image (cannot transcode)")
            return None
    ext, mime = _IMAGE_TYPE_META[fmt]
    dims = _scale_to_emu(_image_dimensions(raw, fmt))
    return raw, ext, mime, dims


# ---------------------------------------------------------------------------
# HTML tree parser (over python-markdown output)
# ---------------------------------------------------------------------------


@dataclass
class _Node:
    tag: str  # "#text" for text leaves, "#root" for root
    attrs: dict[str, str] = field(default_factory=dict)
    text: str = ""
    children: list["_Node"] = field(default_factory=list)


_VOID_TAGS = frozenset({"br", "hr", "img"})
_DROP_CONTENT_TAGS = frozenset({"script", "style", "svg", "iframe", "object", "noscript"})


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("#root")
        self._stack = [self.root]
        self._drop_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        tag_l = tag.lower()
        if self._drop_depth > 0 or tag_l in _DROP_CONTENT_TAGS:
            if tag_l not in _VOID_TAGS:
                self._drop_depth += 1
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        node = _Node(tag_l, attrs=attr_map)
        self._stack[-1].children.append(node)
        if tag_l not in _VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, Optional[str]]],
    ) -> None:
        tag_l = tag.lower()
        if self._drop_depth > 0 or tag_l in _DROP_CONTENT_TAGS:
            return
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        self._stack[-1].children.append(_Node(tag_l, attrs=attr_map))

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if self._drop_depth > 0:
            if tag_l not in _VOID_TAGS:
                self._drop_depth -= 1
            return
        if tag_l in _VOID_TAGS:
            return
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == tag_l:
                del self._stack[i:]
                break

    def handle_data(self, data: str) -> None:
        if self._drop_depth == 0 and data:
            self._stack[-1].children.append(_Node("#text", text=data))


def _apply_strikethrough(md_text: str) -> str:
    """Convert ``~~text~~`` outside code fences and inline code into ``<del>``."""
    parts = _CODE_SPAN_OR_FENCE_RE.split(md_text)
    for i in range(0, len(parts), 2):
        parts[i] = _STRIKE_RE.sub(r"<del>\1</del>", parts[i])
    return "".join(parts)


def _markdown_to_tree(md_text: str) -> _Node:
    html_str = md_lib.markdown(
        _apply_strikethrough(md_text),
        extensions=["tables", "fenced_code", "sane_lists"],
    )
    builder = _TreeBuilder()
    builder.feed(html_str)
    builder.close()
    return builder.root


def _collect_img_srcs(node: _Node, out: list[str]) -> None:
    if node.tag == "img":
        src = (node.attrs.get("src") or "").strip()
        if src:
            out.append(src)
        return
    for child in node.children:
        _collect_img_srcs(child, out)


# ---------------------------------------------------------------------------
# OOXML (.docx) builder
# ---------------------------------------------------------------------------


def _q(ns: str, local: str) -> str:
    return f"{{{ns}}}{local}"


def _clean_xml_text(text: str) -> str:
    return _XML_ILLEGAL_RE.sub("", text)


def _w(local: str, **attrs: str) -> ET.Element:
    return ET.Element(
        _q(_NS_W, local),
        {_q(_NS_W, k): v for k, v in attrs.items()},
    )


def _w_sub(parent: ET.Element, local: str, **attrs: str) -> ET.Element:
    return ET.SubElement(
        parent,
        _q(_NS_W, local),
        {_q(_NS_W, k): v for k, v in attrs.items()},
    )


@dataclass(frozen=True)
class _RunStyle:
    bold: bool = False
    italic: bool = False
    strike: bool = False
    underline: bool = False
    code: bool = False
    color: Optional[str] = None


@dataclass
class _EmbeddedImage:
    rel_id: str
    filename: str
    ext: str
    mime: str
    data: bytes
    cx: int
    cy: int


class _DocxBuilder:
    def __init__(
        self,
        resolved_images: dict[str, tuple[bytes, str, str, tuple[int, int]]],
    ) -> None:
        self._resolved_images = resolved_images
        self._next_rel_num = 3  # rId1 = styles, rId2 = numbering
        self._next_doc_pr_id = 1
        self._next_img_num = 1
        self._embedded_by_src: dict[str, _EmbeddedImage] = {}
        self._embedded_list: list[_EmbeddedImage] = []
        self._hyperlinks: list[tuple[str, str]] = []  # (rId, target_url)
        self._next_num_id = 3  # 1 = bullets, 2 = first ordered list
        self._ordered_num_ids: list[int] = []

        self._doc = _w("document")
        self._body = _w_sub(self._doc, "body")

    def _alloc_rel_id(self) -> str:
        rid = f"rId{self._next_rel_num}"
        self._next_rel_num += 1
        return rid

    def _embed_image(self, src: str) -> Optional[_EmbeddedImage]:
        if src in self._embedded_by_src:
            return self._embedded_by_src[src]
        info = self._resolved_images.get(src)
        if info is None:
            return None
        raw, ext, mime, (cx, cy) = info
        rel_id = self._alloc_rel_id()
        filename = f"image{self._next_img_num}.{ext}"
        self._next_img_num += 1
        entry = _EmbeddedImage(
            rel_id=rel_id,
            filename=filename,
            ext=ext,
            mime=mime,
            data=raw,
            cx=cx,
            cy=cy,
        )
        self._embedded_by_src[src] = entry
        self._embedded_list.append(entry)
        return entry

    def _add_hyperlink_rel(self, href: str) -> Optional[str]:
        href_clean = href.strip()
        if not href_clean.lower().startswith(_SAFE_LINK_SCHEMES):
            return None
        rel_id = self._alloc_rel_id()
        self._hyperlinks.append((rel_id, href_clean))
        return rel_id

    def _alloc_ordered_num_id(self) -> int:
        num_id = self._next_num_id
        self._next_num_id += 1
        self._ordered_num_ids.append(num_id)
        return num_id

    def _make_drawing(self, img: _EmbeddedImage, alt: str) -> ET.Element:
        doc_pr_id = str(self._next_doc_pr_id)
        self._next_doc_pr_id += 1
        cx_s, cy_s = str(img.cx), str(img.cy)

        drawing = _w("drawing")
        inline = ET.SubElement(
            drawing,
            _q(_NS_WP, "inline"),
            {"distT": "0", "distB": "0", "distL": "0", "distR": "0"},
        )
        ET.SubElement(inline, _q(_NS_WP, "extent"), {"cx": cx_s, "cy": cy_s})
        ET.SubElement(
            inline,
            _q(_NS_WP, "effectExtent"),
            {"l": "0", "t": "0", "r": "0", "b": "0"},
        )
        doc_pr_attrs = {"id": doc_pr_id, "name": img.filename}
        clean_alt = _clean_xml_text(alt).strip()
        if clean_alt:
            doc_pr_attrs["descr"] = clean_alt
        ET.SubElement(inline, _q(_NS_WP, "docPr"), doc_pr_attrs)
        cnv = ET.SubElement(inline, _q(_NS_WP, "cNvGraphicFramePr"))
        ET.SubElement(
            cnv,
            _q(_NS_A, "graphicFrameLocks"),
            {"noChangeAspect": "1"},
        )
        graphic = ET.SubElement(inline, _q(_NS_A, "graphic"))
        graphic_data = ET.SubElement(
            graphic,
            _q(_NS_A, "graphicData"),
            {"uri": _NS_PIC},
        )
        pic = ET.SubElement(graphic_data, _q(_NS_PIC, "pic"))
        nv_pic_pr = ET.SubElement(pic, _q(_NS_PIC, "nvPicPr"))
        ET.SubElement(
            nv_pic_pr,
            _q(_NS_PIC, "cNvPr"),
            {"id": doc_pr_id, "name": img.filename},
        )
        ET.SubElement(nv_pic_pr, _q(_NS_PIC, "cNvPicPr"))
        blip_fill = ET.SubElement(pic, _q(_NS_PIC, "blipFill"))
        ET.SubElement(
            blip_fill,
            _q(_NS_A, "blip"),
            {_q(_NS_R, "embed"): img.rel_id},
        )
        stretch = ET.SubElement(blip_fill, _q(_NS_A, "stretch"))
        ET.SubElement(stretch, _q(_NS_A, "fillRect"))
        sp_pr = ET.SubElement(pic, _q(_NS_PIC, "spPr"))
        xfrm = ET.SubElement(sp_pr, _q(_NS_A, "xfrm"))
        ET.SubElement(xfrm, _q(_NS_A, "off"), {"x": "0", "y": "0"})
        ET.SubElement(xfrm, _q(_NS_A, "ext"), {"cx": cx_s, "cy": cy_s})
        prst_geom = ET.SubElement(
            sp_pr, _q(_NS_A, "prstGeom"), {"prst": "rect"},
        )
        ET.SubElement(prst_geom, _q(_NS_A, "avLst"))
        return drawing

    def _append_run(
        self,
        parent: ET.Element,
        text: str,
        style: _RunStyle,
    ) -> None:
        cleaned = _clean_xml_text(text)
        if not cleaned:
            return
        run = _w_sub(parent, "r")
        rpr = self._build_rpr(style)
        if rpr is not None:
            run.append(rpr)
        lines = cleaned.split("\n")
        for idx, line in enumerate(lines):
            if idx > 0:
                _w_sub(run, "br")
            if line:
                t = _w_sub(run, "t")
                t.set(_q(_NS_XML, "space"), "preserve")
                t.text = line

    def _build_rpr(self, style: _RunStyle) -> Optional[ET.Element]:
        if (
            not style.bold
            and not style.italic
            and not style.strike
            and not style.underline
            and not style.code
            and not style.color
        ):
            return None
        rpr = _w("rPr")
        if style.bold:
            _w_sub(rpr, "b")
        if style.italic:
            _w_sub(rpr, "i")
        if style.strike:
            _w_sub(rpr, "strike")
        if style.underline:
            _w_sub(rpr, "u", val="single")
        if style.code:
            _w_sub(
                rpr,
                "rFonts",
                ascii="Courier New",
                hAnsi="Courier New",
                cs="Courier New",
            )
            _w_sub(rpr, "sz", val="20")
            _w_sub(rpr, "shd", val="clear", color="auto", fill="F0F0F0")
        if style.color:
            _w_sub(rpr, "color", val=style.color)
        return rpr

    def _append_inline(
        self,
        parent: ET.Element,
        node: _Node,
        style: _RunStyle,
        *,
        in_pre: bool = False,
    ) -> None:
        tag = node.tag
        if tag == "#text":
            text = node.text
            if not in_pre:
                # Collapse HTML source newlines/whitespace like browsers do.
                text = re.sub(r"[ \t\r\n]+", " ", text)
            self._append_run(parent, text, style)
            return
        if tag == "br":
            run = _w_sub(parent, "r")
            _w_sub(run, "br")
            return
        if tag == "img":
            src = (node.attrs.get("src") or "").strip()
            alt = node.attrs.get("alt") or ""
            embedded = self._embed_image(src)
            if embedded is not None:
                run = _w_sub(parent, "r")
                run.append(self._make_drawing(embedded, alt))
            elif alt:
                self._append_run(parent, alt, _RunStyle(italic=True, color="666666"))
            return
        if tag == "a":
            href = node.attrs.get("href") or ""
            rel_id = self._add_hyperlink_rel(href)
            link_style = _RunStyle(
                bold=style.bold,
                italic=style.italic,
                strike=style.strike,
                underline=True,
                code=style.code,
                color="1155CC",
            )
            if rel_id is not None:
                hl = ET.SubElement(
                    parent, _q(_NS_W, "hyperlink"), {_q(_NS_R, "id"): rel_id},
                )
                for child in node.children:
                    self._append_inline(hl, child, link_style, in_pre=in_pre)
            else:
                for child in node.children:
                    self._append_inline(parent, child, style, in_pre=in_pre)
            return

        next_style = style
        if tag in ("strong", "b"):
            next_style = _RunStyle(
                bold=True,
                italic=style.italic,
                strike=style.strike,
                underline=style.underline,
                code=style.code,
                color=style.color,
            )
        elif tag in ("em", "i"):
            next_style = _RunStyle(
                bold=style.bold,
                italic=True,
                strike=style.strike,
                underline=style.underline,
                code=style.code,
                color=style.color,
            )
        elif tag in ("del", "s"):
            next_style = _RunStyle(
                bold=style.bold,
                italic=style.italic,
                strike=True,
                underline=style.underline,
                code=style.code,
                color=style.color,
            )
        elif tag == "u":
            next_style = _RunStyle(
                bold=style.bold,
                italic=style.italic,
                strike=style.strike,
                underline=True,
                code=style.code,
                color=style.color,
            )
        elif tag == "code":
            next_style = _RunStyle(
                bold=style.bold,
                italic=style.italic,
                strike=style.strike,
                underline=style.underline,
                code=True,
                color=style.color,
            )
        for child in node.children:
            self._append_inline(parent, child, next_style, in_pre=in_pre)

    def _new_paragraph(
        self,
        container: ET.Element,
        *,
        style_id: Optional[str] = None,
        list_num_id: Optional[int] = None,
        list_level: int = 0,
        quote_depth: int = 0,
    ) -> ET.Element:
        p = _w_sub(container, "p")
        ppr = _w("pPr")
        has_ppr = False
        if style_id:
            _w_sub(ppr, "pStyle", val=style_id)
            has_ppr = True
        if list_num_id is not None:
            num_pr = _w_sub(ppr, "numPr")
            _w_sub(num_pr, "ilvl", val=str(min(list_level, 8)))
            _w_sub(num_pr, "numId", val=str(list_num_id))
            has_ppr = True
        if quote_depth > 0:
            _w_sub(ppr, "ind", left=str(360 * quote_depth))
            pbdr = _w_sub(ppr, "pBdr")
            _w_sub(
                pbdr, "left", val="single", sz="12", space="8", color="CCCCCC",
            )
            has_ppr = True
        if has_ppr:
            p.append(ppr)
        return p

    def _render_blocks(
        self,
        container: ET.Element,
        nodes: list[_Node],
        *,
        quote_depth: int = 0,
        list_level: int = 0,
        base_style: _RunStyle = _RunStyle(),
    ) -> None:
        inline_buf: list[_Node] = []

        def flush_inline() -> None:
            if not inline_buf:
                return
            # Skip pure-whitespace text runs between block elements.
            if all(n.tag == "#text" and not n.text.strip() for n in inline_buf):
                inline_buf.clear()
                return
            p = self._new_paragraph(container, quote_depth=quote_depth)
            for item in inline_buf:
                self._append_inline(p, item, base_style)
            inline_buf.clear()

        for node in nodes:
            tag = node.tag
            if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
                flush_inline()
                level = tag[1]
                p = self._new_paragraph(
                    container, style_id=f"Heading{level}", quote_depth=quote_depth,
                )
                for child in node.children:
                    self._append_inline(p, child, base_style)
            elif tag == "p":
                flush_inline()
                p = self._new_paragraph(container, quote_depth=quote_depth)
                for child in node.children:
                    self._append_inline(p, child, base_style)
            elif tag == "blockquote":
                flush_inline()
                q_style = _RunStyle(
                    bold=base_style.bold,
                    italic=base_style.italic,
                    strike=base_style.strike,
                    underline=base_style.underline,
                    code=base_style.code,
                    color="555555",
                )
                self._render_blocks(
                    container,
                    node.children,
                    quote_depth=quote_depth + 1,
                    list_level=list_level,
                    base_style=q_style,
                )
            elif tag in ("ul", "ol"):
                flush_inline()
                num_id = 1 if tag == "ul" else self._alloc_ordered_num_id()
                self._render_list(
                    container,
                    node,
                    num_id=num_id,
                    list_level=list_level,
                    quote_depth=quote_depth,
                    base_style=base_style,
                )
            elif tag == "pre":
                flush_inline()
                self._render_code_block(container, node, quote_depth=quote_depth)
            elif tag == "table":
                flush_inline()
                self._render_table(container, node)
            elif tag == "hr":
                flush_inline()
                p = _w_sub(container, "p")
                ppr = _w_sub(p, "pPr")
                pbdr = _w_sub(ppr, "pBdr")
                _w_sub(
                    pbdr, "bottom", val="single", sz="6", space="1", color="CCCCCC",
                )
            elif tag in ("div", "section", "article"):
                flush_inline()
                self._render_blocks(
                    container,
                    node.children,
                    quote_depth=quote_depth,
                    list_level=list_level,
                    base_style=base_style,
                )
            else:
                inline_buf.append(node)

        flush_inline()

    def _render_list(
        self,
        container: ET.Element,
        list_node: _Node,
        *,
        num_id: int,
        list_level: int,
        quote_depth: int,
        base_style: _RunStyle,
    ) -> None:
        for child in list_node.children:
            if child.tag != "li":
                continue
            inline_part: list[_Node] = []
            block_children: list[_Node] = []
            # Split an <li> into its leading inline/first-paragraph content
            # and any nested sub-lists or subsequent blocks.
            first_para_done = False
            for li_child in child.children:
                if li_child.tag in ("ul", "ol", "pre", "table", "blockquote", "hr"):
                    first_para_done = True
                    block_children.append(li_child)
                elif li_child.tag == "p":
                    if not first_para_done and not inline_part:
                        inline_part.extend(li_child.children)
                        first_para_done = True
                    else:
                        block_children.append(li_child)
                else:
                    if not first_para_done:
                        inline_part.append(li_child)
                    else:
                        block_children.append(li_child)

            p = self._new_paragraph(
                container,
                list_num_id=num_id,
                list_level=list_level,
                quote_depth=quote_depth,
            )
            for item in inline_part:
                self._append_inline(p, item, base_style)

            for blk in block_children:
                if blk.tag in ("ul", "ol"):
                    sub_num_id = 1 if blk.tag == "ul" else self._alloc_ordered_num_id()
                    self._render_list(
                        container,
                        blk,
                        num_id=sub_num_id,
                        list_level=list_level + 1,
                        quote_depth=quote_depth,
                        base_style=base_style,
                    )
                else:
                    self._render_blocks(
                        container,
                        [blk],
                        quote_depth=quote_depth,
                        list_level=list_level + 1,
                        base_style=base_style,
                    )

    def _render_code_block(
        self, container: ET.Element, pre_node: _Node, *, quote_depth: int,
    ) -> None:
        text_parts: list[str] = []

        def collect_text(n: _Node) -> None:
            if n.tag == "#text":
                text_parts.append(n.text)
            for c in n.children:
                collect_text(c)

        collect_text(pre_node)
        raw_code = "".join(text_parts)
        if raw_code.endswith("\n"):
            raw_code = raw_code[:-1]

        p = _w_sub(container, "p")
        ppr = _w_sub(p, "pPr")
        _w_sub(ppr, "pStyle", val="CodeBlock")
        if quote_depth > 0:
            _w_sub(ppr, "ind", left=str(360 * quote_depth + 180))
        run = _w_sub(p, "r")
        rpr = _w_sub(run, "rPr")
        _w_sub(
            rpr,
            "rFonts",
            ascii="Courier New",
            hAnsi="Courier New",
            cs="Courier New",
        )
        _w_sub(rpr, "sz", val="19")
        cleaned = _clean_xml_text(raw_code)
        lines = cleaned.split("\n")
        for idx, line in enumerate(lines):
            if idx > 0:
                _w_sub(run, "br")
            if line:
                t = _w_sub(run, "t")
                t.set(_q(_NS_XML, "space"), "preserve")
                t.text = line

    def _render_table(self, container: ET.Element, table_node: _Node) -> None:
        rows: list[_Node] = []

        def gather_rows(n: _Node) -> None:
            if n.tag == "tr":
                rows.append(n)
                return
            for c in n.children:
                gather_rows(c)

        gather_rows(table_node)
        if not rows:
            return

        tbl = _w_sub(container, "tbl")
        tbl_pr = _w_sub(tbl, "tblPr")
        _w_sub(tbl_pr, "tblW", w="0", type="auto")
        borders = _w_sub(tbl_pr, "tblBorders")
        for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
            _w_sub(
                borders, side, val="single", sz="4", space="0", color="D0D0D0",
            )
        cell_mar = _w_sub(tbl_pr, "tblCellMar")
        for side, val in (("top", "80"), ("bottom", "80"), ("left", "120"), ("right", "120")):
            _w_sub(cell_mar, side, w=val, type="dxa")

        for row_node in rows:
            cells = [c for c in row_node.children if c.tag in ("th", "td")]
            if not cells:
                continue
            tr = _w_sub(tbl, "tr")
            if all(c.tag == "th" for c in cells):
                tr_pr = _w_sub(tr, "trPr")
                _w_sub(tr_pr, "tblHeader")
            for cell in cells:
                is_header = cell.tag == "th"
                tc = _w_sub(tr, "tc")
                tc_pr = _w_sub(tc, "tcPr")
                if is_header:
                    _w_sub(
                        tc_pr, "shd", val="clear", color="auto", fill="F2F2F2",
                    )
                p = _w_sub(tc, "p")
                cell_style = _RunStyle(bold=is_header)
                for item in cell.children:
                    self._append_inline(p, item, cell_style)

    def build_bytes(self, root: _Node) -> bytes:
        self._render_blocks(self._body, root.children)
        # Ensure body ends with a valid section properties element (required by OOXML).
        sect_pr = _w_sub(self._body, "sectPr")
        _w_sub(sect_pr, "pgSz", w="12240", h="15840")
        _w_sub(
            sect_pr,
            "pgMar",
            top="1440",
            right="1440",
            bottom="1440",
            left="1440",
            header="720",
            footer="720",
            gutter="0",
        )

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", self._content_types_xml())
            zf.writestr("_rels/.rels", self._root_rels_xml())
            zf.writestr("word/_rels/document.xml.rels", self._doc_rels_xml())
            zf.writestr("word/styles.xml", _STYLES_XML)
            zf.writestr("word/numbering.xml", self._numbering_xml())
            zf.writestr("word/document.xml", _serialize_xml(self._doc))
            for img in self._embedded_list:
                # Images are already compressed; ZIP_STORED avoids wasted CPU.
                zf.writestr(
                    f"word/media/{img.filename}",
                    img.data,
                    compress_type=zipfile.ZIP_STORED,
                )
        return buf.getvalue()

    def _content_types_xml(self) -> bytes:
        types = ET.Element("Types", {"xmlns": _NS_CT})
        defaults: list[tuple[str, str]] = [
            ("rels", "application/vnd.openxmlformats-package.relationships+xml"),
            ("xml", "application/xml"),
        ]
        seen_exts = {"rels", "xml"}
        for img in self._embedded_list:
            if img.ext not in seen_exts:
                seen_exts.add(img.ext)
                defaults.append((img.ext, img.mime))
        for ext, ctype in defaults:
            ET.SubElement(
                types, "Default", {"Extension": ext, "ContentType": ctype},
            )
        overrides = [
            (
                "/word/document.xml",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
            ),
            (
                "/word/styles.xml",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml",
            ),
            (
                "/word/numbering.xml",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml",
            ),
        ]
        for part, ctype in overrides:
            ET.SubElement(
                types, "Override", {"PartName": part, "ContentType": ctype},
            )
        return ET.tostring(types, encoding="utf-8", xml_declaration=True)

    def _root_rels_xml(self) -> bytes:
        rels = ET.Element("Relationships", {"xmlns": _NS_PKG_REL})
        ET.SubElement(
            rels,
            "Relationship",
            {"Id": "rId1", "Type": _REL_OFFICE_DOC, "Target": "word/document.xml"},
        )
        return ET.tostring(rels, encoding="utf-8", xml_declaration=True)

    def _doc_rels_xml(self) -> bytes:
        rels = ET.Element("Relationships", {"xmlns": _NS_PKG_REL})
        ET.SubElement(
            rels,
            "Relationship",
            {"Id": "rId1", "Type": _REL_STYLES, "Target": "styles.xml"},
        )
        ET.SubElement(
            rels,
            "Relationship",
            {"Id": "rId2", "Type": _REL_NUMBERING, "Target": "numbering.xml"},
        )
        for img in self._embedded_list:
            ET.SubElement(
                rels,
                "Relationship",
                {
                    "Id": img.rel_id,
                    "Type": _REL_IMAGE,
                    "Target": f"media/{img.filename}",
                },
            )
        for rel_id, target in self._hyperlinks:
            ET.SubElement(
                rels,
                "Relationship",
                {
                    "Id": rel_id,
                    "Type": _REL_HYPERLINK,
                    "Target": target,
                    "TargetMode": "External",
                },
            )
        return ET.tostring(rels, encoding="utf-8", xml_declaration=True)

    def _numbering_xml(self) -> bytes:
        numbering = _w("numbering")

        # Abstract 0: bullet list (levels 0..8)
        abs_bullet = _w_sub(numbering, "abstractNum", abstractNumId="0")
        bullets = ("•", "◦", "▪")
        for lvl_idx in range(9):
            lvl = _w_sub(abs_bullet, "lvl", ilvl=str(lvl_idx))
            _w_sub(lvl, "start", val="1")
            _w_sub(lvl, "numFmt", val="bullet")
            _w_sub(lvl, "lvlText", val=bullets[lvl_idx % len(bullets)])
            _w_sub(lvl, "lvlJc", val="left")
            ppr = _w_sub(lvl, "pPr")
            _w_sub(ppr, "ind", left=str(720 * (lvl_idx + 1)), hanging="360")

        # Abstract 1: ordered list (levels 0..8)
        abs_decimal = _w_sub(numbering, "abstractNum", abstractNumId="1")
        fmts = ("decimal", "lowerLetter", "lowerRoman")
        for lvl_idx in range(9):
            lvl = _w_sub(abs_decimal, "lvl", ilvl=str(lvl_idx))
            _w_sub(lvl, "start", val="1")
            _w_sub(lvl, "numFmt", val=fmts[lvl_idx % len(fmts)])
            _w_sub(lvl, "lvlText", val=f"%{lvl_idx + 1}.")
            _w_sub(lvl, "lvlJc", val="left")
            ppr = _w_sub(lvl, "pPr")
            _w_sub(ppr, "ind", left=str(720 * (lvl_idx + 1)), hanging="360")

        # numId=1 -> bullets
        num_b = _w_sub(numbering, "num", numId="1")
        _w_sub(num_b, "abstractNumId", val="0")

        # Separate numId per <ol> with startOverride=1 so each list restarts at 1.
        for num_id in self._ordered_num_ids:
            num_o = _w_sub(numbering, "num", numId=str(num_id))
            _w_sub(num_o, "abstractNumId", val="1")
            ov = _w_sub(num_o, "lvlOverride", ilvl="0")
            _w_sub(ov, "startOverride", val="1")

        return _serialize_xml(numbering)


def _serialize_xml(elem: ET.Element) -> bytes:
    ET.register_namespace("w", _NS_W)
    ET.register_namespace("r", _NS_R)
    ET.register_namespace("wp", _NS_WP)
    ET.register_namespace("a", _NS_A)
    ET.register_namespace("pic", _NS_PIC)
    return ET.tostring(elem, encoding="utf-8", xml_declaration=True)


_STYLES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    f'<w:styles xmlns:w="{_NS_W}">'
    "<w:docDefaults>"
    "<w:rPrDefault><w:rPr>"
    '<w:rFonts w:ascii="Arial" w:hAnsi="Arial" w:cs="Arial"/>'
    '<w:sz w:val="22"/><w:szCs w:val="22"/>'
    "</w:rPr></w:rPrDefault>"
    "<w:pPrDefault><w:pPr>"
    '<w:spacing w:after="120" w:line="276" w:lineRule="auto"/>'
    "</w:pPr></w:pPrDefault>"
    "</w:docDefaults>"
    '<w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
    '<w:name w:val="Normal"/>'
    "</w:style>"
    '<w:style w:type="paragraph" w:styleId="Heading1">'
    '<w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/>'
    '<w:pPr><w:keepNext/><w:spacing w:before="320" w:after="120"/><w:outlineLvl w:val="0"/></w:pPr>'
    '<w:rPr><w:b/><w:sz w:val="40"/><w:szCs w:val="40"/></w:rPr>'
    "</w:style>"
    '<w:style w:type="paragraph" w:styleId="Heading2">'
    '<w:name w:val="heading 2"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/>'
    '<w:pPr><w:keepNext/><w:spacing w:before="280" w:after="100"/><w:outlineLvl w:val="1"/></w:pPr>'
    '<w:rPr><w:b/><w:sz w:val="32"/><w:szCs w:val="32"/></w:rPr>'
    "</w:style>"
    '<w:style w:type="paragraph" w:styleId="Heading3">'
    '<w:name w:val="heading 3"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/>'
    '<w:pPr><w:keepNext/><w:spacing w:before="240" w:after="80"/><w:outlineLvl w:val="2"/></w:pPr>'
    '<w:rPr><w:b/><w:sz w:val="28"/><w:szCs w:val="28"/></w:rPr>'
    "</w:style>"
    '<w:style w:type="paragraph" w:styleId="Heading4">'
    '<w:name w:val="heading 4"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/>'
    '<w:pPr><w:keepNext/><w:spacing w:before="200" w:after="80"/><w:outlineLvl w:val="3"/></w:pPr>'
    '<w:rPr><w:b/><w:sz w:val="24"/><w:szCs w:val="24"/></w:rPr>'
    "</w:style>"
    '<w:style w:type="paragraph" w:styleId="Heading5">'
    '<w:name w:val="heading 5"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/>'
    '<w:pPr><w:keepNext/><w:spacing w:before="180" w:after="60"/><w:outlineLvl w:val="4"/></w:pPr>'
    '<w:rPr><w:b/><w:sz w:val="22"/><w:szCs w:val="22"/></w:rPr>'
    "</w:style>"
    '<w:style w:type="paragraph" w:styleId="Heading6">'
    '<w:name w:val="heading 6"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/>'
    '<w:pPr><w:keepNext/><w:spacing w:before="160" w:after="60"/><w:outlineLvl w:val="5"/></w:pPr>'
    '<w:rPr><w:b/><w:color w:val="555555"/><w:sz w:val="22"/><w:szCs w:val="22"/></w:rPr>'
    "</w:style>"
    '<w:style w:type="paragraph" w:styleId="CodeBlock">'
    '<w:name w:val="Code Block"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:shd w:val="clear" w:color="auto" w:fill="F5F5F5"/>'
    '<w:ind w:left="180" w:right="180"/>'
    '<w:spacing w:before="120" w:after="120" w:line="240" w:lineRule="auto"/></w:pPr>'
    '<w:rPr><w:rFonts w:ascii="Courier New" w:hAnsi="Courier New" w:cs="Courier New"/>'
    '<w:sz w:val="19"/><w:szCs w:val="19"/></w:rPr>'
    "</w:style>"
    "</w:styles>"
).encode("utf-8")


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def prepare_google_doc_payload(
    markdown_text: str,
    image_loader: Optional[ImageLoader] = None,
) -> tuple[bytes, str]:
    """Build the upload ``(payload_bytes, content_type)`` for Google Drive.

    If ``image_loader`` is provided and at least one ``<img>`` referenced in
    ``markdown_text`` resolves to a supported local raster image, builds an
    in-memory ``.docx`` with all resolved images embedded. Otherwise returns
    the raw UTF-8 markdown bytes so Drive uses its native Markdown importer.

    Raises:
        ExportPayloadTooLargeError: total embedded image bytes exceed
            ``MAX_EMBEDDED_IMAGES_BYTES``.
    """
    if image_loader is None or not markdown_text:
        return markdown_text.encode("utf-8"), MARKDOWN_CONTENT_TYPE

    root = _markdown_to_tree(markdown_text)
    srcs: list[str] = []
    _collect_img_srcs(root, srcs)
    if not srcs:
        return markdown_text.encode("utf-8"), MARKDOWN_CONTENT_TYPE

    resolved: dict[str, tuple[bytes, str, str, tuple[int, int]]] = {}
    total_bytes = 0
    seen_srcs: set[str] = set()
    for src in srcs:
        if src in seen_srcs:
            continue
        seen_srcs.add(src)
        # Never ask the loader for external URLs or data URIs.
        lower = src.lower()
        if lower.startswith(("http://", "https://", "data:", "mailto:", "//")):
            continue
        raw = image_loader(unquote(src))
        if not raw:
            continue
        prepared = _prepare_docx_image(raw)
        if prepared is None:
            continue
        img_bytes = prepared[0]
        total_bytes += len(img_bytes)
        if total_bytes > MAX_EMBEDDED_IMAGES_BYTES:
            raise ExportPayloadTooLargeError(
                "Embedded images exceed the 35 MB Google Docs upload limit."
            )
        resolved[src] = prepared

    if not resolved:
        return markdown_text.encode("utf-8"), MARKDOWN_CONTENT_TYPE

    builder = _DocxBuilder(resolved)
    return builder.build_bytes(root), DOCX_CONTENT_TYPE
