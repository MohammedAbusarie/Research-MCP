"""Probe IEEE Xplore PDF endpoints (direct + EKB rewrite proxy) and report block state.

Usage:
    uv run python scripts\\ieee_pdf_probe.py --arnumber 11643210 [--doi 10.1109/TCSVT.2026.3720384]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from mcp_servers.research_hub.ekb.publisher_downloader import (  # noqa: E402
    DEFAULT_HEADERS,
    _is_valid_pdf,
    _load_httpx_cookies,
)

SESSION_DIR = REPO / "data" / "ekb_session"
PREFIX = "08105hvoe-1106-y"
BLOCK_MARKERS = (
    "there was a problem providing the content you requested",
    "you have reached the limit",
    "request blocked",
    "unusual traffic",
    "access denied",
    "cpe00001",
    "not available for purchase",
)


def urls(arnumber: str, doi: str | None) -> dict[str, str]:
    xplore = "https://ieeexplore.ieee.org"
    out = {
        "direct-doc": f"{xplore}/document/{arnumber}/",
        "direct-stamp": f"{xplore}/stamp/stamp.jsp?tp=&arnumber={arnumber}",
        "direct-getpdf": f"{xplore}/stampPDF/getPDF.jsp?tp=&arnumber={arnumber}&ref=",
        "direct-getpdf-referer": f"{xplore}/stampPDF/getPDF.jsp?tp=&arnumber={arnumber}&ref=",
        "ekb-doc": f"https://{PREFIX}-https-ieeexplore-ieee-org.mplbci.ekb.eg/document/{arnumber}/",
        "ekb-stamp": f"https://{PREFIX}-https-ieeexplore-ieee-org.mplbci.ekb.eg/stamp/stamp.jsp?tp=&arnumber={arnumber}",
        "ekb-getpdf": f"https://{PREFIX}-https-ieeexplore-ieee-org.mplbci.ekb.eg/stampPDF/getPDF.jsp?tp=&arnumber={arnumber}&ref=",
    }
    if doi:
        out["ekb-doi-proxy"] = f"https://{PREFIX}-https-doi-org.mplbci.ekb.eg/{doi}"
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--arnumber", required=True)
    ap.add_argument("--doi", default=None)
    ap.add_argument("--pause", type=float, default=5.0)
    args = ap.parse_args()

    cookies = _load_httpx_cookies(SESSION_DIR)
    out = {}
    for name, url in urls(args.arnumber, args.doi).items():
        headers = dict(DEFAULT_HEADERS)
        if name == "direct-getpdf-referer":
            headers["Referer"] = f"https://ieeexplore.ieee.org/document/{args.arnumber}/"
            headers["Sec-Fetch-Dest"] = "document"
            headers["Sec-Fetch-Mode"] = "navigate"
            headers["Sec-Fetch-Site"] = "same-origin"
        entry = {"url": url}
        try:
            with httpx.Client(headers=headers, cookies=cookies, follow_redirects=True, timeout=40.0) as c:
                r = c.get(url)
            body = "" if _is_valid_pdf(r.content) else r.text
            low = body[:60000].lower()
            entry.update(
                {
                    "status_code": r.status_code,
                    "final_url": str(r.url)[:160],
                    "ct": r.headers.get("content-type"),
                    "is_pdf": _is_valid_pdf(r.content),
                    "bytes": len(r.content),
                    "block_marker": next((m for m in BLOCK_MARKERS if m in low), None),
                    "body_head": " ".join(body.split())[:160],
                }
            )
        except Exception as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
        out[name] = entry
        print(f"[{name}] {json.dumps({k: v for k, v in entry.items() if k != 'url'})[:330]}", flush=True)
        time.sleep(args.pause)
    (REPO / "data" / "tmp_ieee_pdf_probe.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
