"""Tests for smart PDF-to-Hybrid-JSON/Markdown parser and context-safe query engine."""

from pathlib import Path
import fitz  # pymupdf

from mcp_servers.research_hub.parser.pdf_converter import parse_pdf_to_agentic_format, sanitize_text
from mcp_servers.research_hub.parser.query_engine import list_parsed_papers, query_parsed_paper


def _make_sample_academic_pdf(path: Path) -> None:
    doc = fitz.open()
    page = doc.new_page()
    text = (
        "Deep Vision Transformers for Medical Imaging\n\n"
        "Abstract\n"
        "We propose MedViT, evaluated on Dataset X and Dataset Y with 96.4% accuracy.\n\n"
        "I. Introduction\n"
        "Convolutional networks have long dominated medical image analysis.\n\n"
        "II. Methodology\n"
        "Our \ufb01lter module uses multi-scale attention\u200b blocks and cross-modal\nfusion.\n\n"
        "III. Experimental Results\n"
        "On Dataset X, MedViT achieves 96.4% accuracy and 0.94 F1-score.\n"
        "On Dataset Y, MedViT achieves 91.8% mIoU.\n\n"
        "IV. Conclusion\n"
        "MedViT sets a new state of the art.\n"
    )
    page.insert_text((72, 72), text, fontsize=11)
    doc.save(str(path))
    doc.close()


def test_sanitize_removes_hidden_chars_and_ligatures() -> None:
    dirty = "ef\ufb01cient\u200b meth-\nodology\ufeff"
    cleaned = sanitize_text(dirty)
    assert "\u200b" not in cleaned
    assert "\ufeff" not in cleaned
    assert "efficient" in cleaned
    assert "methodology" in cleaned


def test_parse_and_query_paper(tmp_path: Path) -> None:
    pdf_path = tmp_path / "medvit_2025.pdf"
    parsed_root = tmp_path / "parsed"
    _make_sample_academic_pdf(pdf_path)

    manifest = parse_pdf_to_agentic_format(
        pdf_path=pdf_path,
        output_root=parsed_root,
        paper_id="medvit_2025",
        metadata={"title": "Deep Vision Transformers for Medical Imaging", "venue": "IEEE TMI", "year": 2025},
    )

    assert manifest["paper_id"] == "medvit_2025"
    assert manifest["parse_quality"] in ("high", "medium")
    assert "accuracy" in manifest["metrics_detected"]
    assert len(manifest["sections"]) >= 3
    assert (parsed_root / "medvit_2025" / "paper.json").exists()

    # Query only Methodology section without loading full paper
    res_method = query_parsed_paper("medvit_2025", section_query="methodology", parsed_root=parsed_root)
    assert len(res_method["matched_sections"]) == 1
    assert "multi-scale attention" in res_method["matched_sections"][0]["content"]
    assert "\u200b" not in res_method["matched_sections"][0]["content"]

    # Query only Dataset X across all sections
    res_ds = query_parsed_paper("medvit_2025", keyword_query="Dataset X", parsed_root=parsed_root)
    assert len(res_ds["keyword_hits"]) >= 1
    assert any("96.4%" in h["excerpts"] for h in res_ds["keyword_hits"])

    # List parsed papers
    listed = list_parsed_papers(parsed_root)
    assert len(listed) == 1
    assert listed[0]["paper_id"] == "medvit_2025"
