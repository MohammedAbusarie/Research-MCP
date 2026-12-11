"""Robust multi-stage PDF to Hybrid JSON + Sectioned Markdown converter.

Handles IEEE double-column, Elsevier/ScienceDirect, MDPI, Springer, and CVPR/arXiv layouts,
strips hidden Unicode/control characters and ligatures, extracts tables, and falls back
gracefully across pymupdf4llm -> fitz blocks -> pypdf.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

# Ligature & special character replacements common in academic PDFs
LIGATURE_MAP = {
    "\ufb00": "ff",
    "\ufb01": "fi",
    "\ufb02": "fl",
    "\ufb03": "ffi",
    "\ufb04": "ffl",
    "\ufb05": "ft",
    "\ufb06": "st",
    "\u00a0": " ",
    "\u200b": "",   # zero-width space
    "\u200c": "",   # zero-width non-joiner
    "\u200d": "",   # zero-width joiner
    "\ufeff": "",   # BOM
    "\u00ad": "",   # soft hyphen
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2013": "-",
    "\u2014": "--",
    "\u2212": "-",
}

# Common evaluation metrics and dataset patterns for fast indexing
METRIC_PATTERN = re.compile(
    r"\b(accuracy|precision|recall|f1[- ]?score|f1|auc|roc[- ]?auc|map|miou|iou|"
    r"dice|psnr|ssim|rmse|mae|mse|bleu|rouge|perplexity|top-1|top-5|eer|fpr|tpr)\b",
    re.IGNORECASE,
)

DOI_PATTERN = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)\b")

# Academic section heading patterns (Markdown headings, IEEE Roman, numbered, standard names)
HEADING_PATTERNS = [
    re.compile(r"^(#{1,4})\s+(.+?)\s*$"),
    re.compile(
        r"^(?P<num>(?:[IVXLC]+|\d+(?:\.\d+)*)\.?)\s+"
        r"(?P<title>(?:Abstract|Introduction|Background|Related\s+Work|Literature\s+Review|"
        r"Methodology|Methods|Materials\s+and\s+Methods|Proposed\s+(?:Method|Approach|Framework|Model|System)|"
        r"System\s+Model|Problem\s+Formulation|Architecture|Implementation|Experiments?|"
        r"Experimental\s+(?:Setup|Results|Evaluation)|Results?(?:\s+and\s+Discussion)?|"
        r"Evaluation|Performance\s+Evaluation|Ablation\s+Study|Discussion|Limitations|"
        r"Conclusion(?:s)?(?:\s+and\s+Future\s+Work)?|Future\s+Work|Acknowledgments?|References|Appendix)\b.*)$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?P<title>Abstract|Introduction|Related\s+Work|Methodology|Methods|"
        r"Materials\s+and\s+Methods|Experiments?|Experimental\s+Results|"
        r"Results\s+and\s+Discussion|Discussion|Conclusions?|Acknowledgments?|References)\s*[:.]?\s*$",
        re.IGNORECASE,
    ),
]


@dataclass
class SectionInfo:
    id: str
    title: str
    slug: str
    file: str
    char_count: int
    line_count: int
    preview: str
    metrics_mentioned: list[str]


@dataclass
class TableInfo:
    id: str
    page: int
    file: str
    rows: int
    cols: int
    preview: str


def sanitize_text(text: str) -> str:
    """Remove hidden control chars, normalize ligatures, and de-hyphenate line breaks."""
    for src, dst in LIGATURE_MAP.items():
        text = text.replace(src, dst)

    # Remove remaining ASCII control characters except \n and \t
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    # Normalize unicode compatibility forms without breaking math/symbols
    text = unicodedata.normalize("NFC", text)
    # De-hyphenate words split across lines (e.g., "meth-\nodology" -> "methodology")
    text = re.sub(r"([A-Za-z]{2,})-\n([a-z]{2,})", r"\1\2", text)
    # Collapse excessive blank lines
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _slugify(name: str, max_len: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return (slug[:max_len].strip("_")) or "section"


def _extract_with_pymupdf4llm(pdf_path: Path) -> str:
    import pymupdf4llm  # type: ignore

    md = pymupdf4llm.to_markdown(str(pdf_path), show_progress=False)
    return md if isinstance(md, str) else ""


def _extract_with_fitz_blocks(pdf_path: Path) -> str:
    import fitz  # type: ignore

    doc = fitz.open(str(pdf_path))
    pages: list[str] = []
    try:
        for page in doc:
            blocks = page.get_text("blocks", sort=True)
            page_lines = [b[4].strip() for b in blocks if len(b) >= 5 and isinstance(b[4], str) and b[4].strip()]
            pages.append("\n\n".join(page_lines))
    finally:
        doc.close()
    return "\n\n".join(pages)


def _extract_with_pypdf(pdf_path: Path) -> str:
    from pypdf import PdfReader  # type: ignore

    reader = PdfReader(str(pdf_path))
    pages = [(p.extract_text() or "").strip() for p in reader.pages]
    return "\n\n".join(p for p in pages if p)


def _extract_tables_pdfplumber(pdf_path: Path, tables_dir: Path) -> list[TableInfo]:
    """Extract structured tables using pdfplumber into Markdown files."""
    import pdfplumber  # type: ignore

    tables_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[TableInfo] = []
    table_idx = 0

    try:
        with pdfplumber.open(str(pdf_path)) as pdf:
            for page_num, page in enumerate(pdf.pages, start=1):
                raw_tables = page.extract_tables() or []
                for raw in raw_tables:
                    cleaned_rows = [
                        [sanitize_text(cell or "").replace("\n", " ").strip() for cell in row]
                        for row in raw
                        if row and any(cell and str(cell).strip() for cell in row)
                    ]
                    if len(cleaned_rows) < 2:
                        continue
                    num_cols = max(len(r) for r in cleaned_rows)
                    if num_cols < 2:
                        continue

                    table_idx += 1
                    normalized = [r + [""] * (num_cols - len(r)) for r in cleaned_rows]
                    header = normalized[0]
                    sep = ["---"] * num_cols
                    md_lines = [
                        "| " + " | ".join(header) + " |",
                        "| " + " | ".join(sep) + " |",
                        *["| " + " | ".join(r) + " |" for r in normalized[1:]],
                    ]
                    md_content = "\n".join(md_lines)
                    rel_file = f"tables/table_{table_idx:02d}.md"
                    (tables_dir.parent / rel_file).write_text(md_content, encoding="utf-8")

                    extracted.append(
                        TableInfo(
                            id=f"table_{table_idx:02d}",
                            page=page_num,
                            file=rel_file,
                            rows=len(normalized),
                            cols=num_cols,
                            preview=" | ".join(header)[:160],
                        )
                    )
    except Exception:
        # Table extraction is best-effort enrichment; never fail the whole paper
        pass

    return extracted


def _detect_heading(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or len(stripped) > 120:
        return None
    # Strip bold markdown wrappers like **1. Introduction**
    unbold = re.sub(r"^\*\*(.+?)\*\*$", r"\1", stripped).strip()

    for pat in HEADING_PATTERNS:
        m = pat.match(unbold)
        if m:
            groups = m.groupdict()
            if "title" in groups:
                num = (groups.get("num") or "").strip()
                title = groups["title"].strip()
                return f"{num} {title}".strip() if num else title
            if m.lastindex and m.lastindex >= 2:
                return m.group(2).strip()
    return None


def _split_into_sections(text: str) -> list[tuple[str, str]]:
    """Split sanitized Markdown/text into (section_title, section_body) pairs."""
    sections: list[tuple[str, str]] = []
    current_title = "Header and Abstract"
    current_lines: list[str] = []

    for line in text.splitlines():
        heading = _detect_heading(line)
        if heading:
            body = "\n".join(current_lines).strip()
            if body:
                sections.append((current_title, body))
            current_title = heading
            current_lines = [f"## {heading}", ""]
        else:
            current_lines.append(line)

    tail = "\n".join(current_lines).strip()
    if tail:
        sections.append((current_title, tail))

    return sections if sections else [("Full Document", text)]


def _assess_quality(text: str, sections: list[tuple[str, str]]) -> str:
    if len(text) < 500:
        return "low_fallback_needed"
    # Check ratio of replacement/weird characters
    weird = sum(1 for ch in text if ch == "\ufffd")
    if weird / max(len(text), 1) > 0.02:
        return "low_fallback_needed"
    if len(sections) >= 3:
        return "high"
    return "medium"


def parse_pdf_to_agentic_format(
    pdf_path: str | Path,
    output_root: str | Path = "data/parsed",
    paper_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Convert a PDF into Hybrid JSON (paper.json) + sectioned Markdown + extracted tables."""
    pdf = Path(pdf_path).resolve()
    if not pdf.exists():
        raise FileNotFoundError(f"PDF not found: {pdf}")

    pid = _slugify(paper_id or pdf.stem, max_len=64)
    out_dir = Path(output_root).resolve() / pid
    sections_dir = out_dir / "sections"
    tables_dir = out_dir / "tables"
    sections_dir.mkdir(parents=True, exist_ok=True)
    tables_dir.mkdir(parents=True, exist_ok=True)

    # Multi-stage extraction with fallbacks
    raw_text = ""
    parse_method = "none"
    errors: list[str] = []

    for method_name, extractor in (
        ("pymupdf4llm", _extract_with_pymupdf4llm),
        ("fitz_blocks", _extract_with_fitz_blocks),
        ("pypdf", _extract_with_pypdf),
    ):
        try:
            candidate = extractor(pdf)
            cleaned = sanitize_text(candidate)
            if len(cleaned) >= 300:
                raw_text = cleaned
                parse_method = method_name
                break
            errors.append(f"{method_name}: extracted too little text ({len(cleaned)} chars)")
        except Exception as exc:
            errors.append(f"{method_name}: {exc}")

    if not raw_text:
        raw_text = "[PARSING FAILED: Use OCR or inspect raw PDF]"
        parse_method = "failed"

    raw_sections = _split_into_sections(raw_text)
    section_infos: list[SectionInfo] = []
    all_metrics: set[str] = set()

    for idx, (title, body) in enumerate(raw_sections, start=1):
        slug = _slugify(title)
        rel_file = f"sections/{idx:02d}_{slug}.md"
        (out_dir / rel_file).write_text(body, encoding="utf-8")

        metrics = sorted({m.group(0).lower() for m in METRIC_PATTERN.finditer(body)})
        all_metrics.update(metrics)
        preview_lines = [ln.strip() for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        preview = " ".join(preview_lines)[:220]

        section_infos.append(
            SectionInfo(
                id=f"sec_{idx:02d}",
                title=title,
                slug=slug,
                file=rel_file,
                char_count=len(body),
                line_count=len(body.splitlines()),
                preview=preview,
                metrics_mentioned=metrics,
            )
        )

    tables = _extract_tables_pdfplumber(pdf, tables_dir)
    doi_match = DOI_PATTERN.search(raw_text[:4000])
    quality = _assess_quality(raw_text, raw_sections)

    manifest: dict[str, Any] = {
        "paper_id": pid,
        "source_pdf": str(pdf),
        "output_dir": str(out_dir),
        "doi": (metadata or {}).get("doi") or (doi_match.group(1) if doi_match else None),
        "title": (metadata or {}).get("title") or pdf.stem,
        "venue": (metadata or {}).get("venue"),
        "year": (metadata or {}).get("year"),
        "parse_method": parse_method,
        "parse_quality": quality,
        "fallback_errors": errors,
        "total_chars": len(raw_text),
        "metrics_detected": sorted(all_metrics),
        "sections": [asdict(s) for s in section_infos],
        "tables": [asdict(t) for t in tables],
    }

    (out_dir / "paper.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest
