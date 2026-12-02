#!/usr/bin/env python3
"""
pdf_weeks_to_engnotes_course_manifest_migrator_2.py

Crawls a directory for PDF files named like "Week01_Monday.pdf" (or "Week 1 - Lecture.pdf", etc.)
and builds an EngNotes sharded `course-manifest.json` + `sections/<id>.json` bundle — OR appends
a single PDF file into an existing `course-manifest.json` file.

Features:
  - Directory mode (`--input-dir`):
      * One Section per Week (sorted chronologically: Week 01, Week 02, ...)
      * One Page ("notebook") per PDF inside that Week's subsection
      * Incremental atomic sharded JSON saves after EVERY PDF (safe to Ctrl+C anytime)
      * Automatic resume: if `--out` already exists, loads & hydrates it, skips already-converted PDFs
        (unless `--force` is passed), and continues appending remaining PDFs
  - Single-PDF Append mode (`--append-pdf` + `--manifest`):
      * Parses a single PDF (auto-detecting Week/Day from filename or using `--section` / `--title`)
      * Merges it cleanly into the matching Week section (or creates the section if new)
      * Replaces an existing notebook with the same title if `--replace` is set, or appends it
  - Ink Mode choice (`--ink-mode`):
      * `strokes` (default): Vector drawings / freehand paths -> Editable `strokes` on the slide canvas
      * `raster`: Renders vector ink/drawings into a cropped, compact image card to dramatically
        reduce JSON manifest size on heavy handwritten PDFs
  - Maximum cross-compatibility per slide:
      * Embedded raster images -> `image` cards positioned at their original coordinates
      * Text blocks (with bold/italic formatting) -> `markdown` cards positioned at their original coordinates
      * Optional fallback background rasterization (`--fallback-bg`)
  - Real-time verbose logging (`flush=True`):
      * Logs PDF open, slide-by-slide extraction metrics, PDF close, exact KB/MB written to JSON,
        and atomic JSON close after every file.

Requirements:
  pip install pymupdf
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import os
import re
import signal
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from engnotes_shard_writer import (
    get_sharded_total_bytes,
    hydrate_sharded_manifest,
    write_sharded_manifest,
)

try:
    import fitz  # PyMuPDF
except ImportError as exc:
    raise SystemExit(
        "PyMuPDF is required to inspect PDF text, raster images, and vector paths.\n"
        "Install it with: pip install pymupdf"
    ) from exc


STOP_REQUESTED = False


def _handle_sigint(signum: int, frame: Any) -> None:
    global STOP_REQUESTED
    if not STOP_REQUESTED:
        STOP_REQUESTED = True
        print(
            "\n[!] Ctrl+C detected — finishing current PDF & atomic JSON save cleanly before exiting...",
            flush=True
        )
    else:
        print("\n[!] Second Ctrl+C detected — exiting immediately.", flush=True)
        sys.exit(1)


signal.signal(signal.SIGINT, _handle_sigint)


SECTION_COLORS = [
    "#800000", "#991b1b", "#660000", "#b91c1c",
    "#7f1d1d", "#a16207", "#1e3a8a", "#065f46"
]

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

DAY_ORDER = {
    "mon": 1, "monday": 1,
    "tue": 2, "tues": 2, "tuesday": 2,
    "wed": 3, "wednesday": 3,
    "thu": 4, "thur": 4, "thurs": 4, "thursday": 4,
    "fri": 5, "friday": 5,
    "sat": 6, "saturday": 6,
    "sun": 7, "sunday": 7,
}


# ---------------------------------------------------------------------------
# Byte Formatting & Atomic JSON Checkpoint Writer
# ---------------------------------------------------------------------------
def format_size_kb_mb(num_bytes: int) -> str:
    kb = num_bytes / 1024.0
    mb = num_bytes / (1024.0 * 1024.0)
    if mb >= 1.0:
        return f"{kb:,.1f} KB ({mb:.2f} MB)"
    return f"{kb:,.1f} KB ({mb:.3f} MB)"


def atomic_write_json(out_path: Path, data: Dict[str, Any]) -> int:
    """
    Serializes `data` to a temporary file, flushes + fsyncs to disk, closes it,
    and atomically replaces `out_path` so an interrupted run never corrupts the JSON.
    Returns total bytes written.
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.name}.tmp")
    encoded = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")

    with tmp_path.open("wb") as f:
        f.write(encoded)
        f.flush()
        os.fsync(f.fileno())

    os.replace(tmp_path, out_path)
    return len(encoded)


# ---------------------------------------------------------------------------
# Filename Parsing & Week/Day Sorting
# ---------------------------------------------------------------------------
def parse_week_day_filename(pdf_path: Path) -> Tuple[int, str, int, str]:
    stem = pdf_path.stem.strip()
    m = re.match(r"^week[\s_-]*0*(\d+)[\s_-]+(.+)$", stem, flags=re.IGNORECASE)
    if m:
        week_num = int(m.group(1))
        raw_day = m.group(2).strip().replace("_", " ")
        day_clean = re.sub(r"\s+", " ", raw_day).strip()
        day_sort = DAY_ORDER.get(day_clean.lower(), 50)
        week_label = f"Week {week_num:02d}"
        notebook_title = f"Week {week_num:02d} — {day_clean}"
        return (week_num, week_label, day_sort, notebook_title)

    return (999, "Other Materials", 99, stem.replace("_", " "))


def parse_week_number_from_label(label: str) -> Optional[int]:
    m = re.search(r"week[\s_-]*0*(\d+)", label or "", flags=re.IGNORECASE)
    return int(m.group(1)) if m else None


# ---------------------------------------------------------------------------
# Color & Geometry Helpers
# ---------------------------------------------------------------------------
def rgb_tuple_to_hex(rgb: Optional[Tuple[float, ...]], default: str = "#1e293b") -> str:
    if not rgb or len(rgb) < 3:
        return default
    r = max(0, min(255, int(round(rgb[0] * 255))))
    g = max(0, min(255, int(round(rgb[1] * 255))))
    b = max(0, min(255, int(round(rgb[2] * 255))))
    return f"#{r:02x}{g:02x}{b:02x}"


def compute_pdf_to_slide_transform(
    pdf_w: float,
    pdf_h: float,
    slide_w: int,
    slide_h: int,
    margin: float = 24.0
) -> Tuple[float, float, float]:
    usable_w = max(100.0, slide_w - margin * 2)
    usable_h = max(100.0, slide_h - margin * 2)
    scale = min(usable_w / max(1.0, pdf_w), usable_h / max(1.0, pdf_h))
    offset_x = (slide_w - pdf_w * scale) / 2.0
    offset_y = (slide_h - pdf_h * scale) / 2.0
    return scale, offset_x, offset_y


def map_rect(
    rect: fitz.Rect,
    scale: float,
    ox: float,
    oy: float,
    slide_w: int,
    slide_h: int,
    min_w: float = 48.0,
    min_h: float = 36.0
) -> Tuple[int, int, int, int]:
    x = int(round(ox + rect.x0 * scale))
    y = int(round(oy + rect.y0 * scale))
    w = int(round(max(min_w, (rect.x1 - rect.x0) * scale)))
    h = int(round(max(min_h, (rect.y1 - rect.y0) * scale)))
    x = max(8, min(slide_w - 40, x))
    y = max(8, min(slide_h - 32, y))
    w = min(slide_w - x - 8, w)
    h = min(slide_h - y - 8, h)
    return x, y, max(24, w), max(24, h)


# ---------------------------------------------------------------------------
# Vector Paths -> Editable EngNotes Strokes OR Rasterized Ink Image Card
# ---------------------------------------------------------------------------
def _sample_cubic_bezier(
    p0: fitz.Point,
    p1: fitz.Point,
    p2: fitz.Point,
    p3: fitz.Point,
    steps: int = 6
) -> List[Tuple[float, float]]:
    pts: List[Tuple[float, float]] = []
    for s in range(1, steps + 1):
        t = s / steps
        mt = 1.0 - t
        x = (mt**3) * p0.x + 3 * (mt**2) * t * p1.x + 3 * mt * (t**2) * p2.x + (t**3) * p3.x
        y = (mt**3) * p0.y + 3 * (mt**2) * t * p1.y + 3 * mt * (t**2) * p2.y + (t**3) * p3.y
        pts.append((x, y))
    return pts


def extract_editable_strokes_from_pdf_page(
    page: fitz.Page,
    scale: float,
    ox: float,
    oy: float,
    min_stroke_len_px: float = 2.0
) -> Tuple[List[Dict[str, Any]], List[fitz.Rect]]:
    """
    Extracts vector drawings (freehand ink, lines, curves, rectangles, arrows) from
    a PDF page and converts them into editable EngNotes `strokes`.
    """
    drawings = page.get_drawings()
    strokes: List[Dict[str, Any]] = []
    complex_rects: List[fitz.Rect] = []
    page_area = max(1.0, page.rect.width * page.rect.height)
    stroke_idx = 1

    for d in drawings:
        d_rect: fitz.Rect = d.get("rect", fitz.Rect())
        if d_rect.is_empty:
            continue

        if (d_rect.width * d_rect.height) / page_area > 0.90 and d.get("fill") is not None:
            fill_hex = rgb_tuple_to_hex(d.get("fill"))
            if fill_hex.lower() in ("#ffffff", "#fefefe", "#fafafa"):
                continue

        stroke_rgb = d.get("color")
        fill_rgb = d.get("fill")
        width_pt = d.get("width") or 1.2
        opacity = d.get("stroke_opacity")
        if opacity is None:
            opacity = d.get("fill_opacity", 1.0)

        if stroke_rgb is None and fill_rgb is not None:
            if d_rect.width > 120 and d_rect.height > 120:
                complex_rects.append(d_rect)
            color_hex = rgb_tuple_to_hex(fill_rgb)
            tool = "highlighter" if (opacity is not None and opacity < 0.75) else "pen"
        else:
            color_hex = rgb_tuple_to_hex(stroke_rgb, default="#1e293b")
            tool = "highlighter" if (opacity is not None and opacity < 0.75) else "pen"

        items = d.get("items", [])
        polylines: List[List[Tuple[float, float]]] = []
        curr_poly: List[Tuple[float, float]] = []

        for item in items:
            op = item[0]
            if op == "l":
                p1, p2 = item[1], item[2]
                if not curr_poly:
                    curr_poly.append((p1.x, p1.y))
                elif math.hypot(curr_poly[-1][0] - p1.x, curr_poly[-1][1] - p1.y) > 0.75:
                    if len(curr_poly) >= 2:
                        polylines.append(curr_poly)
                    curr_poly = [(p1.x, p1.y)]
                curr_poly.append((p2.x, p2.y))

            elif op == "c":
                p1, p2, p3, p4 = item[1], item[2], item[3], item[4]
                if not curr_poly:
                    curr_poly.append((p1.x, p1.y))
                elif math.hypot(curr_poly[-1][0] - p1.x, curr_poly[-1][1] - p1.y) > 0.75:
                    if len(curr_poly) >= 2:
                        polylines.append(curr_poly)
                    curr_poly = [(p1.x, p1.y)]
                curr_poly.extend(_sample_cubic_bezier(p1, p2, p3, p4, steps=5))

            elif op == "re":
                if len(curr_poly) >= 2:
                    polylines.append(curr_poly)
                    curr_poly = []
                r: fitz.Rect = item[1]
                polylines.append([
                    (r.x0, r.y0), (r.x1, r.y0),
                    (r.x1, r.y1), (r.x0, r.y1), (r.x0, r.y0)
                ])

            elif op == "qu":
                if len(curr_poly) >= 2:
                    polylines.append(curr_poly)
                    curr_poly = []
                q = item[1]
                polylines.append([
                    (q.ul.x, q.ul.y), (q.ur.x, q.ur.y),
                    (q.lr.x, q.lr.y), (q.ll.x, q.ll.y), (q.ul.x, q.ul.y)
                ])

        if len(curr_poly) >= 2:
            polylines.append(curr_poly)

        if d.get("closePath") and polylines and len(polylines[-1]) >= 2:
            if polylines[-1][0] != polylines[-1][-1]:
                polylines[-1].append(polylines[-1][0])

        stroke_w = round(max(1.2, min(18.0, width_pt * scale)), 2)

        for poly in polylines:
            scaled_pts = [
                {"x": round(ox + px * scale, 2), "y": round(oy + py * scale, 2)}
                for px, py in poly
            ]
            total_len = sum(
                math.hypot(
                    scaled_pts[i + 1]["x"] - scaled_pts[i]["x"],
                    scaled_pts[i + 1]["y"] - scaled_pts[i]["y"]
                )
                for i in range(len(scaled_pts) - 1)
            )
            if total_len < min_stroke_len_px and len(scaled_pts) <= 2:
                continue

            strokes.append({
                "id": f"stroke-{stroke_idx}",
                "tool": tool,
                "color": color_hex,
                "width": stroke_w,
                "points": scaled_pts
            })
            stroke_idx += 1

    return strokes, complex_rects


def extract_raster_ink_card_from_pdf_page(
    page: fitz.Page,
    page_id: str,
    slide_num: int,
    scale: float,
    ox: float,
    oy: float,
    slide_w: int,
    slide_h: int,
    dpi: int = 144,
    img_format: str = "png"
) -> Optional[Dict[str, Any]]:
    """
    Renders only the vector drawings / ink annotations on `page` into a single
    cropped image card positioned at the bounding box of the ink.
    Text and embedded raster images are stripped from a temporary scratch copy
    so only the ink/drawings are rasterized without duplicating text or figures.
    """
    drawings = page.get_drawings()
    page_area = max(1.0, page.rect.width * page.rect.height)
    ink_union = fitz.Rect()

    for d in drawings:
        d_rect: fitz.Rect = d.get("rect", fitz.Rect())
        if d_rect.is_empty:
            continue
        if (d_rect.width * d_rect.height) / page_area > 0.90 and d.get("fill") is not None:
            fill_hex = rgb_tuple_to_hex(d.get("fill"))
            if fill_hex.lower() in ("#ffffff", "#fefefe", "#fafafa"):
                continue
        ink_union |= d_rect

    # Also include PDF ink annotations if present
    for annot in page.annots() or []:
        if annot.type and annot.type[0] in (8, 15):
            ink_union |= annot.rect

    if ink_union.is_empty or ink_union.width < 2 or ink_union.height < 2:
        return None

    # Add small padding around ink bounds
    pad = 4.0
    clip_rect = fitz.Rect(
        max(page.rect.x0, ink_union.x0 - pad),
        max(page.rect.y0, ink_union.y0 - pad),
        min(page.rect.x1, ink_union.x1 + pad),
        min(page.rect.y1, ink_union.y1 + pad),
    )

    # Render on a temporary single-page scratch PDF with text & embedded images removed
    # so the rasterized ink card contains ONLY vector strokes/annotations (with alpha transparency).
    scratch_doc = fitz.open()
    try:
        scratch_doc.insert_pdf(page.parent, from_page=page.number, to_page=page.number)
        scratch_page = scratch_doc[0]

        # Remove embedded raster images from scratch page
        for img_info in scratch_page.get_images(full=True):
            try:
                scratch_page.delete_image(img_info[0])
            except Exception:
                pass

        # Redact selectable text blocks with transparent fill so text isn't baked into ink image
        raw_blocks = scratch_page.get_text("blocks") or []
        has_text_redactions = False
        for blk in raw_blocks:
            if len(blk) >= 7 and blk[6] == 0:
                t_rect = fitz.Rect(blk[0], blk[1], blk[2], blk[3])
                if not t_rect.is_empty:
                    scratch_page.add_redact_annot(t_rect, fill=False)
                    has_text_redactions = True
        if has_text_redactions:
            scratch_page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE)

        use_alpha = img_format == "png"
        pix = scratch_page.get_pixmap(dpi=dpi, clip=clip_rect, alpha=use_alpha)
        if img_format == "jpeg":
            img_bytes = pix.tobytes("jpeg", jpg_quality=85)
            mime = "image/jpeg"
        else:
            img_bytes = pix.tobytes("png")
            mime = "image/png"
    finally:
        scratch_doc.close()

    b64 = base64.b64encode(img_bytes).decode("ascii")
    x, y, w, h = map_rect(clip_rect, scale, ox, oy, slide_w, slide_h, min_w=24, min_h=24)

    return {
        "id": f"{page_id}-s{slide_num}-ink-raster",
        "type": "image",
        "title": f"Slide {slide_num} Ink Layer",
        "src": f"data:{mime};base64,{b64}",
        "x": x,
        "y": y,
        "w": w,
        "h": h
    }


# ---------------------------------------------------------------------------
# Raster Images -> EngNotes Image Cards
# ---------------------------------------------------------------------------
def extract_image_cards_from_pdf_page(
    doc: fitz.Document,
    page: fitz.Page,
    page_id: str,
    slide_num: int,
    scale: float,
    ox: float,
    oy: float,
    slide_w: int,
    slide_h: int
) -> List[Dict[str, Any]]:
    cards: List[Dict[str, Any]] = []
    seen_xrefs = set()
    img_infos = page.get_images(full=True)

    for idx, info in enumerate(img_infos, start=1):
        xref = info[0]
        if xref in seen_xrefs:
            continue
        seen_xrefs.add(xref)

        rects = page.get_image_rects(xref)
        if not rects:
            continue

        try:
            base_img = doc.extract_image(xref)
        except Exception:
            continue

        img_bytes = base_img.get("image")
        ext = (base_img.get("ext") or "png").lower()
        if not img_bytes:
            continue

        mime = f"image/{'jpeg' if ext in ('jpg', 'jpeg') else ext}"
        b64 = base64.b64encode(img_bytes).decode("ascii")
        data_url = f"data:{mime};base64,{b64}"

        for r_idx, rect in enumerate(rects, start=1):
            if rect.width < 12 or rect.height < 12:
                continue
            x, y, w, h = map_rect(rect, scale, ox, oy, slide_w, slide_h, min_w=48, min_h=48)
            cards.append({
                "id": f"{page_id}-s{slide_num}-img-{idx}-{r_idx}",
                "type": "image",
                "title": f"Figure {idx}",
                "src": data_url,
                "x": x,
                "y": y,
                "w": w,
                "h": h
            })

    return cards


# ---------------------------------------------------------------------------
# Text Blocks -> EngNotes Markdown Cards
# ---------------------------------------------------------------------------
def _format_span_markdown(span: Dict[str, Any]) -> str:
    txt = span.get("text", "")
    if not txt or not txt.strip():
        return txt
    flags = span.get("flags", 0)
    is_bold = bool(flags & 16)
    is_italic = bool(flags & 2)
    is_mono = bool(flags & 8)

    lead = txt[: len(txt) - len(txt.lstrip())]
    trail = txt[len(txt.rstrip()) :]
    core = txt.strip()

    if is_mono:
        core = f"`{core}`"
    if is_bold and is_italic:
        core = f"***{core}***"
    elif is_bold:
        core = f"**{core}**"
    elif is_italic:
        core = f"*{core}*"
    return f"{lead}{core}{trail}"


def extract_markdown_cards_from_pdf_page(
    page: fitz.Page,
    page_id: str,
    slide_num: int,
    scale: float,
    ox: float,
    oy: float,
    slide_w: int,
    slide_h: int
) -> List[Dict[str, Any]]:
    raw_dict = page.get_text("dict", flags=fitz.TEXTFLAGS_TEXT)
    blocks = raw_dict.get("blocks", [])

    parsed_blocks: List[Dict[str, Any]] = []
    font_sizes: List[float] = []

    for b in blocks:
        if b.get("type") != 0:
            continue
        bbox = fitz.Rect(b["bbox"])
        lines_md: List[str] = []
        block_max_size = 0.0

        for line in b.get("lines", []):
            spans = line.get("spans", [])
            if not spans:
                continue
            line_max = max((s.get("size", 11.0) for s in spans), default=11.0)
            block_max_size = max(block_max_size, line_max)
            font_sizes.append(line_max)
            line_str = "".join(_format_span_markdown(s) for s in spans).strip()
            if line_str:
                lines_md.append(line_str)

        text_content = "\n".join(lines_md).strip()
        if text_content:
            parsed_blocks.append({
                "rect": bbox,
                "text": text_content,
                "max_size": block_max_size
            })

    if not parsed_blocks:
        return []

    median_size = sorted(font_sizes)[len(font_sizes) // 2] if font_sizes else 11.0

    for pb in parsed_blocks:
        sz = pb["max_size"]
        txt = pb["text"]
        if "\n" not in txt and len(txt) <= 100:
            clean_heading = txt.replace("**", "").replace("*", "").strip()
            if sz >= median_size * 1.45:
                pb["text"] = f"# {clean_heading}"
            elif sz >= median_size * 1.22:
                pb["text"] = f"## {clean_heading}"

    parsed_blocks.sort(key=lambda item: (round(item["rect"].y0 / 12.0), item["rect"].x0))
    merged: List[Dict[str, Any]] = []
    for pb in parsed_blocks:
        if not merged:
            merged.append(pb)
            continue
        prev = merged[-1]
        r1, r2 = prev["rect"], pb["rect"]
        same_col = abs(r1.x0 - r2.x0) < 28.0 and abs(r1.width - r2.width) < 90.0
        v_gap = r2.y0 - r1.y1
        if same_col and -4.0 <= v_gap <= 22.0:
            prev["rect"] = r1 | r2
            prev["text"] = f"{prev['text']}\n\n{pb['text']}"
        else:
            merged.append(pb)

    cards: List[Dict[str, Any]] = []
    for idx, mb in enumerate(merged, start=1):
        x, y, w, h = map_rect(
            mb["rect"], scale, ox, oy, slide_w, slide_h,
            min_w=140.0, min_h=56.0
        )
        line_count = max(1, mb["text"].count("\n") + 1)
        min_needed_h = min(slide_h - y - 8, 32 + line_count * 20)
        h = max(h, min_needed_h)

        first_plain = re.sub(r"^[#*`\s]+", "", mb["text"].splitlines()[0]).strip()
        title = (first_plain[:44] + "...") if len(first_plain) > 47 else (first_plain or f"Notes {idx}")

        cards.append({
            "id": f"{page_id}-s{slide_num}-md-{idx}",
            "type": "markdown",
            "title": title,
            "content": mb["text"],
            "x": x,
            "y": y,
            "w": w,
            "h": h
        })

    return cards


# ---------------------------------------------------------------------------
# PDF Page & Document -> EngNotes Slide / Notebook Page Builders
# ---------------------------------------------------------------------------
def convert_pdf_page_to_slide(
    doc: fitz.Document,
    page: fitz.Page,
    page_id: str,
    slide_num: int,
    fmt: str = "16:9",
    fallback_bg: bool = False,
    ink_mode: str = "strokes",
    raster_dpi: int = 144,
    raster_format: str = "png"
) -> Dict[str, Any]:
    slide_w, slide_h = PAGE_DIMS["a4" if fmt == "a4" else "16:9"]
    pdf_w, pdf_h = page.rect.width, page.rect.height
    scale, ox, oy = compute_pdf_to_slide_transform(pdf_w, pdf_h, slide_w, slide_h, margin=24.0)

    strokes: List[Dict[str, Any]] = []
    raster_ink_card: Optional[Dict[str, Any]] = None

    if ink_mode == "raster":
        raster_ink_card = extract_raster_ink_card_from_pdf_page(
            page=page,
            page_id=page_id,
            slide_num=slide_num,
            scale=scale,
            ox=ox,
            oy=oy,
            slide_w=slide_w,
            slide_h=slide_h,
            dpi=raster_dpi,
            img_format=raster_format
        )
    else:
        strokes, _ = extract_editable_strokes_from_pdf_page(page, scale, ox, oy)

    image_cards = extract_image_cards_from_pdf_page(
        doc, page, page_id, slide_num, scale, ox, oy, slide_w, slide_h
    )
    md_cards = extract_markdown_cards_from_pdf_page(
        page, page_id, slide_num, scale, ox, oy, slide_w, slide_h
    )

    cards: List[Dict[str, Any]] = []
    if fallback_bg and not image_cards and raster_ink_card is None:
        pix = page.get_pixmap(dpi=150, alpha=False)
        b64 = base64.b64encode(pix.tobytes("png")).decode("ascii")
        x, y, w, h = map_rect(page.rect, scale, ox, oy, slide_w, slide_h)
        cards.append({
            "id": f"{page_id}-s{slide_num}-bg",
            "type": "image",
            "title": f"Slide {slide_num} Reference",
            "src": f"data:image/png;base64,{b64}",
            "x": x,
            "y": y,
            "w": w,
            "h": h
        })

    cards.extend(image_cards)
    cards.extend(md_cards)
    if raster_ink_card is not None:
        cards.append(raster_ink_card)

    return {
        "id": f"{page_id}-s{slide_num}",
        "format": fmt,
        "grid": "dots",
        "cards": cards,
        "strokes": strokes
    }


def convert_pdf_to_engnotes_page(
    pdf_path: Path,
    pg_id: str,
    notebook_title: str,
    fmt: str = "16:9",
    fallback_bg: bool = False,
    ink_mode: str = "strokes",
    raster_dpi: int = 144,
    raster_format: str = "png",
    now_ms: Optional[int] = None,
    source_rel_path: Optional[str] = None
) -> Tuple[Dict[str, Any], int, int, int]:
    """
    Opens a PDF file, converts every page into an EngNotes Slide, closes the PDF file,
    and returns:
      (page_obj, total_strokes_count, total_image_cards, total_markdown_cards)
    """
    if now_ms is None:
        now_ms = int(time.time() * 1000)

    slides: List[Dict[str, Any]] = []
    nb_strokes = 0
    nb_img_cards = 0
    nb_md_cards = 0

    t_open = time.perf_counter()
    print(f"  -> [OPEN]  Opening PDF: {pdf_path.name}", flush=True)

    doc = fitz.open(pdf_path)
    try:
        total_pdf_pages = len(doc)
        print(
            f"     [INFO]  Opened {pdf_path.name} ({total_pdf_pages} page(s), ink-mode={ink_mode})",
            flush=True
        )

        for page_zero_idx in range(total_pdf_pages):
            slide_num = page_zero_idx + 1
            slide_obj = convert_pdf_page_to_slide(
                doc=doc,
                page=doc[page_zero_idx],
                page_id=pg_id,
                slide_num=slide_num,
                fmt=fmt,
                fallback_bg=fallback_bg,
                ink_mode=ink_mode,
                raster_dpi=raster_dpi,
                raster_format=raster_format
            )
            slides.append(slide_obj)
            s_strokes = len(slide_obj["strokes"])
            s_imgs = sum(1 for c in slide_obj["cards"] if c.get("type") == "image")
            s_mds = sum(1 for c in slide_obj["cards"] if c.get("type") == "markdown")
            nb_strokes += s_strokes
            nb_img_cards += s_imgs
            nb_md_cards += s_mds

            ink_summary = (
                f"{s_strokes} strokes"
                if ink_mode == "strokes"
                else ("1 raster ink layer" if any(c["id"].endswith("-ink-raster") for c in slide_obj["cards"]) else "0 ink")
            )
            print(
                f"     [SLIDE] Page {slide_num}/{total_pdf_pages}: "
                f"{ink_summary}, {s_imgs} image card(s), {s_mds} markdown card(s)",
                flush=True
            )
    finally:
        doc.close()
        elapsed = time.perf_counter() - t_open
        print(f"  <- [CLOSE] Closed PDF: {pdf_path.name} (elapsed: {elapsed:.2f}s)", flush=True)

    if not slides:
        slides.append({
            "id": f"{pg_id}-s1",
            "format": fmt,
            "grid": "dots",
            "cards": [],
            "strokes": []
        })

    page_obj: Dict[str, Any] = {
        "id": pg_id,
        "title": notebook_title,
        "published": True,
        "format": fmt,
        "updatedAt": now_ms,
        "slides": slides
    }
    if source_rel_path:
        page_obj["sourcePdf"] = source_rel_path

    return page_obj, nb_strokes, nb_img_cards, nb_md_cards


# ---------------------------------------------------------------------------
# Resume / Existing Manifest Helpers
# ---------------------------------------------------------------------------
def _section_sort_key(sec: Dict[str, Any], fallback_idx: int) -> Tuple[int, int, str]:
    title = sec.get("title", "")
    wnum = parse_week_number_from_label(title)
    if wnum is not None:
        return (0, wnum, title.lower())
    if title.strip().lower() == "other materials":
        return (2, 999, title.lower())
    return (1, fallback_idx, title.lower())


def _page_day_sort_key(page_obj: Dict[str, Any], fallback_idx: int) -> Tuple[int, str]:
    title = page_obj.get("title", "")
    m = re.search(r"(?:—|-|_)\s*([A-Za-z]+)\s*$", title)
    if m:
        day_token = m.group(1).lower()
        if day_token in DAY_ORDER:
            return (DAY_ORDER[day_token], title.lower())
    return (50 + fallback_idx, title.lower())


def load_or_create_manifest_for_directory(
    out_path: Path,
    course_id: str,
    course_title: str
) -> Tuple[Dict[str, Any], Set[str], Set[str]]:
    converted_sources: Set[str] = set()
    converted_titles: Set[str] = set()
    if out_path.is_file():
        print(f"[RESUME] Found existing manifest at: {out_path}", flush=True)
        try:
            manifest = json.loads(out_path.read_text(encoding="utf-8"))
            manifest = hydrate_sharded_manifest(out_path, manifest)
            if isinstance(manifest, dict) and isinstance(manifest.get("sections"), list):
                existing_bytes = get_sharded_total_bytes(out_path)
                for sec in manifest.get("sections", []):
                    for sub in sec.get("subsections", []):
                        for pg in sub.get("pages", []):
                            if pg.get("sourcePdf"):
                                converted_sources.add(str(pg["sourcePdf"]).lower())
                            if pg.get("title"):
                                converted_titles.add(str(pg["title"]).strip().lower())
                print(
                    f"[RESUME] Loaded existing manifest ({format_size_kb_mb(existing_bytes)}, "
                    f"{len(manifest['sections'])} section(s), {len(converted_titles)} existing notebook(s)).",
                    flush=True
                )
                return manifest, converted_sources, converted_titles
        except Exception as exc:
            backup = out_path.with_suffix(f".corrupt-{int(time.time())}.json")
            out_path.replace(backup)
            print(
                f"[WARN] Could not parse existing JSON ({exc}). Backed up to {backup} and starting fresh.",
                flush=True
            )

    print(f"[INIT] Initializing new manifest at: {out_path}", flush=True)
    manifest = {
        "courseId": course_id,
        "courseTitle": course_title,
        "exportedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "iframePresets": DEFAULT_IFRAME_PRESETS,
        "sections": []
    }
    return manifest, converted_sources, converted_titles


# ---------------------------------------------------------------------------
# Directory Crawler -> Incremental Fault-Tolerant Manifest Builder
# ---------------------------------------------------------------------------
def build_manifest_from_pdf_directory(
    input_dir: Path,
    out_path: Path,
    course_id: str,
    course_title: str,
    fmt: str = "16:9",
    recursive: bool = False,
    fallback_bg: bool = False,
    force_reconvert: bool = False,
    ink_mode: str = "strokes",
    raster_dpi: int = 144,
    raster_format: str = "png"
) -> Dict[str, Any]:
    pattern = "**/*.pdf" if recursive else "*.pdf"
    pdf_files = sorted(
        [p for p in input_dir.glob(pattern) if p.is_file() and not p.name.startswith(".")],
        key=lambda p: (
            parse_week_day_filename(p)[0],
            parse_week_day_filename(p)[2],
            p.name.lower()
        )
    )

    if not pdf_files:
        raise FileNotFoundError(f"No PDF files found in {input_dir} (recursive={recursive}).")

    manifest, converted_sources, converted_titles = load_or_create_manifest_for_directory(
        out_path=out_path,
        course_id=course_id,
        course_title=course_title
    )

    total_files = len(pdf_files)
    converted_now = 0
    skipped_now = 0
    session_written_bytes = 0

    print(
        f"\n[START] Found {total_files} PDF file(s) in {input_dir}\n"
        f"        Target JSON: {out_path} | Format: {fmt} | Ink mode: {ink_mode} | Fallback BG: {fallback_bg}\n",
        flush=True
    )

    for idx, pdf_path in enumerate(pdf_files, start=1):
        if STOP_REQUESTED:
            print("[STOP] Halting cleanly before next PDF as requested.", flush=True)
            break

        week_num, week_label, _, notebook_title = parse_week_day_filename(pdf_path)
        rel_source = pdf_path.relative_to(input_dir).as_posix()

        already_done = (
            rel_source.lower() in converted_sources
            or notebook_title.strip().lower() in converted_titles
        )
        if already_done and not force_reconvert:
            skipped_now += 1
            print(
                f"[{idx}/{total_files}] [SKIP] Already in JSON: {rel_source} ('{notebook_title}')",
                flush=True
            )
            continue

        print(
            f"[{idx}/{total_files}] [WORK] Processing {rel_source} -> [{week_label}] / {notebook_title}",
            flush=True
        )

        sections: List[Dict[str, Any]] = manifest.setdefault("sections", [])
        target_sec: Optional[Dict[str, Any]] = None
        for sec in sections:
            sec_title = (sec.get("title") or "").strip()
            if sec_title.lower() == week_label.lower():
                target_sec = sec
                break
            if week_num != 999 and parse_week_number_from_label(sec_title) == week_num:
                target_sec = sec
                break

        if target_sec is None:
            base_sec_id = (
                f"sec-week-{week_num:02d}"
                if week_num != 999
                else f"sec-other-{len(sections) + 1}"
            )
            existing_sec_ids = {s.get("id") for s in sections}
            sec_id = base_sec_id
            suffix = 2
            while sec_id in existing_sec_ids:
                sec_id = f"{base_sec_id}-{suffix}"
                suffix += 1

            target_sec = {
                "id": sec_id,
                "title": week_label,
                "color": SECTION_COLORS[len(sections) % len(SECTION_COLORS)],
                "expanded": (len(sections) == 0),
                "subsections": [
                    {
                        "id": f"{sec_id}-sub-notebooks",
                        "title": "Notebooks",
                        "expanded": True,
                        "pages": []
                    }
                ]
            }
            sections.append(target_sec)
            indexed_secs = list(enumerate(sections))
            indexed_secs.sort(key=lambda pair: _section_sort_key(pair[1], pair[0]))
            manifest["sections"] = [pair[1] for pair in indexed_secs]

        subsections = target_sec.setdefault("subsections", [])
        if not subsections:
            subsections.append({
                "id": f"{target_sec.get('id', 'sec')}-sub-notebooks",
                "title": "Notebooks",
                "expanded": True,
                "pages": []
            })
        target_sub = subsections[0]
        pages_list: List[Dict[str, Any]] = target_sub.setdefault("pages", [])

        existing_pg_idx = next(
            (
                i for i, p in enumerate(pages_list)
                if str(p.get("sourcePdf") or "").lower() == rel_source.lower()
                or (p.get("title") or "").strip().lower() == notebook_title.strip().lower()
            ),
            None
        )

        all_page_ids = {
            pg.get("id")
            for s in manifest.get("sections", [])
            for sb in s.get("subsections", [])
            for pg in sb.get("pages", [])
        }

        if existing_pg_idx is not None:
            pg_id = pages_list[existing_pg_idx].get("id") or f"pg-w{week_num:02d}-{existing_pg_idx + 1}"
        else:
            prefix = f"pg-w{week_num:02d}" if week_num != 999 else "pg-other"
            counter = len(pages_list) + 1
            pg_id = f"{prefix}-{counter}"
            while pg_id in all_page_ids:
                counter += 1
                pg_id = f"{prefix}-{counter}"

        prev_file_bytes = get_sharded_total_bytes(out_path)

        try:
            page_obj, nb_strokes, nb_imgs, nb_mds = convert_pdf_to_engnotes_page(
                pdf_path=pdf_path,
                pg_id=pg_id,
                notebook_title=notebook_title,
                fmt=fmt,
                fallback_bg=fallback_bg,
                ink_mode=ink_mode,
                raster_dpi=raster_dpi,
                raster_format=raster_format,
                now_ms=int(time.time() * 1000),
                source_rel_path=rel_source
            )
        except Exception as exc:
            print(f"  !! [ERROR] Failed converting {rel_source}: {exc}\n", flush=True)
            continue

        if existing_pg_idx is not None:
            pages_list[existing_pg_idx] = page_obj
        else:
            pages_list.append(page_obj)
            indexed_pages = list(enumerate(pages_list))
            indexed_pages.sort(key=lambda pair: _page_day_sort_key(pair[1], pair[0]))
            target_sub["pages"] = [pair[1] for pair in indexed_pages]

        manifest["exportedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        pdf_payload_bytes = len(json.dumps(page_obj, ensure_ascii=False).encode("utf-8"))
        shard_stats = write_sharded_manifest(out_path, manifest)
        total_json_bytes = shard_stats["total_bytes"]
        delta_bytes = max(0, total_json_bytes - prev_file_bytes)

        converted_sources.add(rel_source.lower())
        converted_titles.add(notebook_title.strip().lower())
        converted_now += 1
        session_written_bytes += pdf_payload_bytes

        print(
            f"  >> [JSON SAVED & CLOSED] Wrote {format_size_kb_mb(pdf_payload_bytes)} for this PDF "
            f"(delta: +{format_size_kb_mb(delta_bytes)}) | "
            f"Index: {format_size_kb_mb(shard_stats['index_bytes'])} | "
            f"Total ({shard_stats['shard_count']} shards): {format_size_kb_mb(total_json_bytes)}\n"
            f"     Contents: {len(page_obj['slides'])} slide(s), {nb_strokes} strokes, "
            f"{nb_imgs} image card(s), {nb_mds} markdown card(s)\n",
            flush=True
        )

    final_bytes = get_sharded_total_bytes(out_path)
    index_bytes = out_path.stat().st_size if out_path.is_file() else 0
    print(
        "====================================================================\n"
        f"[SUMMARY] Converted this run: {converted_now} | Skipped (already done): {skipped_now} | Total scanned: {total_files}\n"
        f"          Session JSON payload written: {format_size_kb_mb(session_written_bytes)}\n"
        f"          Index manifest file size:     {format_size_kb_mb(index_bytes)}\n"
        f"          Total sharded bundle size:    {format_size_kb_mb(final_bytes)}\n"
        f"          Saved and closed at:          {out_path}\n"
        "====================================================================",
        flush=True
    )
    return manifest


# ---------------------------------------------------------------------------
# Single-PDF Append into Existing Course Manifest
# ---------------------------------------------------------------------------
def append_single_pdf_to_manifest(
    manifest: Dict[str, Any],
    pdf_path: Path,
    fmt: str = "16:9",
    fallback_bg: bool = False,
    ink_mode: str = "strokes",
    raster_dpi: int = 144,
    raster_format: str = "png",
    section_override: Optional[str] = None,
    title_override: Optional[str] = None,
    replace_existing: bool = False
) -> Tuple[Dict[str, Any], int]:
    week_num, inferred_week_label, _, inferred_nb_title = parse_week_day_filename(pdf_path)

    target_section_title = section_override.strip() if section_override else inferred_week_label
    target_notebook_title = title_override.strip() if title_override else inferred_nb_title

    override_wk = parse_week_number_from_label(target_section_title)
    if override_wk is not None:
        week_num = override_wk

    sections: List[Dict[str, Any]] = manifest.setdefault("sections", [])

    target_sec: Optional[Dict[str, Any]] = None
    for sec in sections:
        sec_title = (sec.get("title") or "").strip()
        if sec_title.lower() == target_section_title.lower():
            target_sec = sec
            break
        if week_num != 999 and parse_week_number_from_label(sec_title) == week_num:
            target_sec = sec
            break

    if target_sec is None:
        base_sec_id = (
            f"sec-week-{week_num:02d}"
            if week_num != 999
            else "sec-" + re.sub(r"[^a-z0-9]+", "-", target_section_title.lower()).strip("-")
        )
        existing_sec_ids = {s.get("id") for s in sections}
        sec_id = base_sec_id
        suffix = 2
        while sec_id in existing_sec_ids:
            sec_id = f"{base_sec_id}-{suffix}"
            suffix += 1

        target_sec = {
            "id": sec_id,
            "title": target_section_title,
            "color": SECTION_COLORS[len(sections) % len(SECTION_COLORS)],
            "expanded": True,
            "subsections": [
                {
                    "id": f"{sec_id}-sub-notebooks",
                    "title": "Notebooks",
                    "expanded": True,
                    "pages": []
                }
            ]
        }
        sections.append(target_sec)
        indexed_secs = list(enumerate(sections))
        indexed_secs.sort(key=lambda pair: _section_sort_key(pair[1], pair[0]))
        manifest["sections"] = [pair[1] for pair in indexed_secs]

    subsections = target_sec.setdefault("subsections", [])
    if not subsections:
        subsections.append({
            "id": f"{target_sec.get('id', 'sec')}-sub-notebooks",
            "title": "Notebooks",
            "expanded": True,
            "pages": []
        })

    target_sub = subsections[0]
    pages_list: List[Dict[str, Any]] = target_sub.setdefault("pages", [])

    all_page_ids = {
        pg.get("id")
        for sec in manifest.get("sections", [])
        for sub in sec.get("subsections", [])
        for pg in sub.get("pages", [])
    }

    existing_idx: Optional[int] = None
    for idx, pg in enumerate(pages_list):
        if (pg.get("title") or "").strip().lower() == target_notebook_title.lower():
            existing_idx = idx
            break

    if existing_idx is not None and replace_existing:
        pg_id = pages_list[existing_idx].get("id") or f"pg-w{week_num:02d}-{existing_idx + 1}"
    else:
        prefix = f"pg-w{week_num:02d}" if week_num != 999 else "pg-import"
        counter = len(pages_list) + 1
        pg_id = f"{prefix}-{counter}"
        while pg_id in all_page_ids:
            counter += 1
            pg_id = f"{prefix}-{counter}"

    now_ms = int(time.time() * 1000)
    new_page_obj, nb_strokes, nb_imgs, nb_mds = convert_pdf_to_engnotes_page(
        pdf_path=pdf_path,
        pg_id=pg_id,
        notebook_title=target_notebook_title,
        fmt=fmt,
        fallback_bg=fallback_bg,
        ink_mode=ink_mode,
        raster_dpi=raster_dpi,
        raster_format=raster_format,
        now_ms=now_ms,
        source_rel_path=pdf_path.name
    )

    action_verb = "Appended"
    if existing_idx is not None and replace_existing:
        pages_list[existing_idx] = new_page_obj
        action_verb = "Replaced"
    else:
        pages_list.append(new_page_obj)
        indexed_pages = list(enumerate(pages_list))
        indexed_pages.sort(key=lambda pair: _page_day_sort_key(pair[1], pair[0]))
        target_sub["pages"] = [pair[1] for pair in indexed_pages]

    manifest["exportedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    pdf_payload_bytes = len(json.dumps(new_page_obj, ensure_ascii=False).encode("utf-8"))

    print(
        f"  [OK] {action_verb}: [{target_sec['title']}] / {target_notebook_title} "
        f"({pdf_path.name}) -> {len(new_page_obj['slides'])} slides, {nb_strokes} strokes, "
        f"{nb_imgs} image card(s), {nb_mds} markdown card(s)",
        flush=True
    )
    return manifest, pdf_payload_bytes


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------
def main() -> None:
    parser = argparse.ArgumentParser(
        description="Build an EngNotes sharded course-manifest.json from a directory of WeekXX_Day.pdf files, "
                    "or append a single PDF into an existing course-manifest.json."
    )

    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument(
        "--input-dir",
        help="Directory containing PDFs named like Week01_Monday.pdf (builds or resumes a manifest)"
    )
    mode_group.add_argument(
        "--append-pdf",
        help="Path to a single PDF file to append into an existing course-manifest.json"
    )

    parser.add_argument(
        "--manifest",
        default=None,
        help="Existing course-manifest.json to update when using --append-pdf"
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Output manifest JSON path (defaults to course-manifest.json for --input-dir, "
             "or overwrites --manifest in place for --append-pdf)"
    )
    parser.add_argument(
        "--course-id",
        default="ENGR-course-import",
        help="EngNotes courseId (used when creating a new manifest)"
    )
    parser.add_argument(
        "--course-title",
        default="Imported Course Notes",
        help="EngNotes courseTitle (used when creating a new manifest)"
    )
    parser.add_argument(
        "--format",
        choices=["16:9", "a4"],
        default="16:9",
        help="Target EngNotes slide format (16:9 or a4)"
    )
    parser.add_argument(
        "--ink-mode",
        choices=["strokes", "raster"],
        default="strokes",
        help="Import PDF vector drawings as editable vector `strokes` (default) or as a compact "
             "`raster` image card overlay to keep manifest file size small"
    )
    parser.add_argument(
        "--raster-dpi",
        type=int,
        default=144,
        help="DPI used when --ink-mode raster is active (default: 144)"
    )
    parser.add_argument(
        "--raster-format",
        choices=["png", "jpeg"],
        default="png",
        help="Image format for --ink-mode raster: 'png' (transparent background, default) or 'jpeg'"
    )
    parser.add_argument(
        "--recursive",
        action="store_true",
        help="Recursively search subdirectories for WeekXX_Day.pdf files (directory mode)"
    )
    parser.add_argument(
        "--fallback-bg",
        action="store_true",
        help="Render a background reference image card on pages that contain no embedded raster images"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-convert and overwrite PDFs even if already present in the output JSON (directory mode)"
    )
    parser.add_argument(
        "--section",
        default=None,
        help="Override target Section title when using --append-pdf (e.g., 'Week 04')"
    )
    parser.add_argument(
        "--title",
        default=None,
        help="Override target Notebook/Page title when using --append-pdf (e.g., 'Week 04 — Friday')"
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="If a notebook with the same title already exists in the target section, replace it instead of duplicating"
    )

    args = parser.parse_args()

    if args.input_dir:
        in_dir = Path(args.input_dir).resolve()
        if not in_dir.is_dir():
            raise NotADirectoryError(f"Input directory not found: {in_dir}")

        out_path = Path(args.out or "course-manifest.json").resolve()
        build_manifest_from_pdf_directory(
            input_dir=in_dir,
            out_path=out_path,
            course_id=args.course_id,
            course_title=args.course_title,
            fmt=args.format,
            recursive=args.recursive,
            fallback_bg=args.fallback_bg,
            force_reconvert=args.force,
            ink_mode=args.ink_mode,
            raster_dpi=args.raster_dpi,
            raster_format=args.raster_format
        )

    elif args.append_pdf:
        pdf_path = Path(args.append_pdf).resolve()
        if not pdf_path.is_file():
            raise FileNotFoundError(f"PDF file not found: {pdf_path}")

        if not args.manifest:
            raise ValueError("--manifest <path/to/course-manifest.json> is required when using --append-pdf.")

        manifest_path = Path(args.manifest).resolve()
        if not manifest_path.is_file():
            raise FileNotFoundError(f"Existing manifest not found: {manifest_path}")

        print(f"[OPEN] Loading existing manifest: {manifest_path}", flush=True)
        prev_bytes = get_sharded_total_bytes(manifest_path)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest = hydrate_sharded_manifest(manifest_path, manifest)

        manifest, payload_bytes = append_single_pdf_to_manifest(
            manifest=manifest,
            pdf_path=pdf_path,
            fmt=args.format,
            fallback_bg=args.fallback_bg,
            ink_mode=args.ink_mode,
            raster_dpi=args.raster_dpi,
            raster_format=args.raster_format,
            section_override=args.section,
            title_override=args.title,
            replace_existing=args.replace
        )

        out_path = Path(args.out).resolve() if args.out else manifest_path
        shard_stats = write_sharded_manifest(out_path, manifest)
        total_bytes = shard_stats["total_bytes"]
        delta_bytes = max(0, total_bytes - prev_bytes)
        print(
            f"  >> [JSON SAVED & CLOSED] Wrote {format_size_kb_mb(payload_bytes)} for this PDF "
            f"(delta: +{format_size_kb_mb(delta_bytes)}) | "
            f"Index: {format_size_kb_mb(shard_stats['index_bytes'])} | "
            f"Total ({shard_stats['shard_count']} shards): {format_size_kb_mb(total_bytes)} at {out_path}",
            flush=True
        )


if __name__ == "__main__":
    main()
