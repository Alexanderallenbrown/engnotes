#!/usr/bin/env python3
"""
jupyter_site_to_engnotes_migrator.py

Crawls a hosted static Jupyter course website (e.g., Jupyter Book, Quarto, MyST, or
nbconvert HTML pages like https://alexanderallenbrown.github.io/ES103_SP26) — OR a local
folder of .ipynb / .html notebooks — and imports each reading as a separate multi-slide
notebook document (`Reading_01`, `Reading_02`, ...) inside a single `"Readings"` section
in an EngNotes `course-manifest.json` bundle.

Card Mapping:
  - Text paragraphs, lists, headings, and MathJax/KaTeX equations ($...$, $$...$$) -> `markdown` cards
  - Code blocks (`pre > code`, Jupyter input cells, or .ipynb code cells) -> `code` cards
  - Images, embedded Matplotlib PNG/SVGs, and figures -> `image` cards
  - Embedded YouTube `<iframe>` elements -> `youtube` video cards
  - Embedded Simulation / interactive web `<iframe>` elements -> `iframe` cards

Operational Features:
  - Places all reading notebooks into ONE `"Readings"` section (or `--section`)
  - Names each notebook document `Reading_XX` from its HTML document filename/number
  - Strips "Table of Contents" navigation/boxes inside each reading page
  - Real-time unbuffered logging (`flush=True`) with per-reading KB / MB payload sizes
  - Atomic checkpoint save after EVERY reading (safe to Ctrl+C anytime)
  - Automatic resume: skips readings already present in `--out` unless `--force` is passed

Usage:
  # 1. Crawl all Reading_XX pages from the course site into one "Readings" section:
  python3 jupyter_site_to_engnotes_migrator.py \
    --url "https://alexanderallenbrown.github.io/ES103_SP26" \
    --out "./course-manifest.json" \
    --course-id "ES-103" \
    --course-title "ES 103 — Course Notes"

  # 2. Force re-import / overwrite existing entries:
  python3 jupyter_site_to_engnotes_migrator.py \
    --url "https://alexanderallenbrown.github.io/ES103_SP26" \
    --out "./course-manifest.json" \
    --force
"""
from engnotes_shard_writer import write_sharded_manifest
import argparse
import base64
import json
import mimetypes
import os
import re
import signal
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, urldefrag, urljoin, urlparse

try:
    import requests
    from bs4 import BeautifulSoup, NavigableString, Tag
except ImportError as exc:
    raise SystemExit(
        "Required packages missing. Install them with:\n"
        "  pip install beautifulsoup4 requests"
    ) from exc


STOP_REQUESTED = False


def _handle_sigint(signum: int, frame: Any) -> None:
    global STOP_REQUESTED
    if not STOP_REQUESTED:
        STOP_REQUESTED = True
        print(
            "\n[!] Ctrl+C detected — finishing current reading & atomic JSON save cleanly before exiting...",
            flush=True
        )
    else:
        print("\n[!] Second Ctrl+C detected — exiting immediately.", flush=True)
        sys.exit(1)


signal.signal(signal.SIGINT, _handle_sigint)


SECTION_COLORS = [
    "#800000", "#1e3a8a", "#065f46", "#991b1b",
    "#a16207", "#4c1d95", "#0f766e", "#7f1d1d"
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


# ---------------------------------------------------------------------------
# Formatting, Natural Sorting, Reading Title Normalization & Atomic Save
# ---------------------------------------------------------------------------
def format_size_kb_mb(num_bytes: int) -> str:
    kb = num_bytes / 1024.0
    mb = num_bytes / (1024.0 * 1024.0)
    if mb >= 1.0:
        return f"{kb:,.1f} KB ({mb:.2f} MB)"
    return f"{kb:,.1f} KB ({mb:.3f} MB)"


def slugify(text: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", text.strip().lower()).strip("-")
    return cleaned or "item"


def natural_sort_key(text: str) -> List[Any]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", text or "")]


def format_reading_notebook_title(url_or_path: str, fallback_title: str = "") -> str:
    """
    Derives the canonical notebook title `Reading_xx` from the HTML/ipynb filename
    (e.g., `reading_01.html` -> `Reading_01`, `reading_2.html` -> `Reading_02`).
    Falls back to a clean title if no reading number is present in the filename.
    """
    parsed_path = urlparse(url_or_path).path if "://" in url_or_path else url_or_path
    stem = Path(parsed_path).stem.strip()

    m = re.search(r"reading[\s_-]*0*(\d+)", stem, flags=re.IGNORECASE)
    if m:
        num = int(m.group(1))
        return f"Reading_{num:02d}"

    m_fb = re.search(r"reading[\s_-]*0*(\d+)", fallback_title, flags=re.IGNORECASE)
    if m_fb:
        num = int(m_fb.group(1))
        return f"Reading_{num:02d}"

    return stem if stem else (fallback_title.strip() or "Reading")


def atomic_write_json(out_path: Path, data: Dict[str, Any]) -> int:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f".{out_path.name}.tmp")
    encoded = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")

    with tmp_path.open("wb") as f:
        f.write(encoded)
        f.flush()
        os.fsync(f.fileno())

    os.replace(tmp_path, out_path)
    return len(encoded)


def load_or_init_manifest(out_path: Path, course_id: str, course_title: str) -> Tuple[Dict[str, Any], Set[str], Set[str]]:
    converted_sources: Set[str] = set()
    converted_titles: Set[str] = set()
    if out_path.is_file():
        print(f"[RESUME] Found existing manifest at: {out_path}", flush=True)
        try:
            manifest = json.loads(out_path.read_text(encoding="utf-8"))
            if manifest.get("sharded"):
                for sec in manifest.get("sections", []):
                    shard_file = out_path.parent / sec.get("shardPath", f"sections/{sec['id']}.json")
                    if shard_file.is_file():
                        shard_data = json.loads(shard_file.read_text(encoding="utf-8"))
                        for sub in sec.get("subsections", []):
                            for pg in sub.get("pages", []):
                                if pg["id"] in shard_data.get("pages", {}):
                                    pg["slides"] = shard_data["pages"][pg["id"]].get("slides", [])
            if isinstance(manifest, dict) and isinstance(manifest.get("sections"), list):
                existing_bytes = out_path.stat().st_size
                for sec in manifest.get("sections", []):
                    for sub in sec.get("subsections", []):
                        for pg in sub.get("pages", []):
                            if pg.get("sourceUrl"):
                                converted_sources.add(str(pg["sourceUrl"]).strip().lower())
                            if pg.get("sourceFile"):
                                converted_sources.add(str(pg["sourceFile"]).strip().lower())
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
            print(f"[WARN] Corrupt existing JSON backed up to {backup} ({exc}). Starting fresh.", flush=True)

    print(f"[INIT] Creating new EngNotes manifest at: {out_path}", flush=True)
    manifest = {
        "courseId": course_id,
        "courseTitle": course_title,
        "exportedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "iframePresets": DEFAULT_IFRAME_PRESETS,
        "sections": []
    }
    return manifest, converted_sources, converted_titles


# ---------------------------------------------------------------------------
# Iframe Classification (YouTube Video Card vs Simulation Iframe Card)
# ---------------------------------------------------------------------------
def extract_youtube_video_id(url: str) -> Optional[str]:
    if not url:
        return None
    parsed = urlparse(url.strip())
    host = (parsed.netloc or "").lower()
    path = (parsed.path or "").strip("/")

    if "youtu.be" in host:
        vid = path.split("/")[0]
        return vid if re.match(r"^[A-Za-z0-9_-]{6,20}$", vid) else None

    if "youtube.com" in host or "youtube-nocookie.com" in host:
        if path.startswith("embed/"):
            vid = path.split("/", 1)[1].split("/")[0]
            return vid if re.match(r"^[A-Za-z0-9_-]{6,20}$", vid) else None
        if path.startswith("v/"):
            vid = path.split("/", 1)[1].split("/")[0]
            return vid if re.match(r"^[A-Za-z0-9_-]{6,20}$", vid) else None
        if path == "watch":
            qs = parse_qs(parsed.query)
            vid = (qs.get("v") or [None])[0]
            return vid if vid and re.match(r"^[A-Za-z0-9_-]{6,20}$", vid) else None

    return None


def _parse_dimension_attr(val: Optional[str]) -> Optional[int]:
    if not val:
        return None
    m = re.match(r"^\s*(\d+)(?:px)?\s*$", str(val), flags=re.IGNORECASE)
    return int(m.group(1)) if m else None


def classify_iframe_element(
    iframe_tag: Tag,
    page_url: Optional[str],
    default_sim_idx: int,
    default_yt_idx: int
) -> Optional[Dict[str, Any]]:
    raw_src = (iframe_tag.get("src") or iframe_tag.get("data-src") or "").strip()
    if not raw_src or raw_src.lower().startswith(("about:blank", "javascript:")):
        return None

    if raw_src.startswith("//"):
        resolved_url = "https:" + raw_src
    elif page_url:
        resolved_url = urljoin(page_url, raw_src)
    else:
        resolved_url = raw_src

    attr_title = (iframe_tag.get("title") or iframe_tag.get("aria-label") or "").strip()
    raw_w = _parse_dimension_attr(iframe_tag.get("width"))
    raw_h = _parse_dimension_attr(iframe_tag.get("height"))

    yt_id = extract_youtube_video_id(resolved_url)
    if yt_id:
        title = attr_title if (attr_title and attr_title.lower() != "youtube video player") else f"Video Lecture {default_yt_idx}"
        return {
            "kind": "youtube",
            "title": title,
            "videoId": yt_id,
            "url": f"https://www.youtube.com/watch?v={yt_id}",
            "embedUrl": f"https://www.youtube.com/embed/{yt_id}",
            "preferredHeight": 405
        }

    virtual_width = raw_w if (raw_w and raw_w >= 640) else 1280
    if raw_h and 220 <= raw_h <= 700:
        pref_h = raw_h
    elif raw_w and raw_h and raw_w > 0:
        pref_h = max(320, min(560, int(round(720 * (raw_h / raw_w)))))
    else:
        pref_h = 460

    if not attr_title:
        parsed = urlparse(resolved_url)
        slug_part = Path(parsed.path.rstrip("/")).name or parsed.netloc
        clean_name = re.sub(r"[-_]+", " ", slug_part).strip().title()
        attr_title = clean_name if clean_name else f"Interactive Simulation {default_sim_idx}"

    preset_id = None
    for preset in DEFAULT_IFRAME_PRESETS:
        if resolved_url.rstrip("/").startswith(preset["url"].rstrip("/")):
            preset_id = preset["id"]
            virtual_width = preset.get("virtualWidth", virtual_width)
            if attr_title.lower() in ("", "iframe", "simulation"):
                attr_title = preset["title"]
            break

    block: Dict[str, Any] = {
        "kind": "iframe",
        "title": attr_title,
        "url": resolved_url,
        "virtualWidth": virtual_width,
        "preferredHeight": pref_h
    }
    if preset_id:
        block["presetId"] = preset_id

    return block


# ---------------------------------------------------------------------------
# Image Fetching & Data-URL Conversion
# ---------------------------------------------------------------------------
def fetch_image_as_data_url(
    src: str,
    base_url: Optional[str],
    local_base_dir: Optional[Path],
    session: Optional[requests.Session],
    img_cache: Dict[str, Optional[str]]
) -> Optional[str]:
    if not src:
        return None
    src = src.strip()
    if src.startswith("data:image/"):
        return src

    resolved_key = urljoin(base_url, src) if base_url else str((local_base_dir / src).resolve()) if local_base_dir else src
    if resolved_key in img_cache:
        return img_cache[resolved_key]

    try:
        if base_url and resolved_key.startswith(("http://", "https://")):
            sess = session or requests.Session()
            resp = sess.get(resolved_key, timeout=20)
            resp.raise_for_status()
            raw_bytes = resp.content
            content_type = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if not content_type.startswith("image/"):
                guessed, _ = mimetypes.guess_type(urlparse(resolved_key).path)
                content_type = guessed or "image/png"
        else:
            img_path = Path(resolved_key)
            if not img_path.is_file() and local_base_dir:
                img_path = (local_base_dir / src.lstrip("/")).resolve()
            if not img_path.is_file():
                img_cache[resolved_key] = None
                return None
            raw_bytes = img_path.read_bytes()
            guessed, _ = mimetypes.guess_type(str(img_path))
            content_type = guessed or "image/png"

        b64 = base64.b64encode(raw_bytes).decode("ascii")
        data_url = f"data:{content_type};base64,{b64}"
        img_cache[resolved_key] = data_url
        return data_url
    except Exception as exc:
        print(f"     [WARN] Could not embed image '{src}': {exc}", flush=True)
        img_cache[resolved_key] = None
        return None


# ---------------------------------------------------------------------------
# HTML / MathJax / KaTeX -> Clean Markdown with Preserved LaTeX
# ---------------------------------------------------------------------------
def _clean_math_tex(tex: str) -> str:
    tex = tex.strip()
    if tex.startswith("$$") and tex.endswith("$$") and len(tex) >= 4:
        tex = tex[2:-2].strip()
    elif tex.startswith("$") and tex.endswith("$") and len(tex) >= 2:
        tex = tex[1:-1].strip()
    elif tex.startswith(r"\[") and tex.endswith(r"\]"):
        tex = tex[2:-2].strip()
    elif tex.startswith(r"\(") and tex.endswith(r"\)"):
        tex = tex[2:-2].strip()
    return tex


def html_node_to_markdown(node: Any) -> str:
    if isinstance(node, NavigableString):
        return str(node)

    if not isinstance(node, Tag):
        return ""

    tag_name = node.name.lower()
    classes = set(node.get("class") or [])

    if tag_name in ("script", "style", "button", "noscript"):
        if tag_name == "script" and "math/tex" in (node.get("type") or "").lower():
            tex = _clean_math_tex(node.get_text())
            is_display = "mode=display" in (node.get("type") or "").lower()
            return f"\n\n$$\n{tex}\n$$\n\n" if is_display else f"${tex}$"
        return ""

    if "headerlink" in classes or "anchor-link" in classes or "copybtn" in classes:
        return ""

    if "katex-display" in classes or "MathJax_Display" in classes or (
        tag_name == "div" and ("math" in classes or "arithmatex" in classes)
    ):
        ann = node.find("annotation", attrs={"encoding": "application/x-tex"})
        if ann:
            return f"\n\n$$\n{_clean_math_tex(ann.get_text())}\n$$\n\n"
        raw_tex = _clean_math_tex(node.get_text())
        return f"\n\n$$\n{raw_tex}\n$$\n\n" if raw_tex else ""

    if "katex" in classes or "MathJax" in classes or (
        tag_name == "span" and ("math" in classes or "arithmatex" in classes)
    ):
        ann = node.find("annotation", attrs={"encoding": "application/x-tex"})
        if ann:
            return f"${_clean_math_tex(ann.get_text())}$"
        raw_tex = _clean_math_tex(node.get_text())
        return f"${raw_tex}$" if raw_tex else ""

    if tag_name in ("h1", "h2", "h3", "h4", "h5", "h6"):
        level = int(tag_name[1])
        inner = "".join(html_node_to_markdown(c) for c in node.children).strip()
        inner = re.sub(r"[¶#]+$", "", inner).strip()
        return f"\n\n{'#' * level} {inner}\n\n" if inner else ""

    if tag_name in ("strong", "b"):
        inner = "".join(html_node_to_markdown(c) for c in node.children).strip()
        return f"**{inner}**" if inner else ""

    if tag_name in ("em", "i"):
        inner = "".join(html_node_to_markdown(c) for c in node.children).strip()
        return f"*{inner}*" if inner else ""

    if tag_name == "code" and (not node.parent or node.parent.name.lower() != "pre"):
        txt = node.get_text()
        return f"`{txt}`" if txt else ""

    if tag_name == "a":
        href = (node.get("href") or "").strip()
        inner = "".join(html_node_to_markdown(c) for c in node.children).strip()
        if not inner:
            return ""
        if href and not href.startswith("#"):
            return f"[{inner}]({href})"
        return inner

    if tag_name == "br":
        return "\n"

    if tag_name == "hr":
        return "\n\n---\n\n"

    if tag_name in ("ul", "ol"):
        lines = []
        idx = 1
        for li in node.find_all("li", recursive=False):
            li_txt = "".join(html_node_to_markdown(c) for c in li.children).strip()
            li_txt = re.sub(r"\n{2,}", "\n  ", li_txt)
            bullet = f"{idx}." if tag_name == "ol" else "-"
            lines.append(f"{bullet} {li_txt}")
            idx += 1
        return "\n\n" + "\n".join(lines) + "\n\n" if lines else ""

    if tag_name == "blockquote" or "admonition" in classes or "callout" in classes:
        inner = "".join(html_node_to_markdown(c) for c in node.children).strip()
        quoted = "\n".join(f"> {line}" for line in inner.splitlines())
        return f"\n\n{quoted}\n\n" if quoted else ""

    if tag_name == "table":
        rows = []
        for tr in node.find_all("tr"):
            cells = [
                re.sub(r"\s+", " ", "".join(html_node_to_markdown(c) for c in cell.children)).strip()
                for cell in tr.find_all(["th", "td"])
            ]
            if cells:
                rows.append(cells)
        if not rows:
            return ""
        col_count = max(len(r) for r in rows)
        norm_rows = [r + [""] * (col_count - len(r)) for r in rows]
        md_lines = [
            "| " + " | ".join(norm_rows[0]) + " |",
            "| " + " | ".join("---" for _ in range(col_count)) + " |"
        ]
        for r in norm_rows[1:]:
            md_lines.append("| " + " | ".join(r) + " |")
        return "\n\n" + "\n".join(md_lines) + "\n\n"

    if tag_name == "p":
        inner = "".join(html_node_to_markdown(c) for c in node.children).strip()
        return f"\n\n{inner}\n\n" if inner else ""

    return "".join(html_node_to_markdown(c) for c in node.children)


def normalize_markdown(md: str) -> str:
    md = md.replace("\r\n", "\n")
    md = re.sub(r"[ \t]+\n", "\n", md)
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md.strip()


def strip_toc_from_soup(root: Tag) -> None:
    """
    Removes embedded Table of Contents elements inside a reading page (Sphinx/Jupyter Book
    `div.contents`, `nav.contents`, `div.toctree-wrapper`, Quarto `#TOC`, and any section
    or heading explicitly titled 'Table of Contents').
    """
    for toc_el in root.select(
        "div.contents, nav.contents, div.toctree-wrapper, #TOC, #table-of-contents, "
        "nav[role='doc-toc'], .bd-toc, .toc-drawer"
    ):
        toc_el.decompose()

    # Also remove any <section> or heading + following list explicitly labeled "Table of Contents"
    for heading in list(root.find_all(["h1", "h2", "h3", "h4", "p", "strong"])):
        h_text = re.sub(r"[¶#:\s]+$", "", heading.get_text(" ", strip=True)).strip().lower()
        if h_text == "table of contents":
            parent_sec = heading.find_parent("section")
            if parent_sec is not None and parent_sec is not root:
                parent_sec.decompose()
                continue
            nxt = heading.find_next_sibling()
            if nxt is not None and nxt.name in ("ul", "ol", "div", "nav"):
                nxt.decompose()
            heading.decompose()


# ---------------------------------------------------------------------------
# Language Detection for Code Cards
# ---------------------------------------------------------------------------
def detect_code_language(tag: Optional[Tag], code_text: str) -> str:
    if tag is not None:
        all_classes = list(tag.get("class") or [])
        for parent in tag.parents:
            if isinstance(parent, Tag):
                all_classes.extend(parent.get("class") or [])
        joined = " ".join(all_classes).lower()
        for lang in ("python", "matlab", "octave", "cpp", "c++", "javascript", "bash", "julia", "r"):
            if f"language-{lang}" in joined or f"highlight-{lang}" in joined or f"sourcecode {lang}" in joined:
                return "cpp" if lang == "c++" else lang

    if re.search(r"\b(import numpy|import matplotlib|def |print\(|np\.|plt\.)", code_text):
        return "python"
    if re.search(r"\b(function\s+\w+\s*=|linspace\(|fprintf\(|end\b)", code_text):
        return "matlab"
    return "python"


# ---------------------------------------------------------------------------
# Notebook Content Block Extraction (HTML & .ipynb)
# ---------------------------------------------------------------------------
def extract_blocks_from_html(
    html_text: str,
    page_url: Optional[str],
    local_dir: Optional[Path],
    session: Optional[requests.Session],
    img_cache: Dict[str, Optional[str]],
    include_outputs: bool = True
) -> Tuple[str, List[Dict[str, Any]]]:
    soup = BeautifulSoup(html_text, "html.parser")

    h1 = soup.find("h1")
    if h1:
        page_title = re.sub(r"[¶#]+$", "", h1.get_text(" ", strip=True)).strip()
    elif soup.title:
        page_title = soup.title.get_text(" ", strip=True).split("—")[0].split("|")[0].strip()
    else:
        page_title = "Course Reading"

    main_root = (
        soup.find("main", id="main-content")
        or soup.find("article", class_="bd-article")
        or soup.find("main", class_="content")
        or soup.find("div", id="notebook-container")
        or soup.find("main")
        or soup.find("article")
        or soup.body
        or soup
    )

    for junk in main_root.select(
        "nav, footer, .prev-next-area, .bd-footer-article, .bd-sidebar-secondary, "
        ".header-article-items, .cell_tag_remove-cell, .tag_remove-cell"
    ):
        junk.decompose()

    # Strip any in-page Table of Contents blocks so they don't clutter the slides
    strip_toc_from_soup(main_root)

    blocks: List[Dict[str, Any]] = []
    md_buffer: List[str] = []
    code_counter = 1
    img_counter = 1
    yt_counter = 1
    sim_counter = 1

    def flush_md_buffer() -> None:
        nonlocal md_buffer
        combined = normalize_markdown("\n\n".join(md_buffer))
        md_buffer = []
        if not combined:
            return
        chunks = re.split(r"(?=\n##\s+)", combined)
        for chunk in chunks:
            chunk = chunk.strip()
            if not chunk:
                continue
            first_line = re.sub(r"^[#*>`\s]+", "", chunk.splitlines()[0]).strip()
            if first_line.lower() == "table of contents":
                continue
            title = (first_line[:46] + "...") if len(first_line) > 49 else (first_line or "Reading Notes")
            blocks.append({
                "kind": "markdown",
                "title": title,
                "content": chunk
            })

    def walk_element(el: Tag) -> None:
        nonlocal code_counter, img_counter, yt_counter, sim_counter
        classes = set(el.get("class") or [])
        tag_name = el.name.lower()

        if tag_name in ("script", "style", "nav", "footer", "header"):
            return

        if "cell_tag_remove-input" in classes or "tag_remove-input" in classes:
            if "cell_input" in classes or "input" in classes:
                return
        if not include_outputs and (
            "cell_output" in classes or "output_wrapper" in classes or "output" in classes
        ):
            return

        # 1. Embedded <iframe> -> YouTube video card OR Simulation iframe card
        if tag_name == "iframe":
            iframe_blk = classify_iframe_element(
                iframe_tag=el,
                page_url=page_url,
                default_sim_idx=sim_counter,
                default_yt_idx=yt_counter
            )
            if iframe_blk:
                flush_md_buffer()
                blocks.append(iframe_blk)
                if iframe_blk["kind"] == "youtube":
                    yt_counter += 1
                else:
                    sim_counter += 1
            return

        # 2. Code block detection (Jupyter cell_input, div.highlight, or <pre>)
        is_code_wrapper = (
            tag_name == "pre"
            or "highlight" in classes
            or "sourceCode" in classes
            or "input_area" in classes
        )
        if is_code_wrapper:
            is_output_box = any(
                "cell_output" in (p.get("class") or []) or "output" in (p.get("class") or [])
                for p in el.parents
                if isinstance(p, Tag)
            )
            code_el = el.find("code") or el
            raw_code = code_el.get_text().strip("\n")
            if raw_code.strip():
                flush_md_buffer()
                if is_output_box:
                    blocks.append({
                        "kind": "code",
                        "title": f"Output {code_counter}",
                        "language": "text",
                        "content": raw_code
                    })
                else:
                    lang = detect_code_language(code_el, raw_code)
                    blocks.append({
                        "kind": "code",
                        "title": f"Code Cell {code_counter} ({lang})",
                        "language": lang,
                        "content": raw_code
                    })
                code_counter += 1
            return

        # 3. Image / Figure detection
        if tag_name == "img":
            src = el.get("src") or el.get("data-src") or ""
            data_url = fetch_image_as_data_url(src, page_url, local_dir, session, img_cache)
            if data_url:
                flush_md_buffer()
                alt = (el.get("alt") or "").strip()
                fig_title = alt[:50] if alt and alt.lower() != "image" else f"Figure {img_counter}"
                blocks.append({
                    "kind": "image",
                    "title": fig_title,
                    "src": data_url
                })
                img_counter += 1
            return

        # 4. Leaf rich-text elements
        is_leaf_prose = (
            tag_name in ("p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "table", "blockquote")
            or "katex-display" in classes
            or "MathJax_Display" in classes
            or "arithmatex" in classes
        )
        if is_leaf_prose:
            for nested_iframe in el.find_all("iframe"):
                walk_element(nested_iframe)
                nested_iframe.decompose()
            for nested_img in el.find_all("img"):
                walk_element(nested_img)
                nested_img.decompose()

            md_piece = html_node_to_markdown(el).strip()
            if md_piece:
                md_buffer.append(md_piece)
            return

        for child in el.children:
            if isinstance(child, Tag):
                walk_element(child)
            elif isinstance(child, NavigableString):
                txt = str(child).strip()
                if txt:
                    md_buffer.append(txt)

    walk_element(main_root)
    flush_md_buffer()
    return page_title, blocks


def extract_blocks_from_ipynb(
    ipynb_path: Path,
    img_cache: Dict[str, Optional[str]],
    include_outputs: bool = True
) -> Tuple[str, List[Dict[str, Any]]]:
    nb = json.loads(ipynb_path.read_text(encoding="utf-8"))
    cells = nb.get("cells", [])
    kernel_lang = (
        nb.get("metadata", {}).get("kernelspec", {}).get("language")
        or nb.get("metadata", {}).get("language_info", {}).get("name")
        or "python"
    )

    page_title = format_reading_notebook_title(str(ipynb_path))
    blocks: List[Dict[str, Any]] = []
    code_counter = 1
    img_counter = 1
    yt_counter = 1
    sim_counter = 1

    for idx, cell in enumerate(cells):
        ctype = cell.get("cell_type")
        src_lines = cell.get("source", [])
        source = "".join(src_lines) if isinstance(src_lines, list) else str(src_lines)
        source = source.strip()

        if ctype == "markdown" and source:
            # Skip Table of Contents markdown cells
            first_clean = re.sub(r"^[#*>`:\s]+", "", source.splitlines()[0]).strip().lower()
            if first_clean == "table of contents":
                continue

            if "<iframe" in source.lower():
                frag = BeautifulSoup(source, "html.parser")
                for ifr in frag.find_all("iframe"):
                    ifr_blk = classify_iframe_element(ifr, None, sim_counter, yt_counter)
                    if ifr_blk:
                        blocks.append(ifr_blk)
                        if ifr_blk["kind"] == "youtube":
                            yt_counter += 1
                        else:
                            sim_counter += 1
                    ifr.decompose()
                remaining_md = str(frag).strip()
                if not remaining_md:
                    continue
                source = remaining_md

            first_line = re.sub(r"^[#*>`\s]+", "", source.splitlines()[0]).strip()
            title = (first_line[:46] + "...") if len(first_line) > 49 else (first_line or "Notes")
            blocks.append({
                "kind": "markdown",
                "title": title,
                "content": source
            })

        elif ctype == "code" and source:
            blocks.append({
                "kind": "code",
                "title": f"Code Cell {code_counter} ({kernel_lang})",
                "language": kernel_lang,
                "content": source
            })
            code_counter += 1

            if include_outputs:
                for out in cell.get("outputs", []):
                    data = out.get("data", {})
                    if "text/html" in data:
                        html_out = "".join(data["text/html"])
                        if "<iframe" in html_out.lower():
                            frag = BeautifulSoup(html_out, "html.parser")
                            for ifr in frag.find_all("iframe"):
                                ifr_blk = classify_iframe_element(ifr, None, sim_counter, yt_counter)
                                if ifr_blk:
                                    blocks.append(ifr_blk)
                                    if ifr_blk["kind"] == "youtube":
                                        yt_counter += 1
                                    else:
                                        sim_counter += 1
                            continue

                    if "image/png" in data:
                        b64 = "".join(data["image/png"]).strip()
                        blocks.append({
                            "kind": "image",
                            "title": f"Figure {img_counter}",
                            "src": f"data:image/png;base64,{b64}"
                        })
                        img_counter += 1
                    elif "image/jpeg" in data:
                        b64 = "".join(data["image/jpeg"]).strip()
                        blocks.append({
                            "kind": "image",
                            "title": f"Figure {img_counter}",
                            "src": f"data:image/jpeg;base64,{b64}"
                        })
                        img_counter += 1
                    elif "text/plain" in data:
                        txt_out = "".join(data["text/plain"]).strip()
                        if txt_out and not txt_out.startswith("<IPython.lib.display.IFrame"):
                            blocks.append({
                                "kind": "code",
                                "title": f"Output {code_counter - 1}",
                                "language": "text",
                                "content": txt_out
                            })
                    elif "text" in out:
                        txt_out = "".join(out["text"]).strip()
                        if txt_out:
                            blocks.append({
                                "kind": "code",
                                "title": f"Output {code_counter - 1}",
                                "language": "text",
                                "content": txt_out
                            })

    return page_title, blocks


# ---------------------------------------------------------------------------
# Readable Slide Layout Engine (Paginates Cards Cleanly Across EngNotes Slides)
# ---------------------------------------------------------------------------
def estimate_card_height(block: Dict[str, Any], card_w: int) -> int:
    kind = block["kind"]
    if kind == "image":
        return 340
    if kind == "youtube":
        return max(300, min(460, int(round(card_w * 9.0 / 16.0))))
    if kind == "iframe":
        return int(block.get("preferredHeight", 460))

    content = block.get("content", "")
    chars_per_line = max(45, int(card_w / 8.5))
    visual_lines = 0
    for raw_line in content.splitlines() or [""]:
        visual_lines += max(1, (len(raw_line) + chars_per_line - 1) // chars_per_line)

    if kind == "code":
        return max(110, min(560, 56 + visual_lines * 20))
    return max(100, min(560, 54 + visual_lines * 22))


def paginate_blocks_into_slides(
    blocks: List[Dict[str, Any]],
    page_id: str,
    fmt: str = "a4"
) -> List[Dict[str, Any]]:
    slide_w, slide_h = PAGE_DIMS["a4" if fmt == "a4" else "16:9"]
    margin_x = 36
    margin_top = 32
    margin_bottom = 32
    gap_y = 18
    card_w = slide_w - 2 * margin_x
    usable_h = slide_h - margin_top - margin_bottom

    slides: List[Dict[str, Any]] = []
    curr_cards: List[Dict[str, Any]] = []
    curr_y = margin_top

    def commit_slide() -> None:
        nonlocal curr_cards, curr_y
        s_num = len(slides) + 1
        slides.append({
            "id": f"{page_id}-s{s_num}",
            "format": fmt,
            "grid": "dots",
            "cards": curr_cards,
            "strokes": []
        })
        curr_cards = []
        curr_y = margin_top

    for idx, blk in enumerate(blocks, start=1):
        est_h = min(usable_h, estimate_card_height(blk, card_w))

        if curr_cards and (curr_y + est_h > slide_h - margin_bottom):
            commit_slide()

        s_num = len(slides) + 1
        kind = blk["kind"]

        if kind == "markdown":
            card: Dict[str, Any] = {
                "id": f"{page_id}-s{s_num}-md-{idx}",
                "type": "markdown",
                "title": blk["title"],
                "content": blk["content"],
                "x": margin_x,
                "y": curr_y,
                "w": card_w,
                "h": est_h
            }
        elif kind == "code":
            card = {
                "id": f"{page_id}-s{s_num}-code-{idx}",
                "type": "code",
                "title": blk["title"],
                "language": blk.get("language", "python"),
                "content": blk["content"],
                "x": margin_x,
                "y": curr_y,
                "w": card_w,
                "h": est_h
            }
        elif kind == "youtube":
            card = {
                "id": f"{page_id}-s{s_num}-yt-{idx}",
                "type": "youtube",
                "title": blk["title"],
                "videoId": blk["videoId"],
                "url": blk["url"],
                "x": margin_x,
                "y": curr_y,
                "w": card_w,
                "h": est_h
            }
        elif kind == "iframe":
            card = {
                "id": f"{page_id}-s{s_num}-sim-{idx}",
                "type": "iframe",
                "title": blk["title"],
                "url": blk["url"],
                "virtualWidth": blk.get("virtualWidth", 1280),
                "x": margin_x,
                "y": curr_y,
                "w": card_w,
                "h": est_h
            }
            if blk.get("presetId"):
                card["presetId"] = blk["presetId"]
        else:  # image
            card = {
                "id": f"{page_id}-s{s_num}-img-{idx}",
                "type": "image",
                "title": blk["title"],
                "src": blk["src"],
                "x": margin_x,
                "y": curr_y,
                "w": card_w,
                "h": est_h
            }

        curr_cards.append(card)
        curr_y += est_h + gap_y

    if curr_cards or not slides:
        commit_slide()

    return slides


# ---------------------------------------------------------------------------
# Course Site Crawler (Collects All Reading_xx Pages into One Section)
# ---------------------------------------------------------------------------
def is_page_candidate(title: str, url_or_path: str, filter_mode: str) -> bool:
    stem = Path(urlparse(url_or_path).path).stem.lower()
    # Always skip landing / index / search pages
    if stem in ("index", "intro", "search", "genindex", "404"):
        return False
    if filter_mode == "all":
        return True
    haystack = f"{title} {url_or_path}".lower()
    return bool(re.search(r"reading[\s_-]*\d+|\breading(s)?\b", haystack))


def discover_site_pages(
    root_url: str,
    session: requests.Session,
    filter_mode: str = "readings",
    target_section: str = "Readings"
) -> List[Dict[str, str]]:
    """
    Fetches the root course page and extracts all Reading_XX HTML links from both
    the sidebar navigation and the main toctree body, assigning every reading
    to `target_section` (default: "Readings") with notebook title `Reading_XX`.
    """
    print(f"[CRAWL] Fetching course index: {root_url}", flush=True)
    resp = session.get(root_url, timeout=25)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    parsed_root = urlparse(root_url)
    root_prefix = parsed_root.path.rstrip("/")

    discovered: List[Dict[str, str]] = []
    seen_urls: Set[str] = set()

    # Search both navigation sidebars AND main content toctree lists
    search_roots = soup.select(
        "nav.bd-links, nav.bd-docs-nav, #quarto-sidebar, .sidebar-menu-container, "
        "div.toctree-wrapper, main, article, nav"
    )
    if not search_roots:
        search_roots = [soup]

    for container in search_roots:
        for el in container.find_all("a", recursive=True):
            href = (el.get("href") or "").strip()
            if not href or href.startswith(("#", "mailto:", "javascript:")):
                continue

            abs_url, _ = urldefrag(urljoin(root_url, href))
            p_url = urlparse(abs_url)

            if p_url.netloc != parsed_root.netloc:
                continue
            if root_prefix and not p_url.path.startswith(root_prefix):
                continue
            if abs_url.rstrip("/") in (root_url.rstrip("/"), f"{root_url.rstrip('/')}/index.html"):
                continue
            if any(
                abs_url.lower().endswith(ext)
                for ext in (".pdf", ".zip", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ipynb", ".py", ".css", ".js")
            ):
                continue
            if any(skip in p_url.path.lower() for skip in ("/genindex", "/search", "/_static/", "/_sources/")):
                continue
            if abs_url in seen_urls:
                continue

            link_text = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
            if is_page_candidate(link_text, abs_url, filter_mode):
                seen_urls.add(abs_url)
                nb_title = format_reading_notebook_title(abs_url, link_text)
                discovered.append({
                    "url": abs_url,
                    "title": nb_title,
                    "section": target_section
                })

    discovered.sort(key=lambda d: natural_sort_key(d["url"]))
    return discovered


# ---------------------------------------------------------------------------
# Manifest Section / Subsection / Page Insertion
# ---------------------------------------------------------------------------
def get_or_create_section(manifest: Dict[str, Any], sec_title: str) -> Dict[str, Any]:
    sections: List[Dict[str, Any]] = manifest.setdefault("sections", [])
    for sec in sections:
        if (sec.get("title") or "").strip().lower() == sec_title.strip().lower():
            return sec

    base_id = f"sec-{slugify(sec_title)}"
    existing_ids = {s.get("id") for s in sections}
    sec_id = base_id
    n = 2
    while sec_id in existing_ids:
        sec_id = f"{base_id}-{n}"
        n += 1

    new_sec = {
        "id": sec_id,
        "title": sec_title,
        "color": SECTION_COLORS[len(sections) % len(SECTION_COLORS)],
        "expanded": True,
        "subsections": [
            {
                "id": f"{sec_id}-sub-pages",
                "title": sec_title,
                "expanded": True,
                "pages": []
            }
        ]
    }
    sections.append(new_sec)
    return new_sec


def get_target_subsection(section: Dict[str, Any], sub_title: str) -> Dict[str, Any]:
    subs = section.setdefault("subsections", [])
    if subs:
        return subs[0]
    new_sub = {
        "id": f"{section.get('id', 'sec')}-sub-pages",
        "title": sub_title,
        "expanded": True,
        "pages": []
    }
    subs.append(new_sub)
    return new_sub


# ---------------------------------------------------------------------------
# Main Migration Runner
# ---------------------------------------------------------------------------
def run_migration(args: argparse.Namespace) -> None:
    out_path = Path(args.out).resolve()
    target_section_name = args.section.strip() or "Readings"

    manifest, converted_sources, converted_titles = load_or_init_manifest(
        out_path=out_path,
        course_id=args.course_id,
        course_title=args.course_title
    )

    session = requests.Session()
    session.headers.update({"User-Agent": "EngNotes-Jupyter-Migrator/1.3"})
    img_cache: Dict[str, Optional[str]] = {}

    items_to_process: List[Dict[str, Any]] = []

    if args.url:
        discovered = discover_site_pages(
            args.url,
            session,
            filter_mode=args.filter,
            target_section=target_section_name
        )
        if not discovered:
            print(
                f"[WARN] No pages matched filter='{args.filter}' on {args.url}. "
                f"Tip: try --filter all",
                flush=True
            )
            return
        for d in discovered:
            items_to_process.append({
                "mode": "url",
                "source": d["url"],
                "notebook_title": d["title"],
                "section": target_section_name
            })
    else:
        in_dir = Path(args.input_dir).resolve()
        if not in_dir.is_dir():
            raise NotADirectoryError(f"Input directory not found: {in_dir}")
        candidates = sorted(
            [
                p for p in in_dir.rglob("*")
                if p.is_file()
                and p.suffix.lower() in (".ipynb", ".html")
                and ".ipynb_checkpoints" not in p.parts
                and not p.name.startswith(".")
            ],
            key=lambda p: natural_sort_key(p.relative_to(in_dir).as_posix())
        )
        for p in candidates:
            rel = p.relative_to(in_dir).as_posix()
            if is_page_candidate(p.stem, rel, args.filter):
                nb_title = format_reading_notebook_title(rel, p.stem)
                items_to_process.append({
                    "mode": "file",
                    "path": p,
                    "source": rel,
                    "notebook_title": nb_title,
                    "section": target_section_name
                })

    total = len(items_to_process)
    converted_now = 0
    skipped_now = 0
    session_written_bytes = 0

    print(
        f"\n[START] Queued {total} reading notebook(s) -> Single Section: '{target_section_name}'\n"
        f"        Output JSON: {out_path} | Slide format: {args.format} | Filter: {args.filter}\n",
        flush=True
    )

    for idx, item in enumerate(items_to_process, start=1):
        if STOP_REQUESTED:
            print("[STOP] Halting cleanly before next reading as requested.", flush=True)
            break

        source_id = item["source"]
        nb_title = item["notebook_title"]
        sec_title = item["section"]

        already_done = (
            source_id.lower() in converted_sources
            or nb_title.lower() in converted_titles
        )
        if already_done and not args.force:
            skipped_now += 1
            print(f"[{idx}/{total}] [SKIP] Already in JSON: {nb_title} ({source_id})", flush=True)
            continue

        print(f"[{idx}/{total}] [WORK] Fetching & converting: {nb_title} ({source_id}) -> Section '{sec_title}'", flush=True)
        t0 = time.perf_counter()
        prev_json_bytes = out_path.stat().st_size if out_path.is_file() else 0

        try:
            if item["mode"] == "url":
                print(f"  -> [OPEN]  GET {source_id}", flush=True)
                resp = session.get(source_id, timeout=25)
                resp.raise_for_status()
                _, blocks = extract_blocks_from_html(
                    html_text=resp.text,
                    page_url=source_id,
                    local_dir=None,
                    session=session,
                    img_cache=img_cache,
                    include_outputs=not args.no_outputs
                )
            else:
                f_path: Path = item["path"]
                print(f"  -> [OPEN]  Reading local file: {source_id}", flush=True)
                if f_path.suffix.lower() == ".ipynb":
                    _, blocks = extract_blocks_from_ipynb(
                        ipynb_path=f_path,
                        img_cache=img_cache,
                        include_outputs=not args.no_outputs
                    )
                else:
                    _, blocks = extract_blocks_from_html(
                        html_text=f_path.read_text(encoding="utf-8"),
                        page_url=None,
                        local_dir=f_path.parent,
                        session=session,
                        img_cache=img_cache,
                        include_outputs=not args.no_outputs
                    )
        except Exception as exc:
            print(f"  !! [ERROR] Failed processing {source_id}: {exc}\n", flush=True)
            continue

        elapsed = time.perf_counter() - t0
        print(f"  <- [CLOSE] Parsed '{nb_title}' ({len(blocks)} block(s) in {elapsed:.2f}s)", flush=True)

        section = get_or_create_section(manifest, sec_title)
        subsection = get_target_subsection(section, sec_title)
        pages_list: List[Dict[str, Any]] = subsection.setdefault("pages", [])

        existing_idx = next(
            (
                i for i, p in enumerate(pages_list)
                if str(p.get("sourceUrl") or p.get("sourceFile") or "").lower() == source_id.lower()
                or (p.get("title") or "").strip().lower() == nb_title.strip().lower()
            ),
            None
        )

        if existing_idx is not None:
            pg_id = pages_list[existing_idx]["id"]
        else:
            pg_id = f"pg-{slugify(nb_title)}-{len(pages_list) + 1}"

        slides = paginate_blocks_into_slides(blocks, page_id=pg_id, fmt=args.format)

        n_md = sum(1 for b in blocks if b["kind"] == "markdown")
        n_code = sum(1 for b in blocks if b["kind"] == "code")
        n_img = sum(1 for b in blocks if b["kind"] == "image")
        n_yt = sum(1 for b in blocks if b["kind"] == "youtube")
        n_sim = sum(1 for b in blocks if b["kind"] == "iframe")

        page_obj: Dict[str, Any] = {
            "id": pg_id,
            "title": nb_title,
            "published": True,
            "format": args.format,
            "updatedAt": int(time.time() * 1000),
            "slides": slides
        }
        if item["mode"] == "url":
            page_obj["sourceUrl"] = source_id
        else:
            page_obj["sourceFile"] = source_id

        if existing_idx is not None:
            pages_list[existing_idx] = page_obj
        else:
            pages_list.append(page_obj)
            pages_list.sort(
                key=lambda p: natural_sort_key(str(p.get("title") or p.get("sourceUrl") or ""))
            )

        manifest["exportedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        payload_bytes = len(json.dumps(page_obj, ensure_ascii=False).encode("utf-8"))
        # total_json_bytes = atomic_write_json(out_path, manifest)
        total_json_bytes = write_sharded_manifest(out_path, manifest)
        delta_bytes = max(0, total_json_bytes - prev_json_bytes)

        converted_sources.add(source_id.lower())
        converted_titles.add(nb_title.strip().lower())
        converted_now += 1
        session_written_bytes += payload_bytes

        print(
            f"  >> [JSON SAVED & CLOSED] Wrote {format_size_kb_mb(payload_bytes)} for {nb_title} "
            f"(file delta: +{format_size_kb_mb(delta_bytes)}) | Total JSON: {format_size_kb_mb(total_json_bytes)}\n"
            f"     Cards: {len(slides)} slide(s) | {n_md} markdown, {n_code} code, "
            f"{n_img} image(s), {n_yt} YouTube video(s), {n_sim} simulation iframe(s)\n",
            flush=True
        )

    final_bytes = out_path.stat().st_size if out_path.is_file() else 0
    print(
        "====================================================================\n"
        f"[SUMMARY] Converted: {converted_now} | Skipped: {skipped_now} | Total scanned: {total}\n"
        f"          Target Section:               {target_section_name}\n"
        f"          Session JSON payload written: {format_size_kb_mb(session_written_bytes)}\n"
        f"          Final manifest file size:     {format_size_kb_mb(final_bytes)}\n"
        f"          Saved and closed at:          {out_path}\n"
        "====================================================================",
        flush=True
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Convert Jupyter static site readings into separate Reading_XX notebooks inside a single 'Readings' section."
    )
    src_group = parser.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--url", help="Root URL of the hosted Jupyter course site (e.g. https://alexanderallenbrown.github.io/ES103_SP26)")
    src_group.add_argument("--input-dir", help="Local directory containing .ipynb or .html notebook files")

    parser.add_argument("--out", default="course-manifest.json", help="Output EngNotes manifest JSON path (appends/resumes if it exists)")
    parser.add_argument("--course-id", default="ES-103", help="Course ID used if initializing a new manifest")
    parser.add_argument("--course-title", default="ES 103 — Course Notes", help="Course Title used if initializing a new manifest")
    parser.add_argument("--format", choices=["a4", "16:9"], default="a4", help="Target EngNotes slide format (default: a4 for readable vertical readings)")
    parser.add_argument("--filter", choices=["readings", "all"], default="readings", help="Import only reading_XX pages (default) or 'all' non-index pages")
    parser.add_argument("--section", default="Readings", help="Target Section name where all Reading_XX notebooks are placed (default: 'Readings')")
    parser.add_argument("--no-outputs", action="store_true", help="Exclude code cell stdout/text outputs (keeps input code & plot images)")
    parser.add_argument("--force", action="store_true", help="Re-import and overwrite readings already present in --out")

    args = parser.parse_args()
    run_migration(args)


if __name__ == "__main__":
    main()
