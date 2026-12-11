"""Context-efficient query engine for parsed papers (Hybrid JSON + Sectioned Markdown)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


def list_parsed_papers(parsed_root: str | Path = "data/parsed") -> list[dict[str, Any]]:
    """Return lightweight summaries of all parsed papers without loading full text."""
    root = Path(parsed_root).resolve()
    if not root.exists():
        return []

    summaries: list[dict[str, Any]] = []
    for manifest_path in sorted(root.glob("*/paper.json")):
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            summaries.append(
                {
                    "paper_id": data.get("paper_id"),
                    "title": data.get("title"),
                    "doi": data.get("doi"),
                    "venue": data.get("venue"),
                    "year": data.get("year"),
                    "parse_quality": data.get("parse_quality"),
                    "section_count": len(data.get("sections", [])),
                    "table_count": len(data.get("tables", [])),
                    "metrics_detected": data.get("metrics_detected", []),
                    "sections": [
                        {"id": s["id"], "title": s["title"], "char_count": s["char_count"]}
                        for s in data.get("sections", [])
                    ],
                }
            )
        except Exception:
            continue
    return summaries


def query_parsed_paper(
    paper_id: str,
    section_query: str | None = None,
    keyword_query: str | None = None,
    include_tables: bool = True,
    max_chars_per_match: int = 6000,
    parsed_root: str | Path = "data/parsed",
) -> dict[str, Any]:
    """Retrieve only matching sections, keyword snippets, and tables from a parsed paper."""
    paper_dir = Path(parsed_root).resolve() / paper_id
    manifest_path = paper_dir / "paper.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"Parsed paper not found: {paper_id} (expected {manifest_path})")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    matched_sections: list[dict[str, Any]] = []
    keyword_hits: list[dict[str, Any]] = []
    matched_tables: list[dict[str, Any]] = []

    sec_re = re.compile(section_query, re.IGNORECASE) if section_query else None
    kw_re = re.compile(keyword_query, re.IGNORECASE) if keyword_query else None

    for sec in manifest.get("sections", []):
        sec_path = paper_dir / sec["file"]
        if not sec_path.exists():
            continue

        # Match by section title/slug
        if sec_re and (sec_re.search(sec["title"]) or sec_re.search(sec["slug"])):
            content = sec_path.read_text(encoding="utf-8")
            if len(content) > max_chars_per_match:
                content = content[:max_chars_per_match] + "\n...[truncated; read section file directly for full text]"
            matched_sections.append(
                {
                    "id": sec["id"],
                    "title": sec["title"],
                    "file": str(sec_path),
                    "content": content,
                }
            )

        # Match by keyword/dataset/metric inside section body
        if kw_re:
            content = sec_path.read_text(encoding="utf-8")
            paragraphs = [p.strip() for p in content.split("\n\n") if p.strip()]
            hits = [p for p in paragraphs if kw_re.search(p)]
            if hits:
                snippet = "\n\n---\n\n".join(hits)[:max_chars_per_match]
                keyword_hits.append(
                    {
                        "section_id": sec["id"],
                        "section_title": sec["title"],
                        "match_count": len(hits),
                        "excerpts": snippet,
                    }
                )

    if include_tables:
        for tbl in manifest.get("tables", []):
            tbl_path = paper_dir / tbl["file"]
            if not tbl_path.exists():
                continue
            tbl_text = tbl_path.read_text(encoding="utf-8")
            if not kw_re or kw_re.search(tbl_text):
                matched_tables.append(
                    {
                        "id": tbl["id"],
                        "page": tbl["page"],
                        "file": str(tbl_path),
                        "content": tbl_text[:max_chars_per_match],
                    }
                )

    # If neither section_query nor keyword_query was given, return the lightweight TOC only
    if not section_query and not keyword_query:
        return {
            "paper_id": paper_id,
            "title": manifest.get("title"),
            "doi": manifest.get("doi"),
            "parse_quality": manifest.get("parse_quality"),
            "metrics_detected": manifest.get("metrics_detected", []),
            "sections_toc": manifest.get("sections", []),
            "tables_toc": manifest.get("tables", []),
        }

    return {
        "paper_id": paper_id,
        "title": manifest.get("title"),
        "doi": manifest.get("doi"),
        "parse_quality": manifest.get("parse_quality"),
        "matched_sections": matched_sections,
        "keyword_hits": keyword_hits,
        "matched_tables": matched_tables,
    }
