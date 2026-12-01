#!/usr/bin/env python3
"""
onenote_export_mht_docx_to_engnotes_course_manifest_migrator.py
Offline migrator that converts a OneNote Desktop export (.mht Single File Web Page
or .docx Word Document) into an EngNotes `course-manifest.json` bundle, with
support for inspecting and exporting a single OneNote Section Group.

How to export from OneNote Desktop (Windows):
  File -> Export -> Notebook (or Section Group / Section) -> Single File Web Page (*.mht) [recommended]
  or Word Document (*.docx)

Usage:
  # 1. List all Section Groups found inside a OneNote .mht export:
  python3 onenote_export_mht_docx_to_engnotes_course_manifest_migrator.py \
    --input "./Full_Notebook.mht" \
    --list-groups

  # 2. Export only a single Section Group as a course-manifest.json:
  python3 onenote_export_mht_docx_to_engnotes_course_manifest_migrator.py \
    --input "./Full_Notebook.mht" \
    --section-group "ME 377 Fall 2026" \
    --out "./course-manifest.json" \
    --course-title "ME 377 — Course Notes" \
    --format "16:9"
"""

import argparse
import base64
import email
import io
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

try:
    from PIL import Image  # Optional: enables automatic slicing of tall OneNote ink/page images
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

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
# Vector Ink (VML / SVG) Coordinate & Style Parsers
# ---------------------------------------------------------------------------
def _parse_css_dimension_px(val: str) -> Optional[float]:
    if not val:
        return None
    m = re.search(r"(-?\d+(?:\.\d+)?)\s*(pt|px|in|cm|mm)?", val.strip(), re.IGNORECASE)
    if not m:
        return None
    num = float(m.group(1))
    unit = (m.group(2) or "px").lower()
    if unit == "pt":
        return num * (96.0 / 72.0)
    if unit == "in":
        return num * 96.0
    if unit == "cm":
        return num * (96.0 / 2.54)
    if unit == "mm":
        return num * (96.0 / 25.4)
    return num


def _parse_style_map(style_str: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for part in (style_str or "").split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            out[k.strip().lower()] = v.strip()
    return out


def _parse_vml_path_points(
    path_str: str,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    scale_x: float = 1.0,
    scale_y: float = 1.0
) -> List[List[Dict[str, float]]]:
    """
    Parses VML path commands (m, l, c, v, x, e) into polylines of {"x", "y"} points.
    """
    if not path_str:
        return []

    tokens = re.findall(r"[a-zA-Z]+|-?\d+(?:\.\d+)?", path_str)
    polylines: List[List[Dict[str, float]]] = []
    curr_line: List[Dict[str, float]] = []
    cmd = "m"
    i = 0
    curr_x, curr_y = 0.0, 0.0

    def add_pt(vx: float, vy: float) -> None:
        curr_line.append({
            "x": round(offset_x + vx * scale_x, 2),
            "y": round(offset_y + vy * scale_y, 2)
        })

    while i < len(tokens):
        tok = tokens[i]
        if tok.isalpha():
            cmd = tok.lower()
            i += 1
            if cmd in ("e", "x"):
                if len(curr_line) >= 2:
                    polylines.append(curr_line)
                curr_line = []
            continue

        try:
            if cmd in ("m", "t"):
                if len(curr_line) >= 2:
                    polylines.append(curr_line)
                curr_line = []
                vx, vy = float(tokens[i]), float(tokens[i + 1])
                if cmd == "t":
                    curr_x += vx
                    curr_y += vy
                else:
                    curr_x, curr_y = vx, vy
                add_pt(curr_x, curr_y)
                i += 2
                cmd = "l" if cmd == "m" else "r"
            elif cmd in ("l", "r"):
                vx, vy = float(tokens[i]), float(tokens[i + 1])
                if cmd == "r":
                    curr_x += vx
                    curr_y += vy
                else:
                    curr_x, curr_y = vx, vy
                add_pt(curr_x, curr_y)
                i += 2
            elif cmd in ("c", "v"):
                # Cubic bezier: 3 coordinate pairs (6 numbers); sample endpoint + midpoint
                x1, y1 = float(tokens[i]), float(tokens[i + 1])
                x2, y2 = float(tokens[i + 2]), float(tokens[i + 3])
                x3, y3 = float(tokens[i + 4]), float(tokens[i + 5])
                if cmd == "v":
                    x1, y1 = curr_x + x1, curr_y + y1
                    x2, y2 = curr_x + x2, curr_y + y2
                    x3, y3 = curr_x + x3, curr_y + y3
                # Midpoint approximation at t=0.5 for smooth handwriting curves
                mx = 0.125 * curr_x + 0.375 * x1 + 0.375 * x2 + 0.125 * x3
                my = 0.125 * curr_y + 0.375 * y1 + 0.375 * y2 + 0.125 * y3
                add_pt(mx, my)
                curr_x, curr_y = x3, y3
                add_pt(curr_x, curr_y)
                i += 6
            else:
                i += 1
        except (IndexError, ValueError):
            break

    if len(curr_line) >= 2:
        polylines.append(curr_line)

    return polylines


def _parse_svg_path_points(d_str: str, offset_x: float = 0.0, offset_y: float = 0.0) -> List[List[Dict[str, float]]]:
    """
    Parses standard SVG <path d="M ... L ... C ..."> commands into point lists.
    """
    if not d_str:
        return []
    tokens = re.findall(r"[MmLlHhVvCcQqTtSsAaZz]|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", d_str)
    polylines: List[List[Dict[str, float]]] = []
    curr_line: List[Dict[str, float]] = []
    cmd = "M"
    i = 0
    cx, cy = 0.0, 0.0

    def push(px: float, py: float) -> None:
        curr_line.append({"x": round(offset_x + px, 2), "y": round(offset_y + py, 2)})

    while i < len(tokens):
        tok = tokens[i]
        if tok.isalpha():
            cmd = tok
            i += 1
            if cmd in ("Z", "z"):
                if len(curr_line) >= 2:
                    polylines.append(curr_line)
                curr_line = []
            continue
        try:
            if cmd in ("M", "m"):
                if len(curr_line) >= 2:
                    polylines.append(curr_line)
                curr_line = []
                x, y = float(tokens[i]), float(tokens[i + 1])
                cx, cy = (cx + x, cy + y) if cmd == "m" else (x, y)
                push(cx, cy)
                i += 2
                cmd = "l" if cmd == "m" else "L"
            elif cmd in ("L", "l"):
                x, y = float(tokens[i]), float(tokens[i + 1])
                cx, cy = (cx + x, cy + y) if cmd == "l" else (x, y)
                push(cx, cy)
                i += 2
            elif cmd in ("H", "h"):
                x = float(tokens[i])
                cx = cx + x if cmd == "h" else x
                push(cx, cy)
                i += 1
            elif cmd in ("V", "v"):
                y = float(tokens[i])
                cy = cy + y if cmd == "v" else y
                push(cx, cy)
                i += 1
            elif cmd in ("C", "c"):
                x1, y1 = float(tokens[i]), float(tokens[i + 1])
                x2, y2 = float(tokens[i + 2]), float(tokens[i + 3])
                x3, y3 = float(tokens[i + 4]), float(tokens[i + 5])
                if cmd == "c":
                    x1, y1 = cx + x1, cy + y1
                    x2, y2 = cx + x2, cy + y2
                    x3, y3 = cx + x3, cy + y3
                mx = 0.125 * cx + 0.375 * x1 + 0.375 * x2 + 0.125 * x3
                my = 0.125 * cy + 0.375 * y1 + 0.375 * y2 + 0.125 * y3
                push(mx, my)
                cx, cy = x3, y3
                push(cx, cy)
                i += 6
            elif cmd in ("Q", "q"):
                x1, y1 = float(tokens[i]), float(tokens[i + 1])
                x2, y2 = float(tokens[i + 2]), float(tokens[i + 3])
                if cmd == "q":
                    x1, y1 = cx + x1, cy + y1
                    x2, y2 = cx + x2, cy + y2
                mx = 0.25 * cx + 0.5 * x1 + 0.25 * x2
                my = 0.25 * cy + 0.5 * y1 + 0.25 * y2
                push(mx, my)
                cx, cy = x2, y2
                push(cx, cy)
                i += 4
            else:
                i += 1
        except (IndexError, ValueError):
            break

    if len(curr_line) >= 2:
        polylines.append(curr_line)
    return polylines


# ---------------------------------------------------------------------------
# Lightweight HTML -> Structured Blocks Parser (Zero external dependencies)
# ---------------------------------------------------------------------------
class OneNoteHtmlBlockParser(HTMLParser):
    """
    Parses OneNote exported HTML into ordered content blocks:
      - {"type": "heading", "level": 1..3, "text": "..."}
      - {"type": "text", "text": "..."}
      - {"type": "image", "src": "...", "alt": "..."}
      - {"type": "stroke", "points": [...], "color": "...", "width": ...}
      - {"type": "page_break"}
    """

    def __init__(self, cid_map: Dict[str, str]):
        super().__init__(convert_charrefs=True)
        self.cid_map = cid_map
        self.blocks: List[Dict[str, Any]] = []
        self.meta_tags: Dict[str, str] = {}
        self.detected_section_group: Optional[str] = None
        self.detected_section_title: Optional[str] = None
        self._buf: List[str] = []
        self._in_style_or_script = False
        self._in_title_tag = False
        self._title_buf: List[str] = []
        self._heading_level: Optional[int] = None
        self._in_li = False
        self._in_code = False
        self._p_is_page_title = False
        self._in_vml_group = False
        self._vml_group_offset = (0.0, 0.0)
        self._vml_group_scale = (1.0, 1.0)
        self._in_svg = False
        self._svg_offset = (0.0, 0.0)

    def _flush_text(self) -> None:
        raw = "".join(self._buf)
        self._buf = []
        if not raw.strip():
            self._p_is_page_title = False
            return

        if self._in_code:
            cleaned = "\n".join(ln.rstrip() for ln in raw.splitlines() if ln.strip())
        else:
            # OneNote wraps text inside narrow positioned divs with artificial \r\n breaks.
            # Preserve intentional <br> (encoded via sentinel \x00) while collapsing soft wraps.
            parts = raw.split("\x00")
            unwrapped_lines = []
            for part in parts:
                collapsed = re.sub(r"\s+", " ", part).strip()
                if collapsed:
                    unwrapped_lines.append(collapsed)
            cleaned = "\n".join(unwrapped_lines)

        if not cleaned:
            self._p_is_page_title = False
            return

        if self._p_is_page_title:
            self.blocks.append({
                "type": "heading",
                "level": 1,
                "text": cleaned
            })
        elif self._heading_level is not None:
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
        self._p_is_page_title = False

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        attr_dict = {k.lower(): (v or "") for k, v in attrs}

        if t == "meta":
            m_name = (attr_dict.get("name") or attr_dict.get("property") or "").strip().lower()
            m_content = (attr_dict.get("content") or "").strip()
            if m_name and m_content:
                self.meta_tags[m_name] = m_content
            return

        if t == "title":
            self._in_title_tag = True
            self._title_buf = []
            return

        if t in ("style", "script", "head"):
            self._in_style_or_script = True
            return

        if self._in_style_or_script:
            return

        style_val = attr_dict.get("style", "")
        style_lower = style_val.lower()
        style_map = _parse_style_map(style_val)

        # Detect explicit OneNote page boundaries in .mht HTML
        if (
            "page-break-before" in style_lower
            or "break-before:page" in style_lower
            or t == "hr"
        ):
            self._flush_text()
            self.blocks.append({"type": "page_break"})

        # OneNote exports each page inside a top-level wrapper <div style='direction:ltr;border-width:100%'>
        if t == "div" and "border-width:100%" in style_lower.replace(" ", ""):
            self._flush_text()
            if self.blocks and self.blocks[-1].get("type") != "page_break":
                self.blocks.append({"type": "page_break"})

        # VML vector ink (<v:group>, <v:shape>, <v:polyline>)
        if t in ("v:group", "group"):
            self._in_vml_group = True
            gx = _parse_css_dimension_px(style_map.get("left", "")) or 0.0
            gy = _parse_css_dimension_px(style_map.get("top", "")) or 0.0
            gw = _parse_css_dimension_px(style_map.get("width", ""))
            gh = _parse_css_dimension_px(style_map.get("height", ""))
            coordsize = attr_dict.get("coordsize", "")
            sx, sy = 1.0, 1.0
            if gw and gh and "," in coordsize:
                try:
                    cw, ch = [float(x) for x in coordsize.split(",")[:2]]
                    if cw > 0 and ch > 0:
                        sx, sy = gw / cw, gh / ch
                except ValueError:
                    pass
            self._vml_group_offset = (gx, gy)
            self._vml_group_scale = (sx, sy)
            return

        if t in ("v:shape", "v:polyline", "shape", "polyline"):
            self._emit_vml_stroke(attr_dict, style_map)
            return

        # SVG vector ink (<svg>, <path>, <polyline>)
        if t == "svg":
            self._in_svg = True
            sx = _parse_css_dimension_px(style_map.get("left", "")) or 0.0
            sy = _parse_css_dimension_px(style_map.get("top", "")) or 0.0
            self._svg_offset = (sx, sy)
            return

        if self._in_svg and t in ("path", "polyline"):
            self._emit_svg_stroke(attr_dict, style_map, is_polyline=(t == "polyline"))
            return

        if t in ("h1", "h2", "h3", "h4"):
            self._flush_text()
            self._heading_level = min(3, int(t[1]))
        elif t == "p":
            self._flush_text()
            # OneNote Page Titles use 20pt Calibri/Segoe UI at the top of each page
            fsize = style_map.get("font-size", "").replace(" ", "").lower()
            if fsize in ("20pt", "20.0pt"):
                if self.blocks and self.blocks[-1].get("type") != "page_break":
                    self.blocks.append({"type": "page_break"})
                self._p_is_page_title = True
        elif t in ("div", "tr"):
            self._flush_text()
        elif t == "br":
            self._buf.append("\x00")
        elif t == "li":
            self._flush_text()
            self._in_li = True
            self._buf.append("- ")
        elif t in ("pre", "code"):
            self._in_code = True
        elif t == "img":
            self._flush_text()
            raw_src = attr_dict.get("src", "").strip()
            raw_alt = attr_dict.get("alt", "").strip()
            # Fix OneNote bug where alt contains "Ink Drawings\r\n" repeated hundreds of times
            clean_alt = re.sub(r"\s+", " ", raw_alt).strip()
            if clean_alt.lower().startswith("ink drawings"):
                clean_alt = "Ink Drawings"
            elif len(clean_alt) > 80:
                clean_alt = clean_alt[:77].rstrip() + "..."
            alt = clean_alt or "OneNote Figure"
            resolved = self._resolve_cid(raw_src)
            if resolved:
                self.blocks.append({"type": "image", "src": resolved, "alt": alt})

    def _emit_vml_stroke(self, attr_dict: Dict[str, str], style_map: Dict[str, str]) -> None:
        path_attr = attr_dict.get("path", "")
        points_attr = attr_dict.get("points", "")
        if not path_attr and not points_attr:
            return

        color = attr_dict.get("strokecolor") or style_map.get("stroke") or "#1e293b"
        weight_px = _parse_css_dimension_px(attr_dict.get("strokeweight", "2pt")) or 2.5

        ox, oy = self._vml_group_offset if self._in_vml_group else (0.0, 0.0)
        sx, sy = self._vml_group_scale if self._in_vml_group else (1.0, 1.0)

        left = _parse_css_dimension_px(style_map.get("left", ""))
        top = _parse_css_dimension_px(style_map.get("top", ""))
        if left is not None:
            ox += left
        if top is not None:
            oy += top

        polylines: List[List[Dict[str, float]]] = []
        if path_attr:
            polylines = _parse_vml_path_points(path_attr, ox, oy, sx, sy)
        elif points_attr:
            nums = [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", points_attr)]
            pts = [
                {"x": round(ox + nums[j] * sx, 2), "y": round(oy + nums[j + 1] * sy, 2)}
                for j in range(0, len(nums) - 1, 2)
            ]
            if len(pts) >= 2:
                polylines = [pts]

        for pts in polylines:
            self.blocks.append({
                "type": "stroke",
                "color": color,
                "width": round(max(1.0, weight_px), 2),
                "points": pts
            })

    def _emit_svg_stroke(
        self,
        attr_dict: Dict[str, str],
        style_map: Dict[str, str],
        is_polyline: bool = False
    ) -> None:
        color = attr_dict.get("stroke") or style_map.get("stroke") or "#1e293b"
        if color.lower() == "none":
            return
        weight_px = _parse_css_dimension_px(
            attr_dict.get("stroke-width") or style_map.get("stroke-width") or "2"
        ) or 2.5
        ox, oy = self._svg_offset

        polylines: List[List[Dict[str, float]]] = []
        if is_polyline:
            nums = [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", attr_dict.get("points", ""))]
            pts = [
                {"x": round(ox + nums[j], 2), "y": round(oy + nums[j + 1], 2)}
                for j in range(0, len(nums) - 1, 2)
            ]
            if len(pts) >= 2:
                polylines = [pts]
        else:
            polylines = _parse_svg_path_points(attr_dict.get("d", ""), ox, oy)

        for pts in polylines:
            self.blocks.append({
                "type": "stroke",
                "color": color,
                "width": round(max(1.0, weight_px), 2),
                "points": pts
            })

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title_tag = False
            raw_title = "".join(self._title_buf).strip()
            if raw_title:
                self.meta_tags["html_title"] = raw_title
            return

        if t in ("style", "script", "head"):
            self._in_style_or_script = False
            return
        if self._in_style_or_script:
            return

        if t in ("v:group", "group"):
            self._in_vml_group = False
            return
        if t == "svg":
            self._in_svg = False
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
        if self._in_title_tag:
            self._title_buf.append(data)
            return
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
        self._extract_section_group_metadata()

    def _extract_section_group_metadata(self) -> None:
        for k, v in self.meta_tags.items():
            if "sectiongroup" in k or "section-group" in k:
                cleaned = clean_onenote_title(v)
                if cleaned:
                    self.detected_section_group = cleaned
            elif k in ("section", "onenote.section"):
                cleaned = clean_onenote_title(v)
                if cleaned:
                    self.detected_section_title = cleaned

        html_title = self.meta_tags.get("html_title", "")
        if not self.detected_section_group and html_title:
            for sep in ("»", "›", ">", "/"):
                if sep in html_title:
                    parts = [clean_onenote_title(p) for p in html_title.split(sep) if clean_onenote_title(p)]
                    if len(parts) >= 3:
                        self.detected_section_group = parts[-2]
                        if not self.detected_section_title:
                            self.detected_section_title = parts[-1]
                        break
                    elif len(parts) == 2:
                        self.detected_section_group = parts[0]
                        if not self.detected_section_title:
                            self.detected_section_title = parts[1]
                        break


def extract_group_and_section_from_content_location(
    content_loc: str,
    fallback_idx: int
) -> Tuple[str, str]:
    if not content_loc:
        return ("Ungrouped Sections", f"Section {fallback_idx}")

    norm = content_loc.strip().replace("\\", "/")
    norm = re.sub(r"^[a-zA-Z]+://+", "", norm)
    norm = re.sub(r"^[a-zA-Z]:/", "", norm)

    path_obj = Path(norm)
    sec_title = clean_onenote_title(path_obj.stem) or f"Section {fallback_idx}"

    ignored_dirs = {
        "", ".", "..", "tmp", "temp", "appdata", "local", "microsoft",
        "onenote", "16.0", "15.0", "content", "files", "media"
    }
    parent_parts = [
        clean_onenote_title(p)
        for p in path_obj.parent.parts
        if p.lower() not in ignored_dirs and not p.endswith("_files")
    ]

    if parent_parts:
        group_name = parent_parts[-1]
    else:
        group_name = "Ungrouped Sections"

    return (group_name, sec_title)


# ---------------------------------------------------------------------------
# .MHT (Single File Web Page) Extractor
# ---------------------------------------------------------------------------
def parse_mht_notebook(
    mht_path: Path,
    target_section_group: Optional[str] = None
) -> Tuple[List[Dict[str, Any]], Dict[str, List[str]]]:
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
            html_parts.append((content_loc, html_str))

    if not html_parts:
        decoded_text = quopri.decodestring(raw_bytes).decode("utf-8", errors="replace")
        html_parts.append((mht_path.name, decoded_text))

    all_sections: List[Dict[str, Any]] = []
    groups_catalog: Dict[str, List[str]] = {}

    for idx, (content_loc, html_str) in enumerate(html_parts, start=1):
        parser = OneNoteHtmlBlockParser(cid_map)
        parser.feed(html_str)
        parser.close()

        loc_group, loc_sec_title = extract_group_and_section_from_content_location(content_loc, idx)
        sec_group = parser.detected_section_group or loc_group
        sec_title = parser.detected_section_title or loc_sec_title

        if sec_group == "Ungrouped Sections" and parser.blocks:
            first_blk = parser.blocks[0]
            if first_blk.get("type") == "heading" and first_blk.get("level") == 1:
                h1_txt = first_blk.get("text", "")
                bracket_m = re.match(r"^\[([^\]]+)\]\s*(.+)$", h1_txt)
                if bracket_m:
                    sec_group = clean_onenote_title(bracket_m.group(1))
                    sec_title = clean_onenote_title(bracket_m.group(2)) or sec_title

        groups_catalog.setdefault(sec_group, [])
        if sec_title not in groups_catalog[sec_group]:
            groups_catalog[sec_group].append(sec_title)

        pages = split_blocks_into_onenote_pages(parser.blocks, default_title=f"Page {idx}")
        if pages:
            all_sections.append({
                "section_group": sec_group,
                "title": sec_title,
                "pages": pages
            })

    if target_section_group:
        needle = target_section_group.strip().lower()
        exact = [s for s in all_sections if s["section_group"].lower() == needle]
        if exact:
            filtered_sections = exact
        else:
            filtered_sections = [s for s in all_sections if needle in s["section_group"].lower()]

        if not filtered_sections:
            available = ", ".join(f'"{g}"' for g in groups_catalog.keys()) or "(none)"
            raise ValueError(
                f'No sections matched --section-group "{target_section_group}".\n'
                f"Available Section Groups in {mht_path.name}: {available}"
            )
        return filtered_sections, groups_catalog

    return all_sections, groups_catalog


# ---------------------------------------------------------------------------
# .DOCX (Word Document Export) Extractor
# ---------------------------------------------------------------------------
def parse_docx_notebook(docx_path: Path) -> List[Dict[str, Any]]:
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
            if elem.findall(".//w:br[@w:type='page']", ns):
                blocks.append({"type": "page_break"})

            for blip in elem.findall(".//a:blip", ns):
                embed_rid = blip.attrib.get(f"{{{ns['r']}}}embed", "")
                media_path = rels_map.get(embed_rid, "")
                if media_path in media_data_urls:
                    blocks.append({
                        "type": "image",
                        "src": media_data_urls[media_path],
                        "alt": Path(media_path).name
                    })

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
    return [{
        "section_group": "DOCX Import",
        "title": clean_onenote_title(docx_path.stem) or "Imported OneNote",
        "pages": pages
    }]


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
    H1 (20pt OneNote page title) occurs.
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


def _slice_tall_data_url_image(data_url: str, max_aspect_ratio: float = 1.65) -> List[Tuple[str, int, int]]:
    """
    If Pillow is installed and an image is much taller than a slide (e.g., 2724 x 6833),
    slices it into readable horizontal strips so each slice fills a slide cleanly.
    Returns a list of (data_url, width_px, height_px).
    """
    if not HAS_PIL or not data_url.startswith("data:image/"):
        return [(data_url, 0, 0)]

    try:
        header, b64_data = data_url.split(",", 1)
        raw = base64.b64decode(b64_data)
        with Image.open(io.BytesIO(raw)) as im:
            w, h = im.size
            if w <= 0 or h <= 0 or (h / w) <= max_aspect_ratio:
                return [(data_url, w, h)]

            slice_h = int(w * max_aspect_ratio)
            slices: List[Tuple[str, int, int]] = []
            top = 0
            while top < h:
                bottom = min(h, top + slice_h)
                # Avoid tiny slivers at the bottom
                if h - bottom < slice_h * 0.25:
                    bottom = h
                crop = im.crop((0, top, w, bottom))
                buf = io.BytesIO()
                crop.save(buf, format="PNG")
                crop_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
                slices.append((f"data:image/png;base64,{crop_b64}", w, bottom - top))
                top = bottom
            return slices
    except Exception:
        return [(data_url, 0, 0)]


def _normalize_strokes_to_slides(
    stroke_blocks: List[Dict[str, Any]],
    slide_w: int,
    slide_h: int,
    start_y: float = 56.0
) -> List[List[Dict[str, Any]]]:
    """
    Scales extracted VML/SVG vector strokes to fit the slide width and splits them
    vertically across multiple slides if the handwritten page is taller than slide_h.
    """
    if not stroke_blocks:
        return []

    all_xs = [pt["x"] for s in stroke_blocks for pt in s["points"]]
    all_ys = [pt["y"] for s in stroke_blocks for pt in s["points"]]
    if not all_xs or not all_ys:
        return []

    min_x, max_x = min(all_xs), max(all_xs)
    min_y, max_y = min(all_ys), max(all_ys)

    margin_x = 56.0
    margin_bottom = 48.0
    usable_w = slide_w - margin_x * 2
    span_x = max(1.0, max_x - min_x)

    # Scale uniformly to fit usable slide width (never upscale tiny scribbles excessively)
    scale = min(1.25, usable_w / span_x)
    usable_h_first = max(120.0, slide_h - start_y - margin_bottom)
    usable_h_next = max(120.0, slide_h - 52.0 - margin_bottom)

    paginated_strokes: List[List[Dict[str, Any]]] = [[]]

    for idx, sb in enumerate(stroke_blocks, start=1):
        norm_pts = []
        for pt in sb["points"]:
            nx = margin_x + (pt["x"] - min_x) * scale
            ny_rel = (pt["y"] - min_y) * scale
            norm_pts.append((nx, ny_rel))

        avg_y = sum(p[1] for p in norm_pts) / len(norm_pts)
        if avg_y <= usable_h_first:
            target_page = 0
            page_y_offset = start_y
        else:
            rem_y = avg_y - usable_h_first
            target_page = 1 + int(rem_y // usable_h_next)
            page_y_offset = 52.0 - (usable_h_first + (target_page - 1) * usable_h_next)

        while len(paginated_strokes) <= target_page:
            paginated_strokes.append([])

        paginated_strokes[target_page].append({
            "id": f"stroke-{idx}",
            "tool": "pen",
            "color": sb.get("color", "#1e293b"),
            "width": round(max(1.2, sb.get("width", 2.0) * min(1.0, scale)), 2),
            "points": [
                {"x": round(px, 2), "y": round(py + page_y_offset, 2)}
                for px, py in norm_pts
            ]
        })

    return paginated_strokes


def paginate_blocks_to_engnotes_slides(
    blocks: List[Dict[str, Any]],
    page_id: str,
    fmt: str = "16:9"
) -> List[Dict[str, Any]]:
    """
    Converts a OneNote page's blocks into one or more clean EngNotes slides:
      - Coalesces text/headings into well-wrapped Markdown cards
      - Converts VML/SVG vector ink into editable slide `strokes` (skipping redundant
        fallback "Ink Drawings" raster screenshots when vector strokes exist)
      - Slices tall raster images proportionally when vector ink is unavailable
    """
    slide_w, slide_h = PAGE_DIMS["a4" if fmt == "a4" else "16:9"]
    margin_x = 56
    usable_w = slide_w - margin_x * 2
    max_y = slide_h - 48

    vector_strokes = [b for b in blocks if b.get("type") == "stroke"]
    has_vector_ink = len(vector_strokes) > 0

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
            # If we extracted editable vector ink, drop OneNote's rasterized fallback PNG
            if has_vector_ink and blk.get("alt", "").lower() == "ink drawings":
                continue
            flush_md()
            for slice_src, sw, sh in _slice_tall_data_url_image(blk["src"]):
                coalesced.append({
                    "type": "image",
                    "src": slice_src,
                    "alt": blk.get("alt") or "OneNote Figure",
                    "orig_w": sw,
                    "orig_h": sh
                })

    flush_md()

    for idx, item in enumerate(coalesced, start=1):
        if item["type"] == "markdown":
            content = item["content"].strip()
            if not content:
                continue
            lines = content.splitlines()
            est_lines = sum(max(1, len(ln) // 85 + 1) for ln in lines)
            est_h = min(max_y - 52, max(96, 40 + est_lines * 22))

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
            orig_w = item.get("orig_w", 0)
            orig_h = item.get("orig_h", 0)
            avail_h = max_y - 52
            if orig_w > 0 and orig_h > 0:
                scale = min(usable_w / orig_w, avail_h / orig_h, 1.0)
                img_w = max(240, int(orig_w * scale))
                img_h = max(180, int(orig_h * scale))
            else:
                img_w = min(usable_w, int(usable_w * 0.85))
                img_h = min(avail_h, 460 if fmt == "16:9" else 560)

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

    # Attach editable vector ink strokes across slides starting below the last card
    if has_vector_ink:
        ink_start_y = curr_y if curr_y < max_y - 120 else 52.0
        if ink_start_y == 52.0 and slides[-1]["cards"]:
            flush_slide()
        stroke_pages = _normalize_strokes_to_slides(
            vector_strokes, slide_w=slide_w, slide_h=slide_h, start_y=ink_start_y
        )
        for sp_idx, sp_strokes in enumerate(stroke_pages):
            if sp_idx == 0:
                slides[-1]["strokes"] = sp_strokes
            else:
                slides.append({
                    "id": f"{page_id}-s{slide_num}",
                    "format": fmt,
                    "grid": "dots",
                    "cards": [],
                    "strokes": sp_strokes
                })
                slide_num += 1

    return slides


def build_manifest_from_onenote(
    input_path: Path,
    course_id: str,
    course_title: str,
    fmt: str = "16:9",
    section_group: Optional[str] = None
) -> Dict[str, Any]:
    ext = input_path.suffix.lower()
    if ext in (".mht", ".mhtml"):
        raw_sections, _ = parse_mht_notebook(input_path, target_section_group=section_group)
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
            print(f"  [OK] [{raw_sec.get('section_group', 'Section')}] {raw_sec['title']} / {raw_pg['title']} -> {len(slides)} slides")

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

    group_note = f' (Section Group: "{section_group}")' if section_group else ""
    print(f"\nMigrated {len(engnotes_sections)} sections, {total_pages} pages, and {total_slides} slides{group_note}.")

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
    parser.add_argument(
        "--section-group",
        default=None,
        help="Optional OneNote Section Group name to filter & export from an .mht notebook export"
    )
    parser.add_argument(
        "--list-groups",
        action="store_true",
        help="List all detected Section Groups and their sections in an .mht file without exporting"
    )
    args = parser.parse_args()

    in_path = Path(args.input).resolve()
    if not in_path.exists():
        raise FileNotFoundError(f"Input file not found: {in_path}")

    if args.list_groups:
        if in_path.suffix.lower() not in (".mht", ".mhtml"):
            raise ValueError("--list-groups is only supported for .mht / .mhtml OneNote exports.")
        _, groups_catalog = parse_mht_notebook(in_path)
        print(f"Detected Section Groups in {in_path.name}:")
        for grp, sec_list in groups_catalog.items():
            print(f"\n  [{grp}] ({len(sec_list)} section{'s' if len(sec_list) != 1 else ''})")
            for s in sec_list:
                print(f"    - {s}")
        return

    effective_course_title = args.course_title
    if args.section_group and args.course_title == "Imported OneNote Course":
        effective_course_title = args.section_group

    manifest = build_manifest_from_onenote(
        input_path=in_path,
        course_id=args.course_id,
        course_title=effective_course_title,
        fmt=args.format,
        section_group=args.section_group
    )

    out_path = Path(args.out).resolve()
    out_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    size_mb = out_path.stat().st_size / (1024 * 1024)
    print(f"Wrote {out_path} ({size_mb:.2f} MB)")


if __name__ == "__main__":
    main()
