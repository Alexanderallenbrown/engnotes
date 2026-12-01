#!/usr/bin/env python3
"""
migrate_onenote_to_engnotes.py
Offline migrator that converts a OneNote Desktop export (.mht Single File Web Page
or .docx Word Document) into an EngNotes `course-manifest.json` bundle.

How to export from OneNote Desktop (Windows):
  File -> Export -> Notebook (or Section) -> Single File Web Page (*.mht) [recommended]
  or Word Document (*.docx)

Usage:
  python3 migrate_onenote_to_engnotes.py \
    --input "./ME377_Notebook.mht" \
    --out "./course-manifest.json" \
    --course-title "ME 377 — Course Notes" \
    --format "16:9"
"""

import argparse
import base64
import email
import json
import mimetypes
import quopri
import re
import time
import zipfile
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import xml.etree.ElementTree as ET

SECTION_COLORS = ['#800000', '#991b1b', '#660000', '#b91c1c', '#7f1d1d', '#a16207']

DEFAULT_IFRAME_PRESETS = [
    {
        "id": "preset-me377",
        "title": "ME377 Simulator",
        "url": "https://alexanderallenbrown.github.io/ME377_Simulator",
        "virtualWidth": 1280
    },
    {
        "id": "preset-planar-kinematics",
        "title": "Planar Kinematics Workbench",
        "url": "https://alexanderallenbrown.github.io/planar_kinematics_workbench",
        "virtualWidth": 1280
    }
]

PAGE_DIMS = {
    "16:9": (1280, 720),
    "a4": (794, 1123),
}


# ---------------------------------------------------------------------------
# Lightweight HTML -> Structured Blocks Parser (Zero external dependencies)
# ---------------------------------------------------------------------------
class OneNoteHtmlBlockParser(HTMLParser):
    """
    Parses OneNote exported HTML into ordered content blocks:
      - {"type": "heading", "level": 1..3, "text": "..."}
      - {"type": "text", "text": "..."}
      - {"type": "image", "src": "...", "alt": "..."}
      - {"type": "page_break"}
    """

    def __init__(self, cid_map: Dict[str, str]):
        super().__init__(convert_charrefs=True)
        self.cid_map = cid_map
        self.blocks: List[Dict[str, Any]] = []
        self._buf: List[str] = []
        self._in_style_or_script = False
        self._heading_level: Optional[int] = None
        self._in_li = False
        self._in_code = False

    def _flush_text(self) -> None:
        raw = "".join(self._buf)
        self._buf = []
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        cleaned = "\n".join(ln for ln in lines if ln)
        if not cleaned:
            return
        if self._heading_level is not None:
            self.blocks.append({
                "type": "heading",
                "level": self._heading_level,
                "text": cleaned
            })
        else:
            self.blocks.append({
                "type": "text",
                "text": cleaned
            })

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        attr_dict = {k.lower(): (v or "") for k, v in attrs}

        if t in ("style", "script", "head", "title"):
            self._in_style_or_script = True
            return

        if self._in_style_or_script:
            return

        # OneNote inserts explicit page-break styles between pages in .mht exports
        style_val = attr_dict.get("style", "").lower()
        if "page-break-before" in style_val or "break-before:page" in style_val:
            self._flush_text()
            self.blocks.append({"type": "page_break"})

        if t in ("h1", "h2", "h3", "h4"):
            self._flush_text()
            self._heading_level = min(3, int(t[1]))
        elif t in ("p", "div", "tr"):
            self._flush_text()
        elif t == "br":
            self._buf.append("\n")
        elif t == "li":
            self._flush_text()
            self._in_li = True
            self._buf.append("- ")
        elif t in ("pre", "code"):
            self._in_code = True
        elif t == "img":
            self._flush_text()
            raw_src = attr_dict.get("src", "").strip()
            alt = attr_dict.get("alt", "").strip() or "OneNote Figure"
            resolved = self._resolve_cid(raw_src)
            if resolved:
                self.blocks.append({"type": "image", "src": resolved, "alt": alt})

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("style", "script", "head", "title"):
            self._in_style_or_script = False
            return
        if self._in_style_or_script:
            return

        if t in ("h1", "h2", "h3", "h4"):
            self._flush_text()
            self._heading_level = None
        elif t in ("p", "div", "li", "tr", "pre"):
            self._flush_text()
            if t == "li":
                self._in_li = False
            if t == "pre":
                self._in_code = False
        elif t in ("td", "th"):
            self._buf.append(" | ")

    def handle_data(self, data: str) -> None:
        if self._in_style_or_script:
            return
        self._buf.append(data)

    def _resolve_cid(self, raw_src: str) -> Optional[str]:
        if not raw_src:
            return None
        if raw_src.startswith(("data:", "http://", "https://")):
            return raw_src
        key = raw_src
        if key.lower().startswith("cid:"):
            key = key[4:]
        key_clean = key.strip("<>").replace("\\", "/")
        base_name = Path(key_clean).name
        return (
            self.cid_map.get(key_clean)
            or self.cid_map.get(key_clean.lower())
            or self.cid_map.get(base_name)
            or self.cid_map.get(base_name.lower())
        )

    def close(self) -> None:
        super().close()
        self._flush_text()


# ---------------------------------------------------------------------------
# .MHT (Single File Web Page) Extractor
# ---------------------------------------------------------------------------
def parse_mht_notebook(mht_path: Path) -> List[Dict[str, Any]]:
    """
    Parses a OneNote .mht archive into a list of sections:
      [{"title": "Section Name", "pages": [{"title": "Page Title", "blocks": [...]}]}]
    """
    raw_bytes = mht_path.read_bytes()
    msg = email.message_from_bytes(raw_bytes)

    cid_map: Dict[str, str] = {}
    html_parts: List[Tuple[str, str]] = []

    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        ctype = (part.get_content_type() or "").lower()
        payload = part.get_payload(decode=True)
        if not payload:
            continue

        content_id = (part.get("Content-ID") or "").strip("<>")
        content_loc = (part.get("Content-Location") or "").strip()

        if ctype.startswith("image/"):
            b64 = base64.b64encode(payload).decode("ascii")
            data_url = f"data:{ctype};base64,{b64}"
            for ident in (content_id, content_loc):
                if ident:
                    norm = ident.replace("\\", "/")
                    cid_map[norm] = data_url
                    cid_map[norm.lower()] = data_url
                    bname = Path(norm).name
                    cid_map[bname] = data_url
                    cid_map[bname.lower()] = data_url

        elif ctype in ("text/html", "application/xhtml+xml"):
            charset = part.get_content_charset() or "utf-8"
            try:
                html_str = payload.decode(charset, errors="replace")
            except LookupError:
                html_str = payload.decode("utf-8", errors="replace")
            part_name = Path(content_loc).stem if content_loc else f"Section {len(html_parts) + 1}"
            html_parts.append((part_name, html_str))

    if not html_parts:
        # Fallback if MHT was saved with quoted-printable text without multipart headers
        decoded_text = quopri.decodestring(raw_bytes).decode("utf-8", errors="replace")
        html_parts.append((mht_path.stem, decoded_text))

    sections: List[Dict[str, Any]] = []

    for idx, (part_title, html_str) in enumerate(html_parts, start=1):
        parser = OneNoteHtmlBlockParser(cid_map)
        parser.feed(html_str)
        parser.close()

        pages = split_blocks_into_onenote_pages(parser.blocks, default_title=f"Page {idx}")
        if pages:
            sec_title = clean_onenote_title(part_title) or f"Section {idx}"
            sections.append({"title": sec_title, "pages": pages})

    return sections


# ---------------------------------------------------------------------------
# .DOCX (Word Document Export) Extractor
# ---------------------------------------------------------------------------
def parse_docx_notebook(docx_path: Path) -> List[Dict[str, Any]]:
    """
    Parses a OneNote .docx export (XML + word/media/*) into EngNotes sections/pages.
    """
    with zipfile.ZipFile(docx_path, "r") as zf:
        rels_map: Dict[str, str] = {}
        if "word/_rels/document.xml.rels" in zf.namelist():
            rels_xml = ET.fromstring(zf.read("word/_rels/document.xml.rels"))
            for rel in rels_xml:
                rid = rel.attrib.get("Id", "")
                target = rel.attrib.get("Target", "")
                if rid and target:
                    rels_map[rid] = f"word/{target.lstrip('/')}"

        media_data_urls: Dict[str, str] = {}
        for name in zf.namelist():
            if name.startswith("word/media/"):
                mime, _ = mimetypes.guess_type(name)
                mime = mime or "image/png"
                b64 = base64.b64encode(zf.read(name)).decode("ascii")
                media_data_urls[name] = f"data:{mime};base64,{b64}"

        doc_xml = ET.fromstring(zf.read("word/document.xml"))

    ns = {
        "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
        "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
        "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    }

    blocks: List[Dict[str, Any]] = []
    body = doc_xml.find("w:body", ns)
    if body is None:
        return []

    for elem in body:
        tag = elem.tag.split("}")[-1]
        if tag == "p":
            # Check for explicit page break inside paragraph
            if elem.findall(".//w:br[@w:type='page']", ns):
                blocks.append({"type": "page_break"})

            # Check for embedded images
            for blip in elem.findall(".//a:blip", ns):
                embed_rid = blip.attrib.get(f"{{{ns['r']}}}embed", "")
                media_path = rels_map.get(embed_rid, "")
                if media_path in media_data_urls:
                    blocks.append({
                        "type": "image",
                        "src": media_data_urls[media_path],
                        "alt": Path(media_path).name
                    })

            # Extract text and heading style
            style_el = elem.find("./w:pPr/w:pStyle", ns)
            style_val = (style_el.attrib.get(f"{{{ns['w']}}}val", "") if style_el is not None else "").lower()
            texts = [t.text for t in elem.findall(".//w:t", ns) if t.text]
            line_text = "".join(texts).strip()
            if line_text:
                if "heading1" in style_val or "title" in style_val:
                    blocks.append({"type": "heading", "level": 1, "text": line_text})
                elif "heading2" in style_val:
                    blocks.append({"type": "heading", "level": 2, "text": line_text})
                elif "heading3" in style_val:
                    blocks.append({"type": "heading", "level": 3, "text": line_text})
                else:
                    blocks.append({"type": "text", "text": line_text})

    pages = split_blocks_into_onenote_pages(blocks, default_title=docx_path.stem)
    return [{"title": clean_onenote_title(docx_path.stem) or "Imported OneNote", "pages": pages}]


# ---------------------------------------------------------------------------
# Block -> EngNotes Pages & Paginated Slides Layout Engine
# ---------------------------------------------------------------------------
def clean_onenote_title(raw: str) -> str:
    s = unescape(raw or "").strip()
    s = re.sub(r"\.(mht|mhtml|docx|htm|html)$", "", s, flags=re.IGNORECASE)
    s = s.replace("_", " ").strip()
    return s


def split_blocks_into_onenote_pages(blocks: List[Dict[str, Any]], default_title: str) -> List[Dict[str, Any]]:
    """
    Splits a stream of blocks into OneNote Pages whenever a page_break or top-level
    H1 page header occurs.
    """
    pages: List[Dict[str, Any]] = []
    curr_title: Optional[str] = None
    curr_blocks: List[Dict[str, Any]] = []

    for blk in blocks:
        btype = blk.get("type")
        if btype == "page_break":
            if curr_blocks:
                pages.append({
                    "title": curr_title or f"{default_title} ({len(pages) + 1})",
                    "blocks": curr_blocks
                })
                curr_title = None
                curr_blocks = []
            continue

        if btype == "heading" and blk.get("level") == 1:
            if curr_blocks:
                pages.append({
                    "title": curr_title or f"{default_title} ({len(pages) + 1})",
                    "blocks": curr_blocks
                })
                curr_blocks = []
            curr_title = blk.get("text", "").strip()
            curr_blocks.append(blk)
        else:
            if curr_title is None and btype in ("heading", "text"):
                first_line = blk.get("text", "").splitlines()[0].strip()
                if 2 <= len(first_line) <= 72:
                    curr_title = first_line
            curr_blocks.append(blk)

    if curr_blocks:
        pages.append({
            "title": curr_title or default_title,
            "blocks": curr_blocks
        })

    return pages


def paginate_blocks_to_engnotes_slides(
    blocks: List[Dict[str, Any]],
    page_id: str,
    fmt: str = "16:9"
) -> List[Dict[str, Any]]:
    """
    Converts a OneNote page's blocks into one or more clean EngNotes slides
    (auto-paginating vertically whenever content exceeds slide height).
    """
    slide_w, slide_h = PAGE_DIMS["a4" if fmt == "a4" else "16:9"]
    margin_x = 56
    usable_w = slide_w - margin_x * 2
    max_y = slide_h - 48

    slides: List[Dict[str, Any]] = []
    curr_cards: List[Dict[str, Any]] = []
    curr_y = 52
    slide_num = 1

    def flush_slide() -> None:
        nonlocal curr_cards, curr_y, slide_num
        s_id = f"{page_id}-s{slide_num}"
        slides.append({
            "id": s_id,
            "format": fmt,
            "grid": "dots",
            "cards": curr_cards,
            "strokes": []
        })
        slide_num += 1
        curr_cards = []
        curr_y = 52

    # Coalesce adjacent text/heading blocks into clean Markdown cards
    coalesced: List[Dict[str, Any]] = []
    md_acc: List[str] = []

    def flush_md() -> None:
        nonlocal md_acc
        if md_acc:
            coalesced.append({"type": "markdown", "content": "\n\n".join(md_acc)})
            md_acc = []

    for blk in blocks:
        btype = blk.get("type")
        if btype == "heading":
            lvl = blk.get("level", 2)
            prefix = "#" * min(3, max(1, lvl))
            md_acc.append(f"{prefix} {blk.get('text', '')}")
        elif btype == "text":
            md_acc.append(blk.get("text", ""))
        elif btype == "image":
            flush_md()
            coalesced.append(blk)

    flush_md()

    for idx, item in enumerate(coalesced, start=1):
        if item["type"] == "markdown":
            content = item["content"].strip()
            if not content:
                continue
            lines = content.splitlines()
            est_lines = sum(max(1, len(ln) // 78 + 1) for ln in lines)
            est_h = min(max_y - 52, max(110, 44 + est_lines * 24))

            if curr_y + est_h > max_y and curr_cards:
                flush_slide()

            curr_cards.append({
                "id": f"{page_id}-s{slide_num}-md-{idx}",
                "type": "markdown",
                "title": "Notes",
                "content": content,
                "x": margin_x,
                "y": curr_y,
                "w": usable_w,
                "h": est_h
            })
            curr_y += est_h + 18

        elif item["type"] == "image":
            img_w = min(usable_w, int(usable_w * 0.72))
            img_h = min(max_y - 52, 340 if fmt == "16:9" else 420)

            if curr_y + img_h > max_y and curr_cards:
                flush_slide()

            curr_cards.append({
                "id": f"{page_id}-s{slide_num}-img-{idx}",
                "type": "image",
                "title": item.get("alt") or f"Figure {idx}",
                "src": item["src"],
                "x": margin_x + (usable_w - img_w) // 2,
                "y": curr_y,
                "w": img_w,
                "h": img_h
            })
            curr_y += img_h + 18

    if curr_cards or not slides:
        flush_slide()

    return slides


def build_manifest_from_onenote(
    input_path: Path,
    course_id: str,
    course_title: str,
    fmt: str = "16:9"
) -> Dict[str, Any]:
    ext = input_path.suffix.lower()
    if ext in (".mht", ".mhtml"):
        raw_sections = parse_mht_notebook(input_path)
    elif ext == ".docx":
        raw_sections = parse_docx_notebook(input_path)
    else:
        raise ValueError(f"Unsupported file type '{ext}'. Export from OneNote as .mht or .docx.")

    now_ms = int(time.time() * 1000)
    engnotes_sections: List[Dict[str, Any]] = []
    total_pages = 0
    total_slides = 0

    for s_idx, raw_sec in enumerate(raw_sections, start=1):
        sec_id = f"sec-onenote-{s_idx}"
        eng_pages: List[Dict[str, Any]] = []

        for p_idx, raw_pg in enumerate(raw_sec.get("pages", []), start=1):
            pg_id = f"pg-on-{s_idx}-{p_idx}"
            slides = paginate_blocks_to_engnotes_slides(raw_pg["blocks"], page_id=pg_id, fmt=fmt)
            total_pages += 1
            total_slides += len(slides)
            eng_pages.append({
                "id": pg_id,
                "title": raw_pg["title"] or f"Page {p_idx}",
                "published": True,
                "format": fmt,
                "updatedAt": now_ms,
                "slides": slides
            })
            print(f"  [OK] {raw_sec['title']} / {raw_pg['title']} -> {len(slides)} slides")

        if not eng_pages:
            eng_pages.append({
                "id": f"pg-on-{s_idx}-1",
                "title": "Notes",
                "published": True,
                "format": fmt,
                "updatedAt": now_ms,
                "slides": [{
                    "id": f"pg-on-{s_idx}-1-s1",
                    "format": fmt,
                    "grid": "dots",
                    "cards": [],
                    "strokes": []
                }]
            })

        engnotes_sections.append({
            "id": sec_id,
            "title": raw_sec["title"],
            "color": SECTION_COLORS[(s_idx - 1) % len(SECTION_COLORS)],
            "expanded": (s_idx == 1),
            "subsections": [
                {
                    "id": f"{sec_id}-sub-notes",
                    "title": "OneNote Pages",
                    "expanded": True,
                    "pages": eng_pages
                }
            ]
        })

    print(f"\nMigrated {len(engnotes_sections)} sections, {total_pages} pages, and {total_slides} slides.")

    return {
        "courseId": course_id,
        "courseTitle": course_title,
        "exportedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "iframePresets": DEFAULT_IFRAME_PRESETS,
        "sections": engnotes_sections
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate OneNote (.mht or .docx) export to EngNotes course-manifest.json")
    parser.add_argument("--input", required=True, help="Path to exported OneNote .mht or .docx file")
    parser.add_argument("--out", default="course-manifest.json", help="Output manifest JSON file")
    parser.add_argument("--course-id", default="ENGR-onenote-import", help="EngNotes courseId")
    parser.add_argument("--course-title", default="Imported OneNote Course", help="EngNotes courseTitle")
    parser.add_argument("--format", choices=["16:9", "a4"], default="16:9", help="Target slide format (16:9 or a4)")
    args = parser.parse_args()

    in_path = Path(args.input).resolve()
    if not in_path.exists():
        raise FileNotFoundError(f"Input file not found: {in_path}")

    manifest = build_manifest_from_onenote(
        input_path=in_path,
        course_id=args.course_id,
        course_title=args.course_title,
        fmt=args.format
    )

    out_path = Path(args.out).resolve()
    out_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    size_mb = out_path.stat().st_size / (1024 * 1024)
    print(f"Wrote {out_path} ({size_mb:.2f} MB)")


if __name__ == "__main__":
    main()