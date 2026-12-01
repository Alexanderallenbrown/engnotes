#!/usr/bin/env python3
"""
migrate_jupyter_html_to_engnotes.py
Migrates standard Jupyter notebook-based HTML course websites (Jupyter Book,
Sphinx/PyData, nbconvert HTML, or a local folder of .html/.ipynb course pages)
into an EngNotes V4.4 `course-manifest.json` bundle.

Preserves all Reveal.js migrator features plus standard notebook HTML semantics:
  - Crawls a live course URL (e.g. https://alexanderallenbrown.github.io/ME480_FA25_Students/)
    OR walks a local directory of built HTML / .ipynb files.
  - Detects weekly/unit hierarchy from sidebar navigation or filenames (Week 1..15).
  - Splits long Jupyter notebook pages into clean paginated 16:9 or A4 EngNotes slides
    (starting new slides on H1/H2 section breaks or whenever vertical height fills).
  - Converts `YouTubeVideo('...')` calls and `%%html` / `HTML(...)` / `<iframe src="...">`
    embeds directly into interactive EngNotes `iframe` cards.
  - Converts Markdown + MathJax (`$...$`, `$$...$$`, `\\(...\\)`, `\\[...\\]`) into
    clean Markdown cards.
  - Converts code cells (`div.highlight`, `pre`, `div.jp-CodeCell`) + executed plot
    outputs (`div.output_png img`, `div.jp-OutputArea-output img`) into syntax-highlighted
    EngNotes Code Block cards with attached plot images.
  - Resolves relative figure URLs (`_images/...`, `figures/...`) into either embedded
    base64 data URLs or absolute hosted URLs.

Usage (Live URL):
  python3 migrate_jupyter_html_to_engnotes.py \
    --url "https://alexanderallenbrown.github.io/ME480_FA25_Students/" \
    --out "./course-manifest.json" \
    --course-id "ME480-FA25" \
    --course-title "ME 480 — Course Notes"

Usage (Local HTML / Repo Folder):
  python3 migrate_jupyter_html_to_engnotes.py \
    --local-dir "./ME480_FA25_Students/_build/html" \
    --out "./course-manifest.json"
"""

import argparse
import base64
import json
import mimetypes
import re
import time
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse, urldefrag
from urllib.request import Request, urlopen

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

USER_AGENT = "Mozilla/5.0 (compatible; EngNotesCourseMigrator/1.0)"


# ---------------------------------------------------------------------------
# HTTP / Local Resource Fetching Helpers
# ---------------------------------------------------------------------------
def fetch_url_bytes(url: str, timeout: int = 20) -> Optional[Tuple[bytes, str]]:
    try:
        req = Request(url, headers={"User-Agent": USER_AGENT})
        with urlopen(req, timeout=timeout) as resp:
            ctype = resp.headers.get("Content-Type", "")
            return resp.read(), ctype
    except Exception as exc:
        print(f"  [WARN] Could not fetch {url}: {exc}")
        return None


def resolve_asset_src(
    raw_src: str,
    page_base_url: Optional[str],
    local_page_path: Optional[Path],
    inline_images: bool = True
) -> Optional[str]:
    """
    Resolves relative image/iframe asset URLs against either the remote page URL
    or the local HTML file directory. Optionally inlines images as data: URLs.
    """
    if not raw_src:
        return None
    src = raw_src.strip()
    if src.startswith("data:"):
        return src
    if src.startswith("//"):
        src = "https:" + src

    # Remote HTTP(S) mode
    if page_base_url:
        abs_url = urljoin(page_base_url, src)
        if not inline_images:
            return abs_url
        fetched = fetch_url_bytes(abs_url)
        if fetched:
            raw_bytes, ctype = fetched
            mime = ctype.split(";")[0].strip() if ctype else ""
            if not mime or not mime.startswith("image/"):
                guessed, _ = mimetypes.guess_type(abs_url)
                mime = guessed or "image/png"
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            return f"data:{mime};base64,{b64}"
        return abs_url

    # Local filesystem mode
    if src.startswith(("http://", "https://")):
        return src

    if local_page_path:
        clean_rel = src.split("?")[0].split("#")[0]
        candidate = (local_page_path.parent / clean_rel).resolve()
        if candidate.exists() and candidate.is_file():
            if inline_images:
                mime, _ = mimetypes.guess_type(str(candidate))
                mime = mime or "image/png"
                b64 = base64.b64encode(candidate.read_bytes()).decode("ascii")
                return f"data:{mime};base64,{b64}"
            return src

    return src


# ---------------------------------------------------------------------------
# Sidebar Navigation & Internal Page Link Discovery
# ---------------------------------------------------------------------------
class NavLinkExtractor(HTMLParser):
    """
    Extracts <a href="..."> links and their visible text + parent section headings
    from Jupyter Book / Sphinx / nbconvert index pages.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: List[Dict[str, str]] = []
        self._in_a = False
        self._curr_href = ""
        self._curr_text: List[str] = []
        self._in_caption = False
        self._curr_section = "Course Modules"
        self._caption_buf: List[str] = []
        self._page_title = ""
        self._in_title = False
        self._title_buf: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        cls = attr_map.get("class", "").lower()

        if t == "title":
            self._in_title = True
            self._title_buf = []
        elif t == "p" and ("caption" in cls or "toctree" in cls):
            self._in_caption = True
            self._caption_buf = []
        elif t == "a":
            href = attr_map.get("href", "").strip()
            if href and not href.startswith(("#", "mailto:", "javascript:")):
                self._in_a = True
                self._curr_href = href
                self._curr_text = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title":
            self._in_title = False
            self._page_title = "".join(self._title_buf).strip()
        elif t == "p" and self._in_caption:
            self._in_caption = False
            cap = re.sub(r"\s+", " ", "".join(self._caption_buf)).strip()
            if cap:
                self._curr_section = cap
        elif t == "a" and self._in_a:
            self._in_a = False
            label = re.sub(r"\s+", " ", "".join(self._curr_text)).strip()
            if self._curr_href:
                self.links.append({
                    "href": self._curr_href,
                    "title": label,
                    "section": self._curr_section
                })

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_buf.append(data)
        if self._in_caption:
            self._caption_buf.append(data)
        if self._in_a:
            self._curr_text.append(data)


# ---------------------------------------------------------------------------
# Jupyter Notebook HTML Content Parser (nbconvert / Jupyter Book / Quarto)
# ---------------------------------------------------------------------------
class JupyterHtmlBlockParser(HTMLParser):
    """
    Parses a built Jupyter Notebook HTML page into structured EngNotes blocks:
      - {"type": "heading", "level": 1..3, "text": "..."}
      - {"type": "markdown", "text": "..."}
      - {"type": "code", "code": "...", "language": "Python"|"MATLAB"|"C++"}
      - {"type": "image", "src": "...", "alt": "...", "is_output": bool}
      - {"type": "iframe", "url": "...", "title": "..."}
    """

    SKIP_TAGS = {"script", "style", "head", "nav", "footer", "header"}
    SKIP_CLASS_TOKENS = (
        "bd-sidebar", "bd-header", "bd-footer", "bd-toc", "bd-search",
        "prev-next-area", "headerlink", "prompt", "jp-InputPrompt",
        "jp-OutputPrompt", "copybtn", "print-main-content"
    )

    def __init__(
        self,
        page_base_url: Optional[str],
        local_page_path: Optional[Path],
        inline_images: bool = True
    ) -> None:
        super().__init__(convert_charrefs=True)
        self.page_base_url = page_base_url
        self.local_page_path = local_page_path
        self.inline_images = inline_images

        self.blocks: List[Dict[str, Any]] = []
        self._skip_depth = 0
        self._skip_tag_stack: List[str] = []

        self._in_pre = False
        self._pre_buf: List[str] = []
        self._code_lang = "Python"

        self._heading_level: Optional[int] = None
        self._md_buf: List[str] = []
        self._in_li = False
        self._in_math_script = False
        self._math_display = False
        self._math_buf: List[str] = []
        self._in_output_area = False
        self._output_depth = 0

    def _has_skip_class(self, cls_str: str) -> bool:
        tokens = cls_str.split()
        for tok in tokens:
            for bad in self.SKIP_CLASS_TOKENS:
                if tok == bad or tok.startswith(bad):
                    return True
        return False

    def _flush_md(self) -> None:
        raw = "".join(self._md_buf)
        self._md_buf = []
        # Clean Pilcrow anchor symbols (¶) generated by Sphinx/Jupyter Book
        raw = raw.replace("¶", "")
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
                "type": "markdown",
                "text": cleaned
            })

    def _detect_lang_from_class(self, cls_str: str) -> Optional[str]:
        c = cls_str.lower()
        if "matlab" in c or "octave" in c:
            return "MATLAB"
        if "cpp" in c or "c++" in c or "language-c" in c:
            return "C++"
        if "python" in c or "ipython" in c:
            return "Python"
        return None

    def _check_special_code_embed(self, code_str: str) -> Optional[Dict[str, str]]:
        """
        Matches Reveal.js migrator behavior:
          - YouTubeVideo('VIDEO_ID', ...) -> https://www.youtube.com/embed/VIDEO_ID
          - %%html / HTML(...) with <iframe src="..."> -> direct iframe card
        """
        yt_match = re.search(
            r"""YouTubeVideo\s*\(\s*(?:id\s*=\s*)?['"]([A-Za-z0-9_-]{6,})['"]""",
            code_str
        )
        if yt_match:
            vid_id = yt_match.group(1)
            start_m = re.search(r"""start\s*=\s*(\d+)""", code_str)
            start_q = f"?start={start_m.group(1)}" if start_m else ""
            return {
                "title": f"YouTube Video ({vid_id})",
                "url": f"https://www.youtube.com/embed/{vid_id}{start_q}"
            }

        if re.match(r"^%%html\b", code_str.strip(), flags=re.IGNORECASE) or "HTML(" in code_str or "<iframe" in code_str.lower():
            iframe_m = re.search(
                r"""<iframe[^>]+src\s*=\s*['"]([^'"]+)['"]""",
                code_str,
                flags=re.IGNORECASE
            )
            if iframe_m:
                raw_u = iframe_m.group(1).strip()
                resolved_u = resolve_asset_src(raw_u, self.page_base_url, self.local_page_path, inline_images=False) or raw_u
                title_m = re.search(r"""<iframe[^>]+title\s*=\s*['"]([^'"]+)['"]""", code_str, flags=re.IGNORECASE)
                title = title_m.group(1).strip() if title_m else (
                    "YouTube Video" if ("youtube.com" in resolved_u or "youtu.be" in resolved_u) else "Interactive Web Embed"
                )
                return {"title": title, "url": resolved_u}

        return None

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        cls = attr_map.get("class", "")

        # MathJax v2/v3 embedded <script type="math/tex"> tags
        if t == "script" and "math/tex" in attr_map.get("type", "").lower():
            self._in_math_script = True
            self._math_display = "mode=display" in attr_map.get("type", "").lower()
            self._math_buf = []
            return

        if self._skip_depth > 0:
            self._skip_depth += 1
            return

        if t in self.SKIP_TAGS or self._has_skip_class(cls):
            self._skip_depth = 1
            return

        # Track Jupyter output wrappers so plot PNGs attach to preceding code blocks
        if any(tok in cls for tok in ("output_area", "jp-OutputArea", "cell_output", "output_png")):
            self._in_output_area = True
            self._output_depth += 1
        elif self._in_output_area:
            self._output_depth += 1

        lang_hint = self._detect_lang_from_class(cls)
        if lang_hint:
            self._code_lang = lang_hint

        if t == "pre":
            self._flush_md()
            self._in_pre = True
            self._pre_buf = []
            return

        if self._in_pre:
            return

        if t in ("h1", "h2", "h3", "h4"):
            self._flush_md()
            self._heading_level = min(3, int(t[1]))
        elif t in ("p", "div", "section", "tr", "blockquote"):
            self._flush_md()
            if t == "blockquote":
                self._md_buf.append("> ")
        elif t == "br":
            self._md_buf.append("\n")
        elif t == "li":
            self._flush_md()
            self._in_li = True
            self._md_buf.append("- ")
        elif t in ("strong", "b"):
            self._md_buf.append("**")
        elif t in ("em", "i"):
            self._md_buf.append("*")
        elif t == "code":
            self._md_buf.append("`")
        elif t == "iframe":
            self._flush_md()
            raw_src = attr_map.get("src", "").strip()
            if raw_src:
                resolved_url = resolve_asset_src(raw_src, self.page_base_url, self.local_page_path, inline_images=False) or raw_src
                title = attr_map.get("title", "").strip() or (
                    "YouTube Video" if ("youtube.com" in resolved_url or "youtu.be" in resolved_url) else "Interactive Web Embed"
                )
                self.blocks.append({
                    "type": "iframe",
                    "url": resolved_url,
                    "title": title
                })
        elif t == "img":
            self._flush_md()
            raw_src = attr_map.get("src", "").strip()
            alt = attr_map.get("alt", "").strip() or "Figure"
            # Skip tiny UI/MathJax icons
            if raw_src and not raw_src.endswith(".svg") or "figures" in raw_src or "_images" in raw_src:
                resolved_img = resolve_asset_src(raw_src, self.page_base_url, self.local_page_path, inline_images=self.inline_images)
                if resolved_img:
                    self.blocks.append({
                        "type": "image",
                        "src": resolved_img,
                        "alt": alt,
                        "is_output": self._in_output_area
                    })

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()

        if t == "script" and self._in_math_script:
            self._in_math_script = False
            tex = "".join(self._math_buf).strip()
            if tex:
                if self._math_display:
                    self._md_buf.append(f"\n$${tex}$$\n")
                else:
                    self._md_buf.append(f"${tex}$")
            return

        if self._skip_depth > 0:
            self._skip_depth -= 1
            return

        if self._in_output_area:
            self._output_depth -= 1
            if self._output_depth <= 0:
                self._in_output_area = False
                self._output_depth = 0

        if t == "pre" and self._in_pre:
            self._in_pre = False
            code_txt = "".join(self._pre_buf).strip("\n")
            self._pre_buf = []
            if code_txt.strip():
                special_embed = self._check_special_code_embed(code_txt)
                if special_embed:
                    self.blocks.append({
                        "type": "iframe",
                        "url": special_embed["url"],
                        "title": special_embed["title"]
                    })
                elif not self._in_output_area:
                    self.blocks.append({
                        "type": "code",
                        "code": code_txt,
                        "language": self._code_lang
                    })
                else:
                    # Text stdout from code cell -> lightweight markdown block
                    self.blocks.append({
                        "type": "markdown",
                        "text": f"```\n{code_txt}\n```"
                    })
            return

        if self._in_pre:
            return

        if t in ("h1", "h2", "h3", "h4"):
            self._flush_md()
            self._heading_level = None
        elif t in ("p", "div", "section", "li", "tr", "blockquote"):
            self._flush_md()
            if t == "li":
                self._in_li = False
        elif t in ("strong", "b"):
            self._md_buf.append("**")
        elif t in ("em", "i"):
            self._md_buf.append("*")
        elif t == "code":
            self._md_buf.append("`")
        elif t in ("td", "th"):
            self._md_buf.append(" | ")

    def handle_data(self, data: str) -> None:
        if self._in_math_script:
            self._math_buf.append(data)
            return
        if self._skip_depth > 0:
            return
        if self._in_pre:
            self._pre_buf.append(data)
            return
        self._md_buf.append(data)

    def close(self) -> None:
        super().close()
        self._flush_md()


# ---------------------------------------------------------------------------
# Blocks -> Paginated 16:9 or A4 EngNotes Slides
# ---------------------------------------------------------------------------
def blocks_to_engnotes_slides(
    blocks: List[Dict[str, Any]],
    page_id: str,
    fmt: str = "16:9"
) -> List[Dict[str, Any]]:
    """
    Converts parsed Jupyter HTML blocks into paginated EngNotes slides:
      - Merges consecutive markdown/heading blocks into clean Markdown cards.
      - Attaches executed matplotlib output PNGs directly to the preceding Code Block card.
      - Starts a new slide cleanly when an H1/H2 topic heading appears after content
        or when vertical slide space fills up.
    """
    slide_w, slide_h = PAGE_DIMS["a4" if fmt == "a4" else "16:9"]
    margin_x = 56
    usable_w = slide_w - margin_x * 2
    max_y = slide_h - 46

    # 1. Normalize stream: attach output images to preceding code blocks & merge adjacent markdown
    items: List[Dict[str, Any]] = []
    md_acc: List[str] = []

    def flush_md_acc() -> None:
        nonlocal md_acc
        if md_acc:
            items.append({"type": "markdown", "content": "\n\n".join(md_acc)})
            md_acc = []

    for blk in blocks:
        btype = blk.get("type")
        if btype == "heading":
            lvl = blk.get("level", 2)
            # Trigger slide break on major section headings (H1 or H2) if slide already has content
            if lvl <= 2 and (md_acc or items):
                flush_md_acc()
                items.append({"type": "slide_break"})
            prefix = "#" * min(3, max(1, lvl))
            md_acc.append(f"{prefix} {blk.get('text', '')}")
        elif btype == "markdown":
            md_acc.append(blk.get("text", ""))
        elif btype == "code":
            flush_md_acc()
            items.append({
                "type": "code",
                "code": blk["code"],
                "language": blk.get("language", "Python"),
                "outputImage": None
            })
        elif btype == "image":
            flush_md_acc()
            if blk.get("is_output") and items and items[-1]["type"] == "code" and not items[-1].get("outputImage"):
                items[-1]["outputImage"] = blk["src"]
            else:
                items.append({
                    "type": "image",
                    "src": blk["src"],
                    "alt": blk.get("alt", "Figure")
                })
        elif btype == "iframe":
            flush_md_acc()
            items.append({
                "type": "iframe",
                "url": blk["url"],
                "title": blk.get("title", "Interactive Web Embed")
            })

    flush_md_acc()

    # 2. Lay out items across paginated slides
    slides: List[Dict[str, Any]] = []
    curr_cards: List[Dict[str, Any]] = []
    curr_y = 52
    slide_num = 1

    def commit_slide() -> None:
        nonlocal curr_cards, curr_y, slide_num
        slides.append({
            "id": f"{page_id}-s{slide_num}",
            "format": fmt,
            "grid": "dots",
            "cards": curr_cards,
            "strokes": []
        })
        slide_num += 1
        curr_cards = []
        curr_y = 52

    for idx, item in enumerate(items, start=1):
        itype = item["type"]
        if itype == "slide_break":
            if curr_cards:
                commit_slide()
            continue

        if itype == "markdown":
            content = item["content"].strip()
            if not content:
                continue
            lines = content.splitlines()
            est_lines = sum(max(1, len(ln) // 82 + 1) for ln in lines)
            est_h = min(max_y - 52, max(105, 44 + est_lines * 24))

            if curr_y + est_h > max_y and curr_cards:
                commit_slide()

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
            curr_y += est_h + 16

        elif itype == "code":
            code_lines = max(4, len(item["code"].splitlines()))
            base_h = min(360, max(170, 56 + code_lines * 19))
            if item.get("outputImage"):
                base_h = min(max_y - 52, base_h + 190)

            if curr_y + base_h > max_y and curr_cards:
                commit_slide()

            curr_cards.append({
                "id": f"{page_id}-s{slide_num}-code-{idx}",
                "type": "code",
                "title": "Code Block",
                "language": item.get("language", "Python"),
                "code": item["code"],
                "outputImage": item.get("outputImage"),
                "x": margin_x,
                "y": curr_y,
                "w": usable_w,
                "h": base_h
            })
            curr_y += base_h + 18

        elif itype == "image":
            img_w = min(usable_w, int(usable_w * 0.72))
            img_h = min(max_y - 52, 340 if fmt == "16:9" else 420)

            if curr_y + img_h > max_y and curr_cards:
                commit_slide()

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

        elif itype == "iframe":
            if_w = min(usable_w, 1060 if fmt == "16:9" else usable_w)
            if_h = min(max_y - 52, 500 if fmt == "16:9" else 520)

            if curr_y + if_h > max_y and curr_cards:
                commit_slide()

            curr_cards.append({
                "id": f"{page_id}-s{slide_num}-iframe-{idx}",
                "type": "iframe",
                "title": item.get("title") or "Interactive Web Embed",
                "url": item["url"],
                "virtualWidth": 1280,
                "interactive": True,
                "x": margin_x + (usable_w - if_w) // 2,
                "y": curr_y,
                "w": if_w,
                "h": if_h
            })
            curr_y += if_h + 18

    if curr_cards or not slides:
        commit_slide()

    return slides


# ---------------------------------------------------------------------------
# Course Crawler & Section Organizer
# ---------------------------------------------------------------------------
def infer_week_and_clean_title(raw_title: str, slug: str) -> Tuple[Optional[int], str]:
    combined = f"{raw_title} {slug}"
    m = re.search(r"week[\s_-]*0?(\d{1,2})", combined, flags=re.IGNORECASE)
    wk = int(m.group(1)) if m else None
    clean = unescape(raw_title or slug).replace("_", " ").strip()
    clean = re.sub(r"\s+—\s+.*$", "", clean).strip()
    return wk, clean or slug


def crawl_remote_jupyter_site(
    root_url: str,
    max_pages: int = 80,
    inline_images: bool = True,
    fmt: str = "16:9"
) -> Tuple[str, List[Dict[str, Any]]]:
    if not root_url.endswith("/") and not root_url.endswith(".html"):
        root_url += "/"

    parsed_root = urlparse(root_url)
    root_prefix = f"{parsed_root.scheme}://{parsed_root.netloc}{parsed_root.path.rsplit('/', 1)[0]}/"

    fetched_root = fetch_url_bytes(root_url)
    if not fetched_root:
        raise RuntimeError(f"Failed to fetch course root URL: {root_url}")

    root_html = fetched_root[0].decode("utf-8", errors="replace")
    nav_parser = NavLinkExtractor()
    nav_parser.feed(root_html)
    nav_parser.close()

    course_title = nav_parser._page_title or parsed_root.path.strip("/").replace("_", " ") or "Jupyter HTML Course"

    # Collect ordered unique internal HTML pages
    discovered: List[Dict[str, str]] = []
    seen_urls: Set[str] = set()

    def maybe_add_link(href: str, title: str, section: str) -> None:
        full_url, _ = urldefrag(urljoin(root_url, href))
        if not full_url.startswith(root_prefix):
            return
        if full_url in seen_urls:
            return
        if any(full_url.lower().endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".gif", ".pdf", ".zip", ".ipynb", ".py", ".css", ".js")):
            return
        if "genindex" in full_url or "search.html" in full_url or "_static" in full_url or "_sources" in full_url:
            return
        seen_urls.add(full_url)
        discovered.append({"url": full_url, "title": title, "section": section})

    maybe_add_link(root_url, "Course Overview", "Course Info & Syllabus")
    for item in nav_parser.links:
        maybe_add_link(item["href"], item["title"], item["section"])

    discovered = discovered[:max_pages]
    print(f"Discovered {len(discovered)} course pages at {root_url}")

    pages_by_section: Dict[str, List[Dict[str, Any]]] = {}
    now_ms = int(time.time() * 1000)

    for idx, entry in enumerate(discovered, start=1):
        page_url = entry["url"]
        res = fetch_url_bytes(page_url)
        if not res:
            continue
        html_text = res[0].decode("utf-8", errors="replace")

        parser = JupyterHtmlBlockParser(page_base_url=page_url, local_page_path=None, inline_images=inline_images)
        parser.feed(html_text)
        parser.close()

        slug = Path(urlparse(page_url).path).stem or f"page-{idx}"
        wk, clean_title = infer_week_and_clean_title(entry["title"], slug)
        sec_label = f"Week {wk}" if wk is not None else (entry["section"] or "Course Modules")

        pg_id = f"pg-jb-{idx}"
        slides = blocks_to_engnotes_slides(parser.blocks, page_id=pg_id, fmt=fmt)

        pages_by_section.setdefault(sec_label, []).append({
            "id": pg_id,
            "title": clean_title,
            "published": True,
            "format": fmt,
            "updatedAt": now_ms,
            "slides": slides
        })
        print(f"  [OK] ({idx}/{len(discovered)}) {sec_label} / {clean_title} -> {len(slides)} slides")

    sections: List[Dict[str, Any]] = []
    for s_idx, (sec_title, pg_list) in enumerate(pages_by_section.items(), start=1):
        sec_id = f"sec-jb-{s_idx}"
        sections.append({
            "id": sec_id,
            "title": sec_title,
            "color": SECTION_COLORS[(s_idx - 1) % len(SECTION_COLORS)],
            "expanded": (s_idx <= 2),
            "subsections": [
                {
                    "id": f"{sec_id}-sub-1",
                    "title": "Course Materials",
                    "expanded": True,
                    "pages": pg_list
                }
            ]
        })

    return course_title, sections


def convert_local_html_dir(
    local_dir: Path,
    inline_images: bool = True,
    fmt: str = "16:9"
) -> Tuple[str, List[Dict[str, Any]]]:
    html_files = sorted(
        p for p in local_dir.rglob("*.html")
        if not any(part.startswith(("_static", "_sources", ".ipynb_checkpoints")) for part in p.parts)
        and p.name not in ("search.html", "genindex.html")
    )
    if not html_files:
        raise FileNotFoundError(f"No HTML files found under {local_dir}")

    pages_by_section: Dict[str, List[Dict[str, Any]]] = {}
    now_ms = int(time.time() * 1000)

    for idx, html_path in enumerate(html_files, start=1):
        html_text = html_path.read_text(encoding="utf-8", errors="replace")
        parser = JupyterHtmlBlockParser(page_base_url=None, local_page_path=html_path, inline_images=inline_images)
        parser.feed(html_text)
        parser.close()

        wk, clean_title = infer_week_and_clean_title(html_path.stem, html_path.stem)
        sec_label = f"Week {wk}" if wk is not None else (html_path.parent.name if html_path.parent != local_dir else "Course Modules")
        pg_id = f"pg-loc-{idx}"
        slides = blocks_to_engnotes_slides(parser.blocks, page_id=pg_id, fmt=fmt)

        pages_by_section.setdefault(sec_label, []).append({
            "id": pg_id,
            "title": clean_title,
            "published": True,
            "format": fmt,
            "updatedAt": now_ms,
            "slides": slides
        })
        print(f"  [OK] {html_path.name} -> {sec_label} / {clean_title} ({len(slides)} slides)")

    sections: List[Dict[str, Any]] = []
    for s_idx, (sec_title, pg_list) in enumerate(pages_by_section.items(), start=1):
        sec_id = f"sec-loc-{s_idx}"
        sections.append({
            "id": sec_id,
            "title": sec_title,
            "color": SECTION_COLORS[(s_idx - 1) % len(SECTION_COLORS)],
            "expanded": (s_idx <= 2),
            "subsections": [
                {
                    "id": f"{sec_id}-sub-1",
                    "title": "Course Materials",
                    "expanded": True,
                    "pages": pg_list
                }
            ]
        })

    return local_dir.name.replace("_", " "), sections


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate Jupyter Notebook HTML course site to EngNotes course-manifest.json")
    parser.add_argument("--url", type=str, default="", help="Root URL of Jupyter Book / nbconvert HTML course site")
    parser.add_argument("--local-dir", type=str, default="", help="Optional local folder containing built HTML course pages")
    parser.add_argument("--out", type=str, default="course-manifest.json", help="Output JSON manifest path")
    parser.add_argument("--course-id", type=str, default="ENGR-jupyter-html-import", help="EngNotes courseId")
    parser.add_argument("--course-title", type=str, default="", help="Override course title")
    parser.add_argument("--format", choices=["16:9", "a4"], default="16:9", help="Target EngNotes slide format")
    parser.add_argument("--max-pages", type=int, default=80, help="Maximum pages to crawl from --url")
    parser.add_argument("--no-inline-images", action="store_true", help="Keep remote/relative image URLs instead of embedding base64")
    args = parser.parse_args()

    if not args.url and not args.local_dir:
        parser.error("Provide either --url (e.g. https://alexanderallenbrown.github.io/ME480_FA25_Students/) or --local-dir")

    inline_imgs = not args.no_inline_images
    if args.url:
        detected_title, sections = crawl_remote_jupyter_site(
            root_url=args.url.strip(),
            max_pages=args.max_pages,
            inline_images=inline_imgs,
            fmt=args.format
        )
    else:
        detected_title, sections = convert_local_html_dir(
            local_dir=Path(args.local_dir).resolve(),
            inline_images=inline_imgs,
            fmt=args.format
        )

    manifest = {
        "courseId": args.course_id,
        "courseTitle": args.course_title.strip() or detected_title,
        "exportedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "iframePresets": DEFAULT_IFRAME_PRESETS,
        "sections": sections
    }

    out_path = Path(args.out).resolve()
    out_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    size_mb = out_path.stat().st_size / (1024 * 1024)
    print(f"\nWrote {out_path} ({size_mb:.2f} MB)")


if __name__ == "__main__":
    main()