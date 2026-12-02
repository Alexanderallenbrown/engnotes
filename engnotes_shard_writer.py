#!/usr/bin/env python3
"""
engnotes_shard_writer.py
Shared helper for EngNotes migrators to read and write a lightweight index
`course-manifest.json` plus per-section shard files under `sections/<section_id>.json`.
Compatible with Python 3.8+.
"""

from __future__ import annotations

import copy
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional


def _atomic_write(path: Path, payload: Dict[str, Any], indent: Optional[int] = None) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    raw = json.dumps(payload, indent=indent, ensure_ascii=False).encode("utf-8")
    with tmp.open("wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return len(raw)


def get_sharded_total_bytes(manifest_path: Path) -> int:
    """Returns total bytes across `manifest_path` and any `sections/*.json` shards."""
    if not manifest_path.is_file():
        return 0
    total = manifest_path.stat().st_size
    sections_dir = manifest_path.parent / "sections"
    if sections_dir.is_dir():
        total += sum(p.stat().st_size for p in sections_dir.glob("*.json") if p.is_file())
    return total


def hydrate_sharded_manifest(manifest_path: Path, manifest: Dict[str, Any]) -> Dict[str, Any]:
    """
    If `manifest` has `sharded: True`, loads each `sections/<id>.json` shard from disk
    and populates `page["slides"]` in memory so incremental resume / append works cleanly.
    """
    if not manifest.get("sharded"):
        return manifest

    for sec in manifest.get("sections", []):
        shard_rel = sec.get("shardPath") or f"sections/{sec['id']}.json"
        shard_file = manifest_path.parent / shard_rel
        if not shard_file.is_file():
            continue
        shard_data = json.loads(shard_file.read_text(encoding="utf-8"))
        pages_map = shard_data.get("pages", {})
        for sub in sec.get("subsections", []):
            for pg in sub.get("pages", []):
                if pg.get("id") in pages_map:
                    pg["slides"] = pages_map[pg["id"]].get("slides", [])
    return manifest


def write_sharded_manifest(out_path: Path, full_manifest: Dict[str, Any]) -> Dict[str, int]:
    """
    Splits `full_manifest` into:
      1. `out_path` (lightweight index manifest with `sharded: True` and `slides: []`)
      2. `out_path.parent / "sections" / "<sec_id>.json"` for each section
    Returns byte stats: {"index_bytes", "shards_bytes", "total_bytes", "shard_count"}.
    """
    sections_dir = out_path.parent / "sections"
    sections_dir.mkdir(parents=True, exist_ok=True)

    index_manifest = copy.deepcopy(full_manifest)
    index_manifest["sharded"] = True
    index_manifest["exportedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    total_shard_bytes = 0
    shard_count = 0

    for idx_sec, full_sec in zip(index_manifest.get("sections", []), full_manifest.get("sections", [])):
        sec_id = full_sec["id"]
        shard_rel = f"sections/{sec_id}.json"
        idx_sec["shardPath"] = shard_rel

        pages_map: Dict[str, Any] = {}
        for idx_sub, full_sub in zip(idx_sec.get("subsections", []), full_sec.get("subsections", [])):
            for idx_pg, full_pg in zip(idx_sub.get("pages", []), full_sub.get("pages", [])):
                slides = full_pg.get("slides", [])
                pages_map[full_pg["id"]] = {
                    "id": full_pg["id"],
                    "title": full_pg.get("title", "Untitled"),
                    "published": full_pg.get("published", True),
                    "format": full_pg.get("format", "16:9"),
                    "updatedAt": full_pg.get("updatedAt", int(time.time() * 1000)),
                    "slides": slides,
                }
                idx_pg["slideCount"] = len(slides)
                idx_pg["slides"] = []
                for src_key in ("sourcePdf", "sourceUrl", "sourceFile"):
                    if full_pg.get(src_key):
                        idx_pg[src_key] = full_pg[src_key]

        shard_payload = {
            "sectionId": sec_id,
            "title": full_sec.get("title", sec_id),
            "exportedAt": index_manifest["exportedAt"],
            "pages": pages_map,
        }
        total_shard_bytes += _atomic_write(sections_dir / f"{sec_id}.json", shard_payload, indent=None)
        shard_count += 1

    index_bytes = _atomic_write(out_path, index_manifest, indent=2)
    return {
        "index_bytes": index_bytes,
        "shards_bytes": total_shard_bytes,
        "total_bytes": index_bytes + total_shard_bytes,
        "shard_count": shard_count,
    }
