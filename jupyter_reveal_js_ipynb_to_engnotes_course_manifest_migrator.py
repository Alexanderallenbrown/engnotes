#!/usr/bin/env python3
"""
migrate_ipynb_to_engnotes.py
Converts a directory of Jupyter Notebook Reveal.js/RISE slide decks
(e.g., Week01_Monday.ipynb .. Week14_Friday.ipynb + figures/)
into an EngNotes V4.4 `course-manifest.json` bundle.

Usage:
    python3 migrate_ipynb_to_engnotes.py --slides-dir ./slides --out course-manifest.json \
        --course-id "ME377-Fall2026" \
        --course-title "ME 377 — Robotics & Autonomous Systems"
"""

import argparse
import base64
import json
import mimetypes
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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


def join_source(src: Any) -> str:
    if isinstance(src, list):
        return "".join(src)
    return str(src or "")


def encode_file_to_data_url(file_path: Path) -> Optional[str]:
    if not file_path.exists() or not file_path.is_file():
        return None
    mime, _ = mimetypes.guess_type(str(file_path))
    if not mime:
        mime = "image/png"
    raw = file_path.read_bytes()
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{b64}"


def resolve_markdown_images(
    md_text: str,
    slides_dir: Path,
    attachments: Dict[str, Any],
    inline_local_images: bool = True,
    public_figures_prefix: str = "./slides/figures/"
) -> Tuple[str, List[Dict[str, str]]]:
    """
    Rewrites or extracts Markdown/HTML image references:
      - attachment:foo.png -> data:image/...;base64,...
      - figures/foo.png -> embedded data URL (if inline_local_images=True)
                         or rewritten to public_figures_prefix + filename.
    Also extracts standalone images so they can become native borderless EngNotes image cards.
    """
    extracted_images: List[Dict[str, str]] = []

    def replace_md_img(match: re.Match) -> str:
        alt_text = match.group(1) or "Figure"
        raw_src = (match.group(2) or "").strip().split()[0]

        # 1. Handle Jupyter cell attachments: ![alt](attachment:name.png)
        if raw_src.startswith("attachment:"):
            att_key = raw_src[len("attachment:"):]
            att_obj = attachments.get(att_key)
            if isinstance(att_obj, dict):
                for mime, b64_data in att_obj.items():
                    if mime.startswith("image/"):
                        b64_clean = "".join(b64_data) if isinstance(b64_data, list) else str(b64_data)
                        data_url = f"data:{mime};base64,{b64_clean}"
                        extracted_images.append({"title": alt_text, "src": data_url})
                        return ""  # Promote to native EngNotes image card

        # 2. Handle relative local paths like figures/RomiFrame.jpg or ./figures/stereo.png
        if not raw_src.startswith(("http://", "https://", "data:")):
            clean_rel = raw_src.lstrip("./")
            candidate = (slides_dir / clean_rel).resolve()
            if not candidate.exists():
                candidate = (slides_dir / "figures" / Path(clean_rel).name).resolve()

            if candidate.exists() and candidate.is_file():
                if inline_local_images:
                    data_url = encode_file_to_data_url(candidate)
                    if data_url:
                        extracted_images.append({"title": alt_text or candidate.name, "src": data_url})
                        return ""
                else:
                    hosted_url = public_figures_prefix.rstrip("/") + "/" + candidate.name
                    extracted_images.append({"title": alt_text or candidate.name, "src": hosted_url})
                    return ""

        # 3. External HTTPS image URL
        if raw_src.startswith(("http://", "https://")):
            extracted_images.append({"title": alt_text, "src": raw_src})
            return ""

        return match.group(0)

    cleaned_md = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", replace_md_img, md_text)

    # Also catch raw HTML <img src="..."> tags
    def replace_html_img(match: re.Match) -> str:
        raw_src = match.group(1).strip()
        if raw_src.startswith("attachment:"):
            att_key = raw_src[len("attachment:"):]
            att_obj = attachments.get(att_key, {})
            for mime, b64_data in att_obj.items():
                if mime.startswith("image/"):
                    b64_clean = "".join(b64_data) if isinstance(b64_data, list) else str(b64_data)
                    extracted_images.append({"title": att_key, "src": f"data:{mime};base64,{b64_clean}"})
                    return ""
        elif not raw_src.startswith(("http://", "https://", "data:")):
            clean_rel = raw_src.lstrip("./")
            candidate = (slides_dir / clean_rel).resolve()
            if not candidate.exists():
                candidate = (slides_dir / "figures" / Path(clean_rel).name).resolve()
            if candidate.exists():
                if inline_local_images:
                    data_url = encode_file_to_data_url(candidate)
                    if data_url:
                        extracted_images.append({"title": candidate.name, "src": data_url})
                        return ""
                else:
                    extracted_images.append({
                        "title": candidate.name,
                        "src": public_figures_prefix.rstrip("/") + "/" + candidate.name
                    })
                    return ""
        elif raw_src.startswith(("http://", "https://")):
            extracted_images.append({"title": "Figure", "src": raw_src})
            return ""
        return match.group(0)

    cleaned_md = re.sub(r'<img[^>]+src=["\']([^"\']+)["\'][^>]*>', replace_html_img, cleaned_md, flags=re.IGNORECASE)
    return cleaned_md.strip(), extracted_images


def extract_heading_title(md_text: str, fallback: str) -> str:
    for line in md_text.splitlines():
        s = line.strip()
        if s.startswith("#"):
            return re.sub(r"^#+\s*", "", s).strip() or fallback
    return fallback


def extract_code_output_png(cell: Dict[str, Any]) -> Optional[str]:
    for out in cell.get("outputs", []):
        data = out.get("data", {})
        if isinstance(data, dict):
            if "image/png" in data:
                b64 = join_source(data["image/png"]).strip()
                return f"data:image/png;base64,{b64}"
            if "image/jpeg" in data:
                b64 = join_source(data["image/jpeg"]).strip()
                return f"data:image/jpeg;base64,{b64}"
    return None


def extract_special_embed_from_code(cell: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Detects Jupyter cells that embed interactive web content or videos instead of
    regular source code:
      1. IPython.display.YouTubeVideo('VIDEO_ID', ...) -> https://www.youtube.com/embed/VIDEO_ID
      2. %%html magic (or HTML("...")) containing <iframe src="..."> -> direct EngNotes iframe card
      3. Executed text/html cell outputs containing a YouTube or web <iframe>
    """
    src = join_source(cell.get("source", "")).strip()

    # 1. Check for YouTubeVideo('id') / YouTubeVideo(id='id')
    yt_match = re.search(
        r"""YouTubeVideo\s*\(\s*(?:id\s*=\s*)?['"]([A-Za-z0-9_-]{6,})['"]""",
        src
    )
    if yt_match:
        vid_id = yt_match.group(1)
        start_match = re.search(r"""start\s*=\s*(\d+)""", src)
        start_query = f"?start={start_match.group(1)}" if start_match else ""
        return {
            "title": f"YouTube Video ({vid_id})",
            "url": f"https://www.youtube.com/embed/{vid_id}{start_query}",
            "virtualWidth": 1280
        }

    # 2. Check for %%html cell magic or HTML('''...''') with an <iframe> tag
    is_html_magic = bool(re.match(r"^%%html\b", src, flags=re.IGNORECASE))
    if is_html_magic or "HTML(" in src or "<iframe" in src.lower():
        iframe_src_match = re.search(
            r"""<iframe[^>]+src\s*=\s*['"]([^'"]+)['"]""",
            src,
            flags=re.IGNORECASE
        )
        if iframe_src_match:
            embed_url = iframe_src_match.group(1).strip()
            if embed_url.startswith("//"):
                embed_url = "https:" + embed_url
            title_match = re.search(
                r"""<iframe[^>]+title\s*=\s*['"]([^'"]+)['"]""",
                src,
                flags=re.IGNORECASE
            )
            title = title_match.group(1).strip() if title_match else (
                "YouTube Video" if "youtube.com" in embed_url or "youtu.be" in embed_url else "Interactive Web Embed"
            )
            return {
                "title": title,
                "url": embed_url,
                "virtualWidth": 1280
            }

    # 3. Fallback: inspect cell's saved text/html outputs for an <iframe>
    for out in cell.get("outputs", []):
        data = out.get("data", {})
        if isinstance(data, dict) and "text/html" in data:
            html_out = join_source(data["text/html"])
            iframe_out_match = re.search(
                r"""<iframe[^>]+src\s*=\s*['"]([^'"]+)['"]""",
                html_out,
                flags=re.IGNORECASE
            )
            if iframe_out_match:
                embed_url = iframe_out_match.group(1).strip()
                if embed_url.startswith("//"):
                    embed_url = "https:" + embed_url
                title = (
                    "YouTube Video" if "youtube.com" in embed_url or "youtu.be" in embed_url else "Interactive Web Embed"
                )
                return {
                    "title": title,
                    "url": embed_url,
                    "virtualWidth": 1280
                }

    return None


def detect_notebook_language(nb_json: Dict[str, Any]) -> str:
    lang = (
        nb_json.get("metadata", {})
        .get("kernelspec", {})
        .get("language", "")
        .lower()
    )
    if "matlab" in lang or "octave" in lang:
        return "MATLAB"
    if "cpp" in lang or "c++" in lang:
        return "C++"
    return "Python"


def convert_notebook_to_slides(
    ipynb_path: Path,
    page_id: str,
    slides_dir: Path,
    inline_local_images: bool = True,
    public_figures_prefix: str = "./slides/figures/"
) -> List[Dict[str, Any]]:
    nb = json.loads(ipynb_path.read_text(encoding="utf-8"))
    default_lang = detect_notebook_language(nb)
    cells = nb.get("cells", [])

    # Group cells into RISE/Reveal slide buckets
    slide_buckets: List[List[Dict[str, Any]]] = []
    current_bucket: List[Dict[str, Any]] = []

    for cell in cells:
        meta = cell.get("metadata", {})
        slide_type = (meta.get("slideshow", {}) or {}).get("slide_type", "")

        if slide_type in ("skip", "notes"):
            continue

        # 'slide' or 'subslide' starts a new EngNotes slide; '-' / 'fragment' / '' stays on current slide
        if slide_type in ("slide", "subslide") and current_bucket:
            slide_buckets.append(current_bucket)
            current_bucket = [cell]
        else:
            current_bucket.append(cell)

    if current_bucket:
        slide_buckets.append(current_bucket)

    if not slide_buckets:
        return [{
            "id": f"{page_id}-s1",
            "format": "16:9",
            "grid": "dots",
            "cards": [],
            "strokes": []
        }]

    engnotes_slides: List[Dict[str, Any]] = []

    for s_idx, bucket in enumerate(slide_buckets, start=1):
        slide_id = f"{page_id}-s{s_idx}"
        cards: List[Dict[str, Any]] = []

        md_chunks: List[str] = []
        image_items: List[Dict[str, str]] = []
        code_items: List[Dict[str, Any]] = []
        iframe_items: List[Dict[str, Any]] = []

        for cell in bucket:
            ctype = cell.get("cell_type")
            src = join_source(cell.get("source", "")).strip()
            if not src:
                continue

            if ctype == "markdown":
                cleaned_md, imgs = resolve_markdown_images(
                    src,
                    slides_dir=slides_dir,
                    attachments=cell.get("attachments", {}) or {},
                    inline_local_images=inline_local_images,
                    public_figures_prefix=public_figures_prefix
                )
                if cleaned_md:
                    md_chunks.append(cleaned_md)
                image_items.extend(imgs)

            elif ctype == "code":
                special_embed = extract_special_embed_from_code(cell)
                if special_embed:
                    iframe_items.append(special_embed)
                else:
                    out_png = extract_code_output_png(cell)
                    code_items.append({
                        "code": src,
                        "language": default_lang,
                        "outputImage": out_png
                    })

        combined_md = "\n\n".join(md_chunks).strip()
        has_md = bool(combined_md)
        has_visuals = bool(image_items or code_items or iframe_items)

        # Smart 1280x720 Layout Engine:
        # - Text-only slide -> wide centered Markdown + MathJax card
        # - Text + Visuals (Images/Code/Iframes) -> two-column layout (Markdown left, Visuals right)
        # - Visuals only -> centered/full-slide visual layout
        if has_md and not has_visuals:
            line_count = max(6, len(combined_md.splitlines()))
            est_h = min(610, max(240, 120 + line_count * 26))
            cards.append({
                "id": f"{slide_id}-md",
                "type": "markdown",
                "title": extract_heading_title(combined_md, f"Slide {s_idx}"),
                "content": combined_md,
                "x": 70,
                "y": 56,
                "w": 1140,
                "h": est_h
            })

        elif has_md and has_visuals:
            cards.append({
                "id": f"{slide_id}-md",
                "type": "markdown",
                "title": extract_heading_title(combined_md, f"Slide {s_idx}"),
                "content": combined_md,
                "x": 48,
                "y": 54,
                "w": 550,
                "h": 616
            })

            right_items_count = len(image_items) + len(code_items) + len(iframe_items)
            slot_h = max(210, int((616 - (right_items_count - 1) * 16) / max(1, right_items_count)))
            curr_y = 54

            for if_idx, if_item in enumerate(iframe_items):
                cards.append({
                    "id": f"{slide_id}-iframe-{if_idx + 1}",
                    "type": "iframe",
                    "title": if_item["title"],
                    "url": if_item["url"],
                    "virtualWidth": if_item.get("virtualWidth", 1280),
                    "interactive": True,
                    "x": 622,
                    "y": curr_y,
                    "w": 610,
                    "h": max(340, slot_h)
                })
                curr_y += max(340, slot_h) + 16

            for img_idx, img in enumerate(image_items):
                cards.append({
                    "id": f"{slide_id}-img-{img_idx + 1}",
                    "type": "image",
                    "title": img["title"] or f"Figure {img_idx + 1}",
                    "src": img["src"],
                    "x": 622,
                    "y": curr_y,
                    "w": 610,
                    "h": min(440, slot_h)
                })
                curr_y += min(440, slot_h) + 16

            for c_idx, c_item in enumerate(code_items):
                cards.append({
                    "id": f"{slide_id}-code-{c_idx + 1}",
                    "type": "code",
                    "title": f"Code Block {c_idx + 1}" if len(code_items) > 1 else "Code Block",
                    "language": c_item["language"],
                    "code": c_item["code"],
                    "outputImage": c_item["outputImage"],
                    "x": 622,
                    "y": curr_y,
                    "w": 610,
                    "h": max(240, slot_h)
                })
                curr_y += max(240, slot_h) + 16

        else:
            # Visual-only slide (iframes, figures, and/or code blocks)
            total_items = len(image_items) + len(code_items) + len(iframe_items)
            curr_y = 54
            each_h = max(240, int((616 - max(0, total_items - 1) * 18) / max(1, total_items)))

            for if_idx, if_item in enumerate(iframe_items):
                cards.append({
                    "id": f"{slide_id}-iframe-{if_idx + 1}",
                    "type": "iframe",
                    "title": if_item["title"],
                    "url": if_item["url"],
                    "virtualWidth": if_item.get("virtualWidth", 1280),
                    "interactive": True,
                    "x": 110,
                    "y": curr_y,
                    "w": 1060,
                    "h": max(480, each_h)
                })
                curr_y += max(480, each_h) + 18

            for img_idx, img in enumerate(image_items):
                cards.append({
                    "id": f"{slide_id}-img-{img_idx + 1}",
                    "type": "image",
                    "title": img["title"] or f"Figure {img_idx + 1}",
                    "src": img["src"],
                    "x": 240,
                    "y": curr_y,
                    "w": 800,
                    "h": min(520, each_h)
                })
                curr_y += min(520, each_h) + 18

            for c_idx, c_item in enumerate(code_items):
                cards.append({
                    "id": f"{slide_id}-code-{c_idx + 1}",
                    "type": "code",
                    "title": f"Code Block {c_idx + 1}" if len(code_items) > 1 else "Code Block",
                    "language": c_item["language"],
                    "code": c_item["code"],
                    "outputImage": c_item["outputImage"],
                    "x": 160,
                    "y": curr_y,
                    "w": 960,
                    "h": max(280, each_h)
                })
                curr_y += max(280, each_h) + 18

        engnotes_slides.append({
            "id": slide_id,
            "format": "16:9",
            "grid": "dots",
            "cards": cards,
            "strokes": []
        })

    return engnotes_slides


def build_engnotes_manifest(
    slides_dir: Path,
    course_id: str,
    course_title: str,
    inline_local_images: bool = True,
    public_figures_prefix: str = "./slides/figures/"
) -> Dict[str, Any]:
    # Discover all WeekXX_Day.ipynb files outside .ipynb_checkpoints
    week_day_map: Dict[Tuple[int, str], Path] = {}
    max_week = 15

    for p in sorted(slides_dir.glob("Week*_*.ipynb")):
        if ".ipynb_checkpoints" in p.parts:
            continue
        m = re.match(r"^Week(\d+)_(Monday|Wednesday|Friday)$", p.stem, flags=re.IGNORECASE)
        if m:
            wk = int(m.group(1))
            day = m.group(2).capitalize()
            week_day_map[(wk, day)] = p
            max_week = max(max_week, wk)

    now_ms = int(time.time() * 1000)

    sections: List[Dict[str, Any]] = [
        {
            "id": "sec-course-info",
            "title": "Course Info & Syllabus",
            "color": "#800000",
            "expanded": False,
            "subsections": [
                {
                    "id": "sub-syllabus",
                    "title": "General Information",
                    "expanded": True,
                    "pages": [
                        {
                            "id": "page-syllabus",
                            "title": "Syllabus & Policies",
                            "published": True,
                            "format": "a4",
                            "updatedAt": now_ms,
                            "slides": [
                                {
                                    "id": "page-syllabus-s1",
                                    "format": "a4",
                                    "grid": "dots",
                                    "cards": [],
                                    "strokes": []
                                }
                            ]
                        }
                    ]
                }
            ]
        }
    ]

    day_slug_map = {"Monday": "mon", "Wednesday": "wed", "Friday": "fri"}
    converted_files = 0
    total_slides_created = 0

    for w in range(1, max_week + 1):
        lecture_pages: List[Dict[str, Any]] = []

        for day_name in ("Monday", "Wednesday", "Friday"):
            slug = day_slug_map[day_name]
            page_id = f"page-w{w}-{slug}"
            ipynb_file = week_day_map.get((w, day_name))

            if ipynb_file and ipynb_file.exists():
                slides = convert_notebook_to_slides(
                    ipynb_file,
                    page_id=page_id,
                    slides_dir=slides_dir,
                    inline_local_images=inline_local_images,
                    public_figures_prefix=public_figures_prefix
                )
                converted_files += 1
                total_slides_created += len(slides)
                print(f"  [OK] {ipynb_file.name:24s} -> Week {w:02d} / {day_name:9s} ({len(slides)} slides)")
            else:
                slides = [{
                    "id": f"{page_id}-s1",
                    "format": "16:9",
                    "grid": "dots",
                    "cards": [],
                    "strokes": []
                }]

            lecture_pages.append({
                "id": page_id,
                "title": day_name,
                "published": True,
                "format": "16:9",
                "updatedAt": now_ms,
                "slides": slides
            })

        sections.append({
            "id": f"sec-week-{w}",
            "title": f"Week {w}",
            "color": SECTION_COLORS[(w - 1) % len(SECTION_COLORS)],
            "expanded": (w == 1),
            "subsections": [
                {
                    "id": f"sub-w{w}-lec",
                    "title": "Lectures",
                    "expanded": True,
                    "pages": lecture_pages
                },
                {
                    "id": f"sub-w{w}-asgn",
                    "title": "Assignments",
                    "expanded": True,
                    "pages": [
                        {
                            "id": f"page-w{w}-asgn1",
                            "title": f"Week {w} Assignment",
                            "published": True,
                            "format": "a4",
                            "updatedAt": now_ms,
                            "slides": [
                                {
                                    "id": f"page-w{w}-asgn1-s1",
                                    "format": "a4",
                                    "grid": "dots",
                                    "cards": [],
                                    "strokes": []
                                }
                            ]
                        }
                    ]
                }
            ]
        })

    print(f"\nConverted {converted_files} notebooks into {total_slides_created} EngNotes slides.")

    return {
        "courseId": course_id,
        "courseTitle": course_title,
        "exportedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "iframePresets": DEFAULT_IFRAME_PRESETS,
        "sections": sections
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate Jupyter RISE .ipynb slides to EngNotes course-manifest.json")
    parser.add_argument("--slides-dir", type=str, default="./slides", help="Path to slides/ folder containing WeekXX_Day.ipynb")
    parser.add_argument("--out", type=str, default="course-manifest.json", help="Output JSON manifest path")
    parser.add_argument("--course-id", type=str, default="ENGR101-15week-semester-template", help="EngNotes courseId")
    parser.add_argument("--course-title", type=str, default="ENGR 101 — Engineering Mechanics & Analysis", help="Course title")
    parser.add_argument(
        "--link-figures-url",
        type=str,
        default="",
        help="Optional: keep figures external at this URL prefix (e.g. './slides/figures/') instead of embedding base64 data URLs"
    )
    args = parser.parse_args()

    slides_dir = Path(args.slides_dir).resolve()
    if not slides_dir.exists():
        raise FileNotFoundError(f"Slides directory not found: {slides_dir}")

    inline_images = not bool(args.link_figures_url.strip())
    manifest = build_engnotes_manifest(
        slides_dir=slides_dir,
        course_id=args.course_id,
        course_title=args.course_title,
        inline_local_images=inline_images,
        public_figures_prefix=args.link_figures_url.strip() or "./slides/figures/"
    )

    out_path = Path(args.out).resolve()
    out_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    size_mb = out_path.stat().st_size / (1024 * 1024)
    print(f"Wrote {out_path} ({size_mb:.2f} MB)")


if __name__ == "__main__":
    main()