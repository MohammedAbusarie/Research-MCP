"""Deep open-access hunt for a single paper: title search across indexes and repository mirrors.

For papers with no DOI-registered OA copy, the copy usually lives under a title-only record
(institutional repository, author page, scholar.archive.org) that a DOI lookup never reaches.

Usage:
    uv run python scripts\\oa_deep_search.py --title "Diversity Occlusion-Aware Model for Occluded Person Re-Identification" --doi 10.1109/TCSVT.2026.3720384
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote_plus

import httpx

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from mcp_servers.research_hub.ekb.publisher_downloader import DEFAULT_HEADERS, _is_valid_pdf  # noqa: E402

PAPERS_DIR = REPO / "data" / "papers"
OUT = REPO / "data" / "oa_deep_search.json"


def jget(client: httpx.Client, url: str) -> dict | None:
    try:
        r = client.get(url)
        if r.status_code == 200 and "json" in (r.headers.get("content-type") or ""):
            return r.json()
    except Exception:
        return None
    return None


def text_get(client: httpx.Client, url: str) -> str:
    try:
        r = client.get(url)
        if r.status_code == 200:
            return r.text
    except Exception:
        return ""
    return ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--title", required=True)
    ap.add_argument("--doi", default=None)
    ap.add_argument("--download", action="store_true")
    args = ap.parse_args()

    title = args.title
    findings: dict[str, object] = {"title": title, "doi": args.doi, "sources": {}}
    headers = dict(DEFAULT_HEADERS)
    headers["Accept"] = "application/json,text/html;q=0.9,*/*;q=0.8"

    with httpx.Client(headers=headers, follow_redirects=True, timeout=40.0) as c:
        # 1) OpenAlex title search
        oa = jget(c, f"https://api.openalex.org/works?search={quote_plus(title)}&per-page=5")
        if oa:
            findings["sources"]["openalex"] = [
                {
                    "title": w.get("title"),
                    "doi": w.get("doi"),
                    "score": w.get("relevance_score"),
                    "oa": (w.get("open_access") or {}).get("oa_url"),
                    "pdf": [l.get("pdf_url") for l in (w.get("locations") or []) if l.get("pdf_url")],
                }
                for w in oa.get("results", [])
            ]
        time.sleep(1.0)

        # 2) Semantic Scholar title search
        s2 = jget(
            c,
            f"https://api.semanticscholar.org/graph/v1/paper/search?query={quote_plus(title)}&limit=5"
            "&fields=title,externalIds,openAccessPdf,year,venue",
        )
        if s2:
            findings["sources"]["semantic_scholar"] = s2.get("data", [])
        time.sleep(1.0)

        # 3) arXiv title search (loose)
        words = " ".join(re.sub(r"[^A-Za-z0-9 ]", " ", title).split()[:8])
        arx = text_get(c, f"http://export.arxiv.org/api/query?search_query=all:{quote_plus(words)}&max_results=8")
        findings["sources"]["arxiv"] = [
            {"title": " ".join(t.split()), "id": i}
            for t, i in re.findall(r"<title>(.*?)</title>.*?<id>(.*?)</id>", arx, re.S)
        ][1:]
        time.sleep(1.0)

        # 4) scholar.archive.org (fatcat index)
        sa = text_get(c, f"https://scholar.archive.org/search?q={quote_plus(title)}")
        findings["sources"]["scholar_archive"] = re.findall(
            r'href="(https?://[^"]+\.pdf[^"]*)"', sa
        )[:10]
        time.sleep(1.0)

        # 5) DuckDuckGo HTML for stray PDFs (author pages, repositories)
        ddg = text_get(c, f"https://html.duckduckgo.com/html/?q={quote_plus(title + ' filetype:pdf')}")
        findings["sources"]["duckduckgo"] = re.findall(r'uddg=([^&"]+)', ddg)[:10]
        findings["sources"]["duckduckgo_pdf_links"] = re.findall(r'https?://[^"&<> ]+\.pdf', ddg)[:10]

    candidates: list[str] = []
    for entry in findings["sources"].get("openalex", []) or []:
        if isinstance(entry, dict):
            candidates += [p for p in (entry.get("pdf") or []) if p]
            if entry.get("oa"):
                candidates.append(entry["oa"])
    for entry in findings["sources"].get("semantic_scholar", []) or []:
        pdf = (entry.get("openAccessPdf") or {}).get("url") if isinstance(entry, dict) else None
        if pdf:
            candidates.append(pdf)
    candidates += findings["sources"].get("scholar_archive", []) or []
    candidates += findings["sources"].get("duckduckgo_pdf_links", []) or []

    seen, unique = set(), []
    for cand in candidates:
        if cand and cand not in seen:
            seen.add(cand)
            unique.append(cand)
    findings["candidates"] = unique
    findings["downloaded"] = []

    if args.download:
        safe = re.sub(r'[<>:"/\\|?*]+', " ", title)[:110].strip()
        dest = PAPERS_DIR / f"[2026][OA copy] {safe}.pdf"
        with httpx.Client(headers=DEFAULT_HEADERS, follow_redirects=True, timeout=90.0) as c:
            for cand in unique:
                try:
                    r = c.get(cand)
                    if _is_valid_pdf(r.content):
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(r.content)
                        findings["downloaded"].append({"url": cand, "path": str(dest), "bytes": len(r.content)})
                        print(f"[ok] {cand} -> {dest.name}", flush=True)
                        break
                except Exception as exc:
                    print(f"   [err] {cand[:80]} {type(exc).__name__}", flush=True)
                time.sleep(3)

    OUT.write_text(json.dumps(findings, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in findings.items() if k != "sources"}, indent=2)[:3000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
