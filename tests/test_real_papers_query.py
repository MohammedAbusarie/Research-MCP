"""Integration tests verifying methodology, dataset, and numeric result extraction on real parsed 2026 papers."""

from pathlib import Path
import re
import pytest

from mcp_servers.research_hub.parser.query_engine import list_parsed_papers, query_parsed_paper

PARSED_ROOT = Path("data/parsed")

REAL_PAPER_CASES = [
    # (paper_id, method_regex, dataset_regex, expected_numbers)
    ("nature_2026_conf_outlier", r"method|proposed|collaborative", r"Market-1501|MSMT17", ["94.4", "86.8", "68.5", "43.6"]),
    ("arxiv_2609_11514_proto", r"method|proposed|prototype", r"SYSU-MM01|RegDB", ["66.0", "62.6", "95.3", "89.6"]),
    ("pr_2511_16184_shared", r"method|proposed|domain-shared", r"SYSU-MM01|RegDB|LLCM", ["55.57", "50.87", "89.60"]),
    ("cvpr2026_vmamba", r"method|pruning|merging|te-vmamba", r"Market-1501|MSMT17|CUHK03", ["96.7", "87.1", "3.82"]),
    ("cvpr2026_prompt_lifelong", r"method|overview|pad|alignment", r"Market-1501|MSMT17", ["70.7", "81.0", "69.3"]),
]


@pytest.mark.skipif(not PARSED_ROOT.exists(), reason="Real parsed papers directory not present")
@pytest.mark.parametrize("paper_id,method_regex,dataset_regex,expected_numbers", REAL_PAPER_CASES)
def test_extract_methodology_and_numeric_results(
    paper_id: str,
    method_regex: str,
    dataset_regex: str,
    expected_numbers: list[str],
) -> None:
    if not (PARSED_ROOT / paper_id / "paper.json").exists():
        pytest.skip(f"{paper_id} not parsed locally")

    # 1. Fetch methodology section(s)
    method_res = query_parsed_paper(
        paper_id=paper_id,
        section_query=method_regex,
        include_tables=False,
        parsed_root=PARSED_ROOT,
    )
    assert method_res["matched_sections"], f"No methodology section matched for {paper_id}"
    total_method_chars = sum(len(s["content"]) for s in method_res["matched_sections"])
    assert total_method_chars > 200, f"Methodology content too short for {paper_id}"

    # 2. Fetch dataset results + tables and verify exact numeric metrics are extractable
    results_res = query_parsed_paper(
        paper_id=paper_id,
        section_query=r"experiment|result|comparison",
        keyword_query=dataset_regex,
        include_tables=True,
        parsed_root=PARSED_ROOT,
    )
    combined_text = " ".join(
        [s["content"] for s in results_res["matched_sections"]]
        + [h["excerpts"] for h in results_res["keyword_hits"]]
        + [t["content"] for t in results_res["matched_tables"]]
    )
    assert combined_text.strip(), f"No results/table text returned for {paper_id}"

    for num in expected_numbers:
        assert re.search(rf"\b{re.escape(num)}\b", combined_text), (
            f"Expected metric '{num}' not found in queried results/tables of {paper_id}"
        )


@pytest.mark.skipif(not PARSED_ROOT.exists(), reason="Real parsed papers directory not present")
def test_list_parsed_papers_inventory() -> None:
    papers = list_parsed_papers(PARSED_ROOT)
    assert len(papers) >= 5
    for p in papers:
        assert p["paper_id"]
        assert p["section_count"] >= 1
