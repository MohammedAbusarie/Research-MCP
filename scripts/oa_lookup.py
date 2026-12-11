"""Look up open-access copies for a DOI list and download whatever is legally available.

Sources queried per DOI: Semantic Scholar (openAccessPdf + externalIds), Unpaywall, OpenAlex,
arXiv title search, and Crossref for canonical metadata. Any PDF that validates is saved into
data/papers using the harness filename convention so the parser can pick it up.

Usage:
    uv run python scripts\\oa_lookup.py --jobs data\\ieee_jobs.json
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
import time
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from mcp_servers.research_hub.ekb.publisher_downloader import (  # noqa: E402
    DEFAULT_HEADERS,
    _is_valid_pdf,
    build_paper_filename,
)

PAPERS_DIR = REPO / "data" / "papers"
EMAIL = "research-mcp@example.org"


def get_json(url: str) -> dict | None:
    try:
        with httpx.Client(headers=DEFAULT_HEADERS, follow_redirects=True, timeout=30.0) as c:
            r = c.get(url)
        if r.status_code == 200 and "json" in (r.headers.get("content-type") or ""):
            return r.json()
    except Exception:
        pass
    return None


def crossref(doi: str) -> dict | None:
    data = get_json(f"https://api.crossref.org/works/{doi}")
    if not data:
        return None
    m = data.get("message", {})
    return {
        "title": (m.get("title") or [""])[0],
        "container": (m.get("container-title") or [""])[0],
        "year": (m.get("issued", {}).get("date-parts") or [[None]])[0][0],
        "authors": [
            f"{a.get('given', '')} {a.get('family', '')}".strip() for a in (m.get("author") or [])
        ],
        "links": [l.get("URL") for l in (m.get("link") or []) if l.get("URL")],
    }


def arxiv_candidates(title: str) -> list[dict]:
    q = re.sub(r"[^A-Za-z0-9 ]+", " ", title).strip()
    q = " ".join(q.split()[:12])
    url = f"http://export.arxiv.org/api/query?search_query=ti:%22{q.replace(' ', '+')}%22&max_results=5"
    try:
        with httpx.Client(headers=DEFAULT_HEADERS, follow_redirects=True, timeout=30.0) as c:
            r = c.get(url)
        if r.status_code != 200:
            return []
    except Exception:
        return []
    out = []
    for entry in re.findall(r"<entry>(.*?)</entry>", r.text, re.S):
        t = re.search(r"<title>(.*?)</title>", entry, re.S)
        idm = re.search(r"<id>(.*?)</id>", entry, re.S)
        if not t or not idm:
            continue
        cand_title = " ".join(t.group(1).split())
        ratio = difflib.SequenceMatcher(None, title.lower(), cand_title.lower()).ratio()
        out.append(
            {
                "source": "arxiv",
                "title": cand_title,
                "similarity": round(ratio, 3),
                "pdf": idm.group(1).replace("http://", "https://").replace("/abs/", "/pdf/"),
            }
        )
    return out


def candidates_for(doi: str, title: str) -> list[dict]:
    out: list[dict] = []

    s2 = get_json(
        f"https://api.semanticscholar.org/graph/v1/paper/DOI:{doi}?fields=title,openAccessPdf,externalIds,isOpenAccess"
    )
    if s2:
        pdf = (s2.get("openAccessPdf") or {}).get("url")
        if pdf:
            out.append({"source": "semantic-scholar", "pdf": pdf})
        arx = (s2.get("externalIds") or {}).get("ArXiv")
        if arx:
            out.append({"source": "arxiv", "pdf": f"https://arxiv.org/pdf/{arx}"})

    up = get_json(f"https://api.unpaywall.org/v2/{doi}?email={EMAIL}")
    if up:
        for loc in up.get("oa_locations") or []:
            if loc.get("url_for_pdf"):
                out.append({"source": f"unpaywall:{loc.get('host_type')}", "pdf": loc["url_for_pdf"]})

    oa = get_json(f"https://api.openalex.org/works/https://doi.org/{doi}")
    if oa:
        for loc in oa.get("locations") or []:
            if loc.get("is_oa") and loc.get("pdf_url"):
                out.append({"source": "openalex", "pdf": loc["pdf_url"]})
        best = ((oa.get("best_oa_location") or {}).get("pdf_url"))
        if best:
            out.append({"source": "openalex-best", "pdf": best})

    for item in arxiv_candidates(title):
        if item["similarity"] >= 0.85:
            out.append(item)

    seen, unique = set(), []
    for item in out:
        key = item["pdf"]
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique


def try_download(pdf_url: str, dest: Path) -> bool:
    try:
        with httpx.Client(headers=DEFAULT_HEADERS, follow_redirects=True, timeout=90.0) as c:
            r = c.get(pdf_url)
        if _is_valid_pdf(r.content):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(r.content)
            return True
        print(f"   not a pdf: {pdf_url[:90]} ({r.status_code}, {len(r.content)}B)", flush=True)
    except Exception as exc:
        print(f"   error: {type(exc).__name__}: {exc}", flush=True)
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--jobs", required=True)
    ap.add_argument("--pause", type=float, default=2.0)
    args = ap.parse_args()

    jobs = json.loads(Path(args.jobs).read_text(encoding="utf-8"))
    out = []
    for job in jobs:
        doi = job["doi"].removeprefix("https://doi.org/").strip()
        meta = crossref(doi) or {}
        title = job.get("title") or meta.get("title") or ""
        venue = job.get("venue") or meta.get("container") or "IEEE"
        year = job.get("year") or meta.get("year")
        dest = PAPERS_DIR / build_paper_filename(title=title, venue=venue, year=year)
        entry = {"doi": doi, "title": title, "venue": venue, "year": year, "expected_path": str(dest)}

        if dest.exists() and dest.stat().st_size > 1024:
            entry["status"] = "ALREADY_ON_DISK"
            out.append(entry)
            continue

        cands = candidates_for(doi, title)
        entry["candidates"] = cands
        entry["status"] = "NO_OA_COPY"
        for cand in cands:
            if try_download(cand["pdf"], dest):
                entry.update({"status": "DOWNLOADED", "pdf_path": str(dest), "route": cand["source"]})
                print(f"[ok] {doi} <- {cand['source']} {dest.name}", flush=True)
                break
            time.sleep(args.pause)
        if entry["status"] != "DOWNLOADED":
            print(f"[miss] {doi} candidates={len(cands)}", flush=True)
        out.append(entry)
        time.sleep(args.pause)

    (REPO / "data" / "oa_lookup_result.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps(out, indent=2)[:4000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
