"""Probe every available route to an IEEE paper PDF and report which routes are usable.

Routes are the practical mitigation for IEEE's shared-egress IP block: the direct route is
usually the blocked one, while the EKB rewrite proxy, the DOI-resolver proxy, the Xplore stamp
endpoints, and the open-access mirrors each carry a different egress reputation.

Usage:
    uv run python scripts\\ieee_route_probe.py --doi 10.1109/TCSVT.2026.3720384
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from mcp_servers.research_hub.ekb.publisher_downloader import (  # noqa: E402
    DEFAULT_HEADERS,
    _load_httpx_cookies,
    _is_valid_pdf,
    classify_failure,
)

SESSION_DIR = REPO / "data" / "ekb_session"

IEEE_BLOCK_MARKERS = (
    "there was a problem providing the content you requested",
    "you have reached the limit",
    "access denied",
    "request blocked",
    "unusual traffic",
    "cpe00001",
)


def proxy_prefix() -> str | None:
    report = SESSION_DIR / "session_report.json"
    if not report.exists():
        return None
    base = json.loads(report.read_text(encoding="utf-8")).get("scopus_base_url", "")
    m = re.match(r"https://([a-z0-9]+-\d+-y)-https-", base)
    return m.group(1) if m else None


def routes(doi: str) -> dict[str, str]:
    prefix = proxy_prefix()
    out = {
        "direct-doi": f"https://doi.org/{doi}",
        "direct-xplore-search": f"https://ieeexplore.ieee.org/rest/search?queryText={doi}",
        "crossref": f"https://api.crossref.org/works/{doi}",
        "openalex-doi": f"https://api.openalex.org/works/https://doi.org/{doi}",
        "unpaywall": f"https://api.unpaywall.org/v2/{doi}?email=research-mcp@example.org",
        "semanticscholar-doi": f"https://api.semanticscholar.org/graph/v1/paper/DOI:{doi}?fields=title,openAccessPdf,externalIds",
    }
    if prefix:
        out["ekb-doi-proxy"] = f"https://{prefix}-https-doi-org.mplbci.ekb.eg/{doi}"
        out["ekb-xplore-proxy"] = f"https://{prefix}-https-ieeexplore-ieee-org.mplbci.ekb.eg/document/x"
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--doi", required=True)
    ap.add_argument("--pause", type=float, default=4.0)
    ap.add_argument("--cookie-routes", action="store_true", help="send saved EKB cookies (default true)")
    args = ap.parse_args()

    cookies = _load_httpx_cookies(SESSION_DIR)
    results = {}
    for name, url in routes(args.doi).items():
        entry: dict = {"url": url}
        try:
            with httpx.Client(headers=DEFAULT_HEADERS, cookies=cookies, follow_redirects=True, timeout=30.0) as c:
                r = c.get(url)
            body = r.text if "pdf" not in r.headers.get("content-type", "") else ""
            low = body[:40000].lower()
            entry.update(
                {
                    "status_code": r.status_code,
                    "final_url": str(r.url)[:200],
                    "content_type": r.headers.get("content-type"),
                    "is_pdf": _is_valid_pdf(r.content),
                    "bytes": len(r.content),
                    "ieee_block_page": any(m in low for m in IEEE_BLOCK_MARKERS),
                    "classified": classify_failure(r.status_code, str(r.url), body)[0],
                }
            )
            if name.endswith("crossref") or "api." in name:
                entry["json_head"] = body[:300].replace("\n", " ")
        except Exception as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
        results[name] = entry
        print(f"[{name}] {json.dumps(entry)[:400]}", flush=True)
        time.sleep(args.pause)

    print(json.dumps(results, indent=2)[:5000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
