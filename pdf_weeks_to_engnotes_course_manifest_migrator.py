#!/usr/bin/env python3
"""
pdf_weeks_to_engnotes_course_manifest_migrator.py

Crawls a directory for PDF files named like "Week01_Monday.pdf" (or "Week 1 - Lecture.pdf", etc.)
and builds an EngNotes `course-manifest.json` bundle — OR appends a single PDF file into an
existing `course-manifest.json` file.

Features:
  - Directory mode (`--input-dir`):
      * One Section per Week (sorted chronologically: Week 01, Week 02, ...)
      * One Page ("notebook") per PDF inside that Week's subsection
  - Single-PDF Append mode (`--append-pdf` + `--manifest`):
      * Parses a single PDF (auto-detecting Week/Day from filename or using `--section` / `--title`)
      * Merges it cleanly into the matching Week section (or creates the section if new)
      * Replaces an existing notebook with the same title if `--replace` is set, or appends it
  - Maximum cross-compatibility per slide:
      * Vector drawings / freehand paths -> Editable `strokes` on the slide canvas
      * Embedded raster images -> `image` cards positioned at their original coordinates
      * Text blocks (with bold/italic formatting) -> `markdown` cards positioned at their original coordinates
      * Optional fallback background rasterization (`--fallback-bg`)

Requirements:
  pip install pymupdf

Usage:
  # 1. Build a manifest from a directory of WeekXX_Day.pdf files:
  python3 pdf_weeks_to_engnotes_course_manifest_migrator.py \
    --input-dir "./Lecture_PDFs" \
    --out "./course-manifest.json" \
    --course-id "ME-377" \
    --course-title "ME 377 — Course Notes"

  # 2. Append a single PDF into an existing course-manifest.json:
  python3 pdf_weeks_to_engnotes_course_manifest_migrator.py \
    --append-pdf "./Lecture_PDFs/Week04_Friday.pdf" \
    --manifest "./course-manifest.json"

  # 3. Append a single PDF with custom section/title (and overwrite if already present):
  python3 pdf_weeks_to_engnotes_course_manifest_migrator.py \
    --append-pdf "./Guest_Lecture.pdf" \
    --manifest "./course-manifest.json" \
    --section "Week 04" \
    --title "Week 04 — Guest Lecture" \
    --replace
"""

import argparse
import base64
import json
import math
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import fitz  # PyMuPDF
except ImportError as exc:
    raise SystemExit(
        "PyMuPDF is required to inspect PDF text, raster images, and vector paths.\n"
        "Install it with: pip install pymupdf"
    ) from exc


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
# Filename Parsing & Week/Day Sorting
# ---------------------------------------------------------------------------
def parse_week_day_filename(pdf_path: Path) -> Tuple[int, str, int, str]:
    """
    Parses filenames matching `WeekXX_Day.pdf` (case-insensitive, supports separators
    like `_`, `-`, or space, e.g., `Week01_Monday.pdf`, `Week 2 - Wed.pdf`).

    Returns:
      (week_num, week_label, day_sort_key, notebook_title)
    """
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

    # Fallback if a PDF doesn't follow WeekXX_Day naming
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
    """
    Computes uniform scale and centered (offset_x, offset_y) to fit a PDF page
    cleanly onto an EngNotes slide canvas.
    """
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
# Vector Paths -> Editable EngNotes Strokes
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

        # Skip full-page white background boxes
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
    fallback_bg: bool = False
) -> Dict[str, Any]:
    slide_w, slide_h = PAGE_DIMS["a4" if fmt == "a4" else "16:9"]
    pdf_w, pdf_h = page.rect.width, page.rect.height
    scale, ox, oy = compute_pdf_to_slide_transform(pdf_w, pdf_h, slide_w, slide_h, margin=24.0)

    strokes, _ = extract_editable_strokes_from_pdf_page(page, scale, ox, oy)
    image_cards = extract_image_cards_from_pdf_page(
        doc, page, page_id, slide_num, scale, ox, oy, slide_w, slide_h
    )
    md_cards = extract_markdown_cards_from_pdf_page(
        page, page_id, slide_num, scale, ox, oy, slide_w, slide_h
    )

    cards: List[Dict[str, Any]] = []
    if fallback_bg and not image_cards:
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
    now_ms: Optional[int] = None
) -> Tuple[Dict[str, Any], int]:
    """
    Converts an entire PDF file into an EngNotes Page ("notebook") object and returns
    (page_obj, total_strokes_count).
    """
    if now_ms is None:
        now_ms = int(time.time() * 1000)

    slides: List[Dict[str, Any]] = []
    nb_strokes = 0

    with fitz.open(pdf_path) as doc:
        for page_zero_idx in range(len(doc)):
            slide_num = page_zero_idx + 1
            slide_obj = convert_pdf_page_to_slide(
                doc=doc,
                page=doc[page_zero_idx],
                page_id=pg_id,
                slide_num=slide_num,
                fmt=fmt,
                fallback_bg=fallback_bg
            )
            slides.append(slide_obj)
            nb_strokes += len(slide_obj["strokes"])

    if not slides:
        slides.append({
            "id": f"{pg_id}-s1",
            "format": fmt,
            "grid": "dots",
            "cards": [],
            "strokes": []
        })

    page_obj = {
        "id": pg_id,
        "title": notebook_title,
        "published": True,
        "format": fmt,
        "updatedAt": now_ms,
        "slides": slides
    }
    return page_obj, nb_strokes


# ---------------------------------------------------------------------------
# Directory Crawler -> Full Manifest Builder
# ---------------------------------------------------------------------------
def build_manifest_from_pdf_directory(
    input_dir: Path,
    course_id: str,
    course_title: str,
    fmt: str = "16:9",
    recursive: bool = False,
    fallback_bg: bool = False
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

    weeks_map: Dict[Tuple[int, str], List[Tuple[int, str, Path]]] = {}
    for pdf_path in pdf_files:
        week_num, week_label, day_sort, notebook_title = parse_week_day_filename(pdf_path)
        weeks_map.setdefault((week_num, week_label), []).append((day_sort, notebook_title, pdf_path))

    now_ms = int(time.time() * 1000)
    sections: List[Dict[str, Any]] = []
    total_notebooks = 0
    total_slides = 0
    total_strokes = 0

    for s_idx, ((week_num, week_label), items) in enumerate(sorted(weeks_map.items()), start=1):
        sec_id = f"sec-week-{week_num:02d}" if week_num != 999 else f"sec-other-{s_idx}"
        items.sort(key=lambda t: (t[0], t[2].name.lower()))

        pages: List[Dict[str, Any]] = []
        for p_idx, (_, notebook_title, pdf_path) in enumerate(items, start=1):
            pg_id = f"pg-w{week_num:02d}-{p_idx}"
            page_obj, nb_strokes = convert_pdf_to_engnotes_page(
                pdf_path=pdf_path,
                pg_id=pg_id,
                notebook_title=notebook_title,
                fmt=fmt,
                fallback_bg=fallback_bg,
                now_ms=now_ms
            )
            pages.append(page_obj)
            total_notebooks += 1
            total_slides += len(page_obj["slides"])
            total_strokes += nb_strokes
            print(
                f"  [OK] {week_label} / {notebook_title} ({pdf_path.name}) "
                f"-> {len(page_obj['slides'])} slides, {nb_strokes} editable strokes"
            )

        sections.append({
            "id": sec_id,
            "title": week_label,
            "color": SECTION_COLORS[(s_idx - 1) % len(SECTION_COLORS)],
            "expanded": (s_idx == 1),
            "subsections": [
                {
                    "id": f"{sec_id}-sub-notebooks",
                    "title": "Notebooks",
                    "expanded": True,
                    "pages": pages
                }
            ]
        })

    print(
        f"\nMigrated {len(sections)} weekly sections, {total_notebooks} PDF notebooks, "
        f"{total_slides} slides, and {total_strokes} editable strokes."
    )

    return {
        "courseId": course_id,
        "courseTitle": course_title,
        "exportedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "iframePresets": DEFAULT_IFRAME_PRESETS,
        "sections": sections
    }


# ---------------------------------------------------------------------------
# Single-PDF Append into Existing Course Manifest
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
    # Extract day part after em-dash/hyphen/underscore if present (e.g., "Week 04 — Friday")
    m = re.search(r"(?:—|-|_)\s*([A-Za-z]+)\s*$", title)
    if m:
        day_token = m.group(1).lower()
        if day_token in DAY_ORDER:
            return (DAY_ORDER[day_token], title.lower())
    return (50 + fallback_idx, title.lower())


def append_single_pdf_to_manifest(
    manifest: Dict[str, Any],
    pdf_path: Path,
    fmt: str = "16:9",
    fallback_bg: bool = False,
    section_override: Optional[str] = None,
    title_override: Optional[str] = None,
    replace_existing: bool = False
) -> Dict[str, Any]:
    """
    Parses a single PDF file and appends (or replaces) it inside an existing EngNotes
    `course-manifest.json` structure:
      - Automatically infers Week section & notebook title from `WeekXX_Day.pdf`, or
        uses `--section` / `--title` overrides if supplied.
      - Finds the matching Section (by exact/case-insensitive title or matching Week number),
        or creates a new Section in chronological order.
      - Ensures collision-free page/slide/card IDs across the entire manifest.
    """
    week_num, inferred_week_label, _, inferred_nb_title = parse_week_day_filename(pdf_path)

    target_section_title = section_override.strip() if section_override else inferred_week_label
    target_notebook_title = title_override.strip() if title_override else inferred_nb_title

    override_wk = parse_week_number_from_label(target_section_title)
    if override_wk is not None:
        week_num = override_wk

    sections: List[Dict[str, Any]] = manifest.setdefault("sections", [])

    # Locate matching section (by title or by Week XX number)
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
        # Keep sections sorted chronologically by Week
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

    # Collect all existing page IDs across the manifest to guarantee unique IDs
    all_page_ids = {
        pg.get("id")
        for sec in manifest.get("sections", [])
        for sub in sec.get("subsections", [])
        for pg in sub.get("pages", [])
    }

    # Check if a page with the same notebook title already exists in this subsection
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
    new_page_obj, nb_strokes = convert_pdf_to_engnotes_page(
        pdf_path=pdf_path,
        pg_id=pg_id,
        notebook_title=target_notebook_title,
        fmt=fmt,
        fallback_bg=fallback_bg,
        now_ms=now_ms
    )

    action_verb = "Appended"
    if existing_idx is not None and replace_existing:
        pages_list[existing_idx] = new_page_obj
        action_verb = "Replaced"
    else:
        pages_list.append(new_page_obj)
        # Keep days within the week ordered Mon -> Sun
        indexed_pages = list(enumerate(pages_list))
        indexed_pages.sort(key=lambda pair: _page_day_sort_key(pair[1], pair[0]))
        target_sub["pages"] = [pair[1] for pair in indexed_pages]

    manifest["exportedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    print(
        f"  [OK] {action_verb}: [{target_sec['title']}] / {target_notebook_title} "
        f"({pdf_path.name}) -> {len(new_page_obj['slides'])} slides, {nb_strokes} editable strokes"
    )
    return manifest


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------
def main() -> None:
    parser = argparse.ArgumentParser(
        description="Build an EngNotes course-manifest.json from a directory of WeekXX_Day.pdf files, "
                    "or append a single PDF into an existing course-manifest.json."
    )

    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument(
        "--input-dir",
        help="Directory containing PDFs named like Week01_Monday.pdf (builds a new manifest)"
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

        manifest = build_manifest_from_pdf_directory(
            input_dir=in_dir,
            course_id=args.course_id,
            course_title=args.course_title,
            fmt=args.format,
            recursive=args.recursive,
            fallback_bg=args.fallback_bg
        )
        out_path = Path(args.out or "course-manifest.json").resolve()
        out_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
        size_mb = out_path.stat().st_size / (1024 * 1024)
        print(f"Wrote {out_path} ({size_mb:.2f} MB)")

    elif args.append_pdf:
        pdf_path = Path(args.append_pdf).resolve()
        if not pdf_path.is_file():
            raise FileNotFoundError(f"PDF file not found: {pdf_path}")

        if not args.manifest:
            raise ValueError("--manifest <path/to/course-manifest.json> is required when using --append-pdf.")

        manifest_path = Path(args.manifest).resolve()
        if not manifest_path.is_file():
            raise FileNotFoundError(f"Existing manifest not found: {manifest_path}")

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest = append_single_pdf_to_manifest(
            manifest=manifest,
            pdf_path=pdf_path,
            fmt=args.format,
            fallback_bg=args.fallback_bg,
            section_override=args.section,
            title_override=args.title,
            replace_existing=args.replace
        )

        out_path = Path(args.out).resolve() if args.out else manifest_path
        out_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
        size_mb = out_path.stat().st_size / (1024 * 1024)
        print(f"Updated {out_path} ({size_mb:.2f} MB)")


if __name__ == "__main__":
    main()
