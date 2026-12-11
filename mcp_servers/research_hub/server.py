"""Research Hub FastMCP Server.

Provides:
- Q1 Venue helpers: CVF Open Access (CVPR/ICCV/WACV) & MDPI search
- Smart Download + Parse pipeline with explicit failure diagnostics
- Context-safe Hybrid JSON + Sectioned Markdown query tools
- EKB -> Scopus session status & authenticated search
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urljoin

import httpx
from bs4 import BeautifulSoup
from fastmcp import FastMCP

from mcp_servers.research_hub.ekb import (
    check_ekb_session_status,
    download_paper_with_diagnostics,
    ekb_scopus_search as _ekb_scopus_search,
)
from mcp_servers.research_hub.ekb.session_recorder import renew_ekb_session
from mcp_servers.research_hub.parser import (
    list_parsed_papers as _list_parsed_papers,
    parse_pdf_to_agentic_format,
    query_parsed_paper,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PAPERS_DIR = PROJECT_ROOT / "data" / "papers"
PARSED_DIR = PROJECT_ROOT / "data" / "parsed"
SESSION_DIR = PROJECT_ROOT / "data" / "ekb_session"

mcp = FastMCP("research-hub")


@mcp.tool()
def search_cvf_open_access(
    query: str,
    conference: str = "CVPR2024",
    max_results: int = 10,
) -> dict[str, Any]:
    """Search CVF Open Access proceedings (e.g. CVPR2024, CVPR2025, ICCV2023, WACV2024) for papers and PDF links."""
    base_url = f"https://openaccess.thecvf.com/{conference}?day=all"
    tokens = [t.lower() for t in re.split(r"\s+", query.strip()) if t]

    try:
        with httpx.Client(follow_redirects=True, timeout=25.0) as client:
            resp = client.get(base_url)
            if resp.status_code != 200:
                return {"status": "ERROR", "reason": f"HTTP {resp.status_code} from {base_url}", "results": []}
            soup = BeautifulSoup(resp.text, "lxml")
            results: list[dict[str, str]] = []
            for dt in soup.select("dt.ptitle"):
                a = dt.find("a")
                if not a:
                    continue
                title = a.get_text(strip=True)
                lower_title = title.lower()
                if tokens and not all(tok in lower_title for tok in tokens):
                    continue
                abs_url = urljoin(base_url, str(a.get("href", "")))
                # Next dd sibling(s) contain authors and [pdf] link
                pdf_url = ""
                dd = dt.find_next_sibling("dd")
                while dd and dd.name == "dd":
                    pdf_a = dd.find("a", string=re.compile(r"pdf", re.I))
                    if pdf_a and pdf_a.get("href"):
                        pdf_url = urljoin(base_url, str(pdf_a["href"]))
                        break
                    nxt = dd.find_next_sibling()
                    if not nxt or nxt.name != "dd":
                        break
                    dd = nxt
                results.append({"title": title, "conference": conference, "abstract_url": abs_url, "pdf_url": pdf_url})
                if len(results) >= max_results:
                    break
            return {"status": "SUCCESS", "conference": conference, "count": len(results), "results": results}
    except Exception as exc:
        return {"status": "ERROR", "reason": str(exc), "results": []}


@mcp.tool()
def search_mdpi_open_access(
    query: str,
    journal: str = "",
    max_results: int = 10,
) -> dict[str, Any]:
    """Search MDPI open-access Q1 papers via Crossref (MDPI prefix 10.3390) with direct PDF URLs."""
    params: dict[str, Any] = {
        "query": query,
        "filter": "prefix:10.3390",
        "rows": max_results,
        "sort": "relevance",
    }
    if journal:
        params["query.container-title"] = journal

    try:
        with httpx.Client(follow_redirects=True, timeout=25.0) as client:
            resp = client.get("https://api.crossref.org/works", params=params)
            resp.raise_for_status()
            items = resp.json().get("message", {}).get("items", [])
            results = []
            for it in items:
                doi = it.get("DOI", "")
                title_list = it.get("title") or [""]
                container = (it.get("container-title") or [""])[0]
                year = (it.get("published", {}).get("date-parts") or [[None]])[0][0]
                pdf_url = ""
                for link in it.get("link", []):
                    if "pdf" in (link.get("content-type") or "").lower():
                        pdf_url = link.get("URL", "")
                        break
                if not pdf_url and doi:
                    pdf_url = f"https://www.mdpi.com/{doi.replace('10.3390/', '')}/pdf"
                results.append(
                    {
                        "title": title_list[0],
                        "doi": doi,
                        "journal": container,
                        "year": year,
                        "url": f"https://doi.org/{doi}" if doi else "",
                        "pdf_url": pdf_url,
                    }
                )
            return {"status": "SUCCESS", "count": len(results), "results": results}
    except Exception as exc:
        return {"status": "ERROR", "reason": str(exc), "results": []}


def _norm_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def _find_cached_paper(url_or_doi: str, title: str, paper_id: str) -> dict[str, Any] | None:
    """Check data/parsed/*/paper.json by DOI, normalized title, or paper_id to avoid re-downloading."""
    if not PARSED_DIR.exists():
        return None
    norm_title = _norm_key(title) if title else ""
    norm_doi = url_or_doi.strip().lower().removeprefix("https://doi.org/").removeprefix("http://doi.org/")
    arxiv_match = re.search(r"(\d{4}\.\d{4,5})", url_or_doi)
    arxiv_id = arxiv_match.group(1) if arxiv_match else ""

    for mf in PARSED_DIR.glob("*/paper.json"):
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
        except Exception:
            continue
        if data.get("parse_quality") == "failed":
            continue
        src_pdf = Path(data.get("source_pdf", ""))
        if not src_pdf.exists():
            continue

        existing_doi = (data.get("doi") or "").lower().removeprefix("https://doi.org/")
        existing_title = _norm_key(data.get("title") or "")
        if (
            (paper_id and data.get("paper_id") == paper_id)
            or (norm_doi.startswith("10.") and existing_doi == norm_doi)
            or (norm_title and len(norm_title) >= 12 and existing_title == norm_title)
            or (arxiv_id and arxiv_id in str(src_pdf) or arxiv_id and arxiv_id in (data.get("paper_id") or ""))
        ):
            return data
    return None


@mcp.tool()
def download_and_parse_paper(
    url_or_doi: str,
    paper_id: str = "",
    title: str = "",
    venue: str = "",
    year: int | None = None,
) -> dict[str, Any]:
    """Download a paper PDF (using open-access or saved EKB session) and parse it into Hybrid JSON + Sectioned Markdown.

    Automatically skips re-downloading and re-parsing if the paper is already cached locally.
    Names downloaded PDFs cleanly using '[year][venue] title.pdf'.
    """
    cached = _find_cached_paper(url_or_doi, title, paper_id)
    if cached:
        return {
            "download": {
                "status": "CACHED_ALREADY_DOWNLOADED",
                "publisher": "cache",
                "url": url_or_doi,
                "final_url": url_or_doi,
                "pdf_path": cached.get("source_pdf"),
                "reason": f"Paper already downloaded and parsed as '{cached['paper_id']}'; skipped re-download.",
                "http_status": 200,
            },
            "parsed_summary": {
                "paper_id": cached["paper_id"],
                "parse_method": cached.get("parse_method"),
                "parse_quality": cached.get("parse_quality"),
                "metrics_detected": cached.get("metrics_detected", []),
                "sections": [
                    {"id": s["id"], "title": s["title"], "char_count": s["char_count"]}
                    for s in cached.get("sections", [])
                ],
                "tables": cached.get("tables", []),
            },
        }

    dl = download_paper_with_diagnostics(
        url_or_doi=url_or_doi,
        output_dir=PAPERS_DIR,
        paper_id=paper_id or None,
        title=title or None,
        venue=venue or None,
        year=year,
        session_dir=SESSION_DIR,
    )
    if dl.status != "SUCCESS" or not dl.pdf_path:
        return {"download": dl.to_dict(), "parsed": None}

    manifest = parse_pdf_to_agentic_format(
        pdf_path=dl.pdf_path,
        output_root=PARSED_DIR,
        paper_id=paper_id or None,
        metadata={
            "doi": url_or_doi if url_or_doi.startswith("10.") else None,
            "title": title or None,
            "venue": venue or None,
            "year": year,
        },
    )
    return {
        "download": dl.to_dict(),
        "parsed_summary": {
            "paper_id": manifest["paper_id"],
            "parse_method": manifest["parse_method"],
            "parse_quality": manifest["parse_quality"],
            "metrics_detected": manifest["metrics_detected"],
            "sections": [{"id": s["id"], "title": s["title"], "char_count": s["char_count"]} for s in manifest["sections"]],
            "tables": manifest["tables"],
        },
    }


@mcp.tool()
def parse_existing_pdf(
    pdf_path: str,
    paper_id: str = "",
    title: str = "",
    venue: str = "",
    year: int | None = None,
) -> dict[str, Any]:
    """Convert an already-downloaded local PDF into Hybrid JSON + Sectioned Markdown."""
    manifest = parse_pdf_to_agentic_format(
        pdf_path=pdf_path,
        output_root=PARSED_DIR,
        paper_id=paper_id or None,
        metadata={"title": title or None, "venue": venue or None, "year": year},
    )
    return {
        "paper_id": manifest["paper_id"],
        "parse_method": manifest["parse_method"],
        "parse_quality": manifest["parse_quality"],
        "output_dir": manifest["output_dir"],
        "sections": [{"id": s["id"], "title": s["title"], "char_count": s["char_count"]} for s in manifest["sections"]],
        "tables": manifest["tables"],
    }


@mcp.tool()
def query_paper(
    paper_id: str,
    section_query: str = "",
    keyword_query: str = "",
    include_tables: bool = True,
) -> dict[str, Any]:
    """Query a parsed paper by section regex (e.g. 'method|experiment|result') and/or keyword/dataset regex without loading the full paper."""
    return query_parsed_paper(
        paper_id=paper_id,
        section_query=section_query or None,
        keyword_query=keyword_query or None,
        include_tables=include_tables,
        parsed_root=PARSED_DIR,
    )


@mcp.tool()
def list_parsed_papers() -> list[dict[str, Any]]:
    """List all parsed papers in data/parsed/ with their section TOCs and detected metrics."""
    return _list_parsed_papers(PARSED_DIR)


@mcp.tool()
def ekb_session_status() -> dict[str, Any]:
    """Check whether an Egyptian Knowledge Bank (EKB) -> Scopus session is saved and ready."""
    return check_ekb_session_status(SESSION_DIR)


@mcp.tool()
def ekb_renew_session() -> dict[str, Any]:
    """Silently renew EKB -> Scopus cookies via HTTPX using the saved SSO session."""
    return renew_ekb_session(SESSION_DIR)


@mcp.tool()
def ekb_scopus_search(query: str, max_results: int = 15) -> dict[str, Any]:
    """Search Scopus using the saved EKB institutional session and extract DOIs + publisher URLs."""
    return _ekb_scopus_search(query=query, max_results=max_results, session_dir=SESSION_DIR)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
