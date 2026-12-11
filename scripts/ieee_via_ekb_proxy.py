"""Fetch IEEE Xplore PDFs through the EKB rewrite proxy using the recorded session cookies only.

No EKB navigation and no login automation happen here: EKB's WAF rejects automated browsers on
www.ekb.eg, so the only thing this script does is replay the cookies that a human sign-in already
produced, and route every Xplore request through the ``mplbci.ekb.eg`` rewrite alias. EKB's egress
then stands in front of IEEE, which replaces the flagged local IP with EKB's.

Requirements: a fresh session from ``scripts\\record_ekb_session.cmd`` (manual sign-in, real browser).

Usage:
    uv run python scripts\\ieee_via_ekb_proxy.py --doi 10.1109/TCSVT.2026.3720384 \\
        --arnumber 11643210 --title "Diversity Occlusion-Aware Model for Occluded Person Re-Identification" \\
        --venue "IEEE TCSVT" --year 2026

Statuses: SUCCESS | SESSION_EXPIRED | RATE_LIMITED_OR_IP_BLOCKED | PAYWALL_NO_SUBSCRIPTION |
          PDF_NOT_FOUND | NETWORK_OR_TIMEOUT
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

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from mcp_servers.research_hub.ekb.publisher_downloader import (  # noqa: E402
    DEFAULT_HEADERS,
    _is_valid_pdf,
    _load_httpx_cookies,
    build_paper_filename,
    record_rate_limit_outcome,
)

SESSION_DIR = REPO / "data" / "ekb_session"
PAPERS_DIR = REPO / "data" / "papers"
WAF_MARKERS = ("request rejected", "consult with your administrator", "support id")
IEEE_BLOCK_MARKERS = (
    "unusual traffic detected",
    "error 418",
    "there was a problem providing the content you requested",
    "you have reached the limit",
)


def resolve_alias() -> tuple[str | None, str | None]:
    """Return (scopus/base prefix, ieee alias base)."""
    report = SESSION_DIR / "session_report.json"
    prefix = None
    ieee = None
    if report.exists():
        try:
            data = json.loads(report.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        ieee = data.get("ieee_base_url")
        m = re.match(r"https://([a-z0-9]+-\d+-y)-https-", data.get("scopus_base_url", "") or "")
        prefix = m.group(1) if m else data.get("proxy_prefix")
    if not ieee and prefix:
        ieee = f"https://{prefix}-https-ieeexplore-ieee-org.mplbci.ekb.eg"
    return prefix, ieee


def classify(resp: httpx.Response | None, body: str = "") -> str:
    text = (body or "")[:60000].lower()
    url = str(resp.url).lower() if resp is not None else ""
    if any(m in text for m in WAF_MARKERS) or "ekb.eg/c/portal/saml/sso" in url:
        return "SESSION_EXPIRED"
    if any(m in text for m in IEEE_BLOCK_MARKERS):
        return "RATE_LIMITED_OR_IP_BLOCKED"
    if resp is not None and resp.status_code in (418, 429):
        return "RATE_LIMITED_OR_IP_BLOCKED"
    if resp is not None and resp.status_code in (401, 402, 403):
        return "PAYWALL_NO_SUBSCRIPTION"
    return "PDF_NOT_FOUND"


def discover_arnumber(doi: str) -> str | None:
    """Resolve the DOI on doi.org (not blocked) just to learn the Xplore article number."""
    try:
        with httpx.Client(headers=DEFAULT_HEADERS, follow_redirects=True, timeout=30.0) as c:
            r = c.get(f"https://doi.org/{doi}")
        m = re.search(r"/document/(\d+)", str(r.url))
        if m:
            return m.group(1)
        m = re.search(r"/document/(\d+)", r.text)
        return m.group(1) if m else None
    except Exception:
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--doi", required=True)
    ap.add_argument("--arnumber", default=None)
    ap.add_argument("--title", required=True)
    ap.add_argument("--venue", default="IEEE")
    ap.add_argument("--year", type=int, default=None)
    ap.add_argument("--out-dir", default=str(PAPERS_DIR))
    args = ap.parse_args()

    doi = args.doi.removeprefix("https://doi.org/").strip()
    dest = Path(args.out_dir) / build_paper_filename(title=args.title, venue=args.venue, year=args.year)
    if dest.exists() and dest.stat().st_size > 1024:
        print(json.dumps({"status": "SUCCESS", "pdf_path": str(dest), "reason": "already on disk"}, indent=2))
        return 0

    prefix, alias = resolve_alias()
    if not alias:
        print(json.dumps({"status": "SESSION_EXPIRED", "reason": "No proxy prefix in session_report.json; record a session first."}, indent=2))
        return 2

    arnumber = args.arnumber or discover_arnumber(doi)
    cookies = _load_httpx_cookies(SESSION_DIR)
    headers = {**DEFAULT_HEADERS, "Accept": "text/html,application/pdf,*/*"}

    attempts: list[dict] = []
    with httpx.Client(headers=headers, cookies=cookies, follow_redirects=True, timeout=60.0) as c:
        targets = []
        if arnumber:
            targets.append(f"{alias}/document/{arnumber}/")
        if prefix:
            targets.append(f"https://{prefix}-https-doi-org.mplbci.ekb.eg/{doi}")

        page_url = None
        for target in targets:
            try:
                r = c.get(target)
            except Exception as exc:
                attempts.append({"url": target, "error": f"{type(exc).__name__}: {exc}"})
                continue
            body = "" if _is_valid_pdf(r.content) else r.text
            if _is_valid_pdf(r.content):
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(r.content)
                print(json.dumps({"status": "SUCCESS", "pdf_path": str(dest), "bytes": len(r.content), "url": target}, indent=2))
                return 0
            verdict = classify(r, body)
            attempts.append({"url": target, "status": verdict, "http": r.status_code, "final": str(r.url)[:120]})
            if verdict == "SESSION_EXPIRED":
                break
            if verdict == "PDF_NOT_FOUND":
                page_url = str(r.url)
                html = body
                arnumber = arnumber or (re.search(r'"articleNumber":"(\d+)"', html) or [None, ""])[1]
                pdf_path = (re.search(r'"pdfPath":"([^"]+)"', html) or [None, ""])[1]
                candidates = []
                if pdf_path:
                    candidates.append(pdf_path if pdf_path.startswith("http") else f"{alias}{pdf_path}")
                if arnumber:
                    candidates.append(f"{alias}/stampPDF/getPDF.jsp?tp=&arnumber={arnumber}&ref=")
                for cand in candidates:
                    try:
                        pr = c.get(cand, headers={**headers, "Referer": page_url or target, "Accept": "application/pdf,*/*"})
                    except Exception as exc:
                        attempts.append({"url": cand, "error": f"{type(exc).__name__}: {exc}"})
                        continue
                    if _is_valid_pdf(pr.content):
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(pr.content)
                        print(json.dumps({"status": "SUCCESS", "pdf_path": str(dest), "bytes": len(pr.content), "url": cand}, indent=2))
                        return 0
                    attempts.append({"url": cand, "status": classify(pr, pr.text), "http": pr.status_code})
                    time.sleep(8)
            time.sleep(5)

    final_status = attempts[0]["status"] if attempts and "status" in attempts[0] else "PDF_NOT_FOUND"
    blocked = [a for a in attempts if a.get("status") in ("RATE_LIMITED_OR_IP_BLOCKED", "PAYWALL_NO_SUBSCRIPTION", "SESSION_EXPIRED")]
    if blocked:
        final_status = blocked[0]["status"]
    if final_status == "SESSION_EXPIRED":
        hint = "Run scripts\\record_ekb_session.cmd and sign in manually (no VPN, no automation), then rerun."
    elif final_status == "RATE_LIMITED_OR_IP_BLOCKED":
        hint = "IEEE flagged this egress; retry through the proxy after the cooldown window."
    else:
        hint = "No PDF link was exposed by the proxy response."
    record_rate_limit_outcome(["ieee"] + (["ekb"] if prefix else []), SESSION_DIR, final_status, hint)
    print(json.dumps({"status": final_status, "reason": hint, "attempts": attempts}, indent=2)[:2500])
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
